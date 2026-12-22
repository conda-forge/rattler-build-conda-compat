# mypy: ignore-errors

from __future__ import annotations

import contextlib
import functools
from collections import OrderedDict
import json
from itertools import chain
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, Iterator, List, Optional

from conda_build.metadata import (
    MetaData as CondaMetaData,
    OPTIONALLY_ITERABLE_FIELDS,
)
from conda_build.config import get_or_merge_config
from conda_build.variants import (
    filter_combined_spec_to_used_keys,
    get_default_variant,
    validate_spec,
    combine_specs,
)
from conda_build.metadata import get_selectors, check_bad_chrs
from conda_build.config import Config

from rattler_build_conda_compat.jinja.jinja import resolve_recipe_metadata
from rattler_build_conda_compat.loader import load_yaml, parse_recipe_config_file
from rattler_build_conda_compat.outputs import flatten_staging_inheritance
from rattler_build_conda_compat.utils import _get_recipe_metadata, find_recipe
from rattler_build_conda_compat.yaml import _yaml_object


def _variant_value_str(value: Any) -> str:
    """Render a variant value the way conda-build variants spell it.

    conda-build variants are always strings, and booleans are spelled
    ``"true"`` / ``"false"`` (see `MetaData.get_used_variant`). Plain
    `str()` would turn a bool from a variants.yaml into ``"True"`` /
    ``"False"`` instead, so the two sides would never compare equal.
    """
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def _normalize_variant_key(key: str) -> str:
    # Mirrors rattler-build's variant key normalization, which treats "-", "."
    # and "_" as equivalent and reports keys with all three as "_".
    return key.replace("-", "_").replace(".", "_")


@functools.lru_cache(maxsize=None)
def _rattler_build_supports_no_config() -> bool:
    """Whether the installed rattler-build understands ``--no-config``.

    Newer rattler-build versions discover pixi / rattler-build configuration
    files (e.g. ``$PIXI_HOME/config.toml``) automatically. Rendering a
    feedstock must not depend on the invoking user's configuration, so we
    pass ``--no-config`` whenever it is available. Older versions neither
    know the flag nor load any configuration, so it is simply omitted.
    """
    try:
        result = subprocess.run(
            ["rattler-build", "build", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return "--no-config" in result.stdout


def _link_or_copy(src: Path, dst: Path) -> None:
    """Symlink ``src`` to ``dst``, falling back to a copy.

    Creating symlinks on Windows requires developer mode or elevated
    privileges, so fall back to copying when that is not possible.
    """
    try:
        os.symlink(src, dst, target_is_directory=src.is_dir())
    except OSError:
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst)


@contextlib.contextmanager
def _staging_flattened_recipe_dir(recipe_dir: str, meta_name: str) -> Iterator[str]:
    """Yield a recipe directory path whose ``meta_name`` file has staging
    inheritance flattened. If the recipe does not use staging outputs, yield
    the original directory unchanged. Otherwise, build a mirror directory
    that symlinks every sibling file/directory of ``meta_name`` and writes
    the flattened recipe in place of ``meta_name``. This keeps variants files
    and helper scripts reachable at their original relative paths while
    handing rattler-build a recipe it can render without the experimental
    staging feature. Where symlinks cannot be created (e.g. Windows without
    developer mode), the siblings are copied instead.
    """
    source = Path(recipe_dir)
    recipe_file = source / meta_name
    if not recipe_file.is_file():
        yield recipe_dir
        return

    raw_text = recipe_file.read_text(encoding="utf-8")
    flattened = flatten_staging_inheritance(raw_text)
    if flattened == raw_text:
        yield recipe_dir
        return

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        for entry in source.iterdir():
            if entry.name == meta_name:
                continue
            _link_or_copy(entry, tmp_path / entry.name)
        (tmp_path / meta_name).write_text(flattened, encoding="utf-8")
        yield str(tmp_path)


class MetaData(CondaMetaData):
    def __init__(
        self,
        path,
        rendered_recipe: Optional[dict] = None,
        config=None,
        variant=None,
    ):
        self.config: Config = get_or_merge_config(config, variant=variant)
        if os.path.isfile(path):
            self._meta_path = path
            self._meta_name = os.path.basename(path)
            self.path = os.path.dirname(path)
        else:
            self._meta_name = "recipe.yaml"
            self._meta_path = find_recipe(path)
            self.path = os.path.dirname(self._meta_path)

        self._rendered = False

        if not rendered_recipe:
            self.meta = self.parse_recipe()
            self.meta["about"] = self.meta.get("about", {})
            self.meta["extra"] = self.meta.get("extra", {})
        else:
            self.meta = rendered_recipe
            self._rendered = True
            self.meta["about"] = self.meta["recipe"].get("about", {})
            self.meta["extra"] = self.meta["recipe"].get("extra", {})

        self.final = True
        self.undefined_jinja_vars = []

        self.requirements_path = os.path.join(self.path, "requirements.txt")

    def parse_recipe(self) -> dict[str, Any]:
        recipe_path: Path = Path(self.path) / self._meta_name

        # Staging outputs (experimental rattler-build feature) declare build,
        # host, and source sections that inheriting outputs pull in via
        # `inherit:`. rattler-build --render-only drops staging outputs and
        # does not propagate those sections, so we flatten them here before
        # anything downstream (variant matrix computation, linting, dep graph)
        # sees the recipe.
        raw_text = recipe_path.read_text(encoding="utf-8")
        yaml_content = load_yaml(flatten_staging_inheritance(raw_text))

        # No variant matrix exists yet at this point (rattler-build computes
        # it during render_recipes), so only the surface metadata is resolved
        # here. Context entries that depend on variant variables stay as
        # template strings.
        return resolve_recipe_metadata(yaml_content)

    def name(self) -> str:
        """
        Overrides the conda_build.metadata.MetaData.name method.
        Returns the name of the package.
        If recipe has multiple outputs, it will return the name of the `recipe` field.
        Otherwise it will return the name of the `package` field.

        Raises:
            - CondaBuildUserError: If the `name` contains bad characters.
            - ValueError: If the name is not lowercase or missing.

        """
        name = _get_recipe_metadata(self.meta, "name", rendered=self._rendered)

        if not name:
            raise ValueError(f"Error: package/name missing in: {self.meta_path!r}")

        if name != name.lower():
            raise ValueError(f"Error: package/name must be lowercase, got: {name!r}")

        check_bad_chrs(name, "package/name")
        return name

    def build_id(self) -> str:
        """
        Overrides the conda_build.metadata.MetaData.build_ method.

        This is used to compute metadata.dist()

        When rendered, gets the computed value from recipe/build/string.
        When unrendered, gets build/string if defined, else the placeholder 'unrendered_0'
        """
        if self._rendered:
            return self.meta["recipe"]["build"]["string"]
        return self.meta.get("build", {}).get("string", "unrendered_0")

    def version(self) -> str:
        """
        Overrides the conda_build.metadata.MetaData.version method.
        Returns the version of the package.
        If recipe has multiple outputs, it will return the version of the `recipe` field.
        Otherwise it will return the version of the `package` field.

        Raises:
            - CondaBuildUserError: If the `version` contains bad characters.
            - ValueError: If the version starts with a period or version is missing.
        """
        version = str(_get_recipe_metadata(self.meta, "version", rendered=self._rendered))

        if not version:
            raise ValueError(f"Error: package/version missing in: {self.meta_path!r}")

        check_bad_chrs(version, "package/version")
        if version.startswith("."):
            raise ValueError(f"Fully-rendered version can't start with period -  got {version!r}")
        return version

    def render_recipes(self, variants) -> List[Dict]:
        build_platform_and_arch = f"{self.config.platform}-{self.config.arch}"
        target_platform_and_arch = f"{self.config.host_platform}-{self.config.host_arch}"

        yaml = _yaml_object()
        try:
            with _staging_flattened_recipe_dir(self.path, self._meta_name) as recipe_dir:
                with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8") as outfile:
                    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as variants_file:
                        # dump variants in our variants that will be used to generate recipe
                        if variants:
                            yaml.dump(variants, variants_file)

                        variants_path = variants_file.name

                        run_args = [
                            "rattler-build",
                            "build",
                            "--render-only",
                            "--recipe",
                            recipe_dir,
                            "--target-platform",
                            target_platform_and_arch,
                            "--build-platform",
                            build_platform_and_arch,
                        ]

                        if _rattler_build_supports_no_config():
                            run_args.append("--no-config")

                        # variant config files given via the config (e.g.
                        # `render(..., variant_config_files=[...])`) come
                        # first, so that the explicit `variants` win.
                        for variant_config_file in self.config.variant_config_files or []:
                            run_args.extend(["-m", os.path.abspath(variant_config_file)])

                        if variants:
                            run_args.extend(["-m", variants_path])
                        subprocess.run(run_args, check=True, stdout=outfile, env=os.environ)

                        outfile.seek(0)
                        content = outfile.read()
                        metadata = json.loads(content)
            return metadata if isinstance(metadata, list) else [metadata]

        except Exception as e:
            raise e

    def get_used_vars(self, force_top_level=False, force_global=False):
        if "build_configuration" not in self.meta:
            # it could be that we skip build for this platform
            # so no variants have been discovered
            # return empty
            return set()

        used_vars = [
            _normalize_variant_key(var)
            for var in self.meta["build_configuration"]["variant"].keys()
        ]
        # don't include subpackages in used_vars
        used_vars = [
            used_var for used_var in used_vars if used_var not in self._get_normalized_subpackages()
        ]

        # in conda-build target-platform is not returned as part of yaml vars
        # so it's included manually
        # in our case it is always present in build_configuration.variant
        # so we remove it when it's noarch
        if "target_platform" in self.config.variant and self.noarch:
            used_vars.remove("target_platform")

        return set(used_vars)

    def _get_normalized_subpackages(self) -> List:
        pkgs = self.meta.get("build_configuration", {}).get("subpackages", {})
        return [_normalize_variant_key(pkg) for pkg in pkgs]

    def get_used_variant(self) -> Dict:
        if "build_configuration" not in self.meta:
            # it could be that we skip build for this platform
            # so no variants have been discovered
            # return empty
            return {}

        used_variant = dict(self.meta["build_configuration"]["variant"])

        used_variant_key_normalized = {}

        for key, value in used_variant.items():
            normalized_key = _normalize_variant_key(key)

            if normalized_key in self._get_normalized_subpackages():
                # don't include subpackage names in used_variant
                continue

            # conda-build variants are always strings
            # coerce bool back to str
            if isinstance(value, bool):
                value = _variant_value_str(value)

            used_variant_key_normalized[normalized_key] = value

        # in conda-build target-platform is not returned as part of yaml vars
        # so it's included manually
        # in our case it is always present in build_configuration.variant
        # so we remove it when it's noarch
        if "target_platform" in used_variant_key_normalized and self.noarch:
            used_variant_key_normalized.pop("target_platform")

        return used_variant_key_normalized

    def get_used_loop_vars(self, force_top_level=False, force_global=False):
        used_vars = set(
            self.get_used_vars(force_top_level=force_top_level, force_global=force_global)
        )
        return self.get_loop_vars(subset=set(used_vars))

    def get_section(self, name):
        if not self._rendered:
            section = self.meta.get(name)
        else:
            section = self.meta.get("recipe", {}).get(name)

        if name in OPTIONALLY_ITERABLE_FIELDS:
            if not section:
                return []
            elif isinstance(section, dict):
                return [section]
            elif not isinstance(section, list):
                raise ValueError(f"Expected {name} to be a list")
        else:
            if not section:
                return {}
            elif not isinstance(section, dict):
                raise ValueError(f"Expected {name} to be a dict")

        return section


def render_recipe(
    recipe_path,
    config=None,
    variants=None,
) -> List[MetaData]:
    """Returns a list of tuples, each consisting of

    (metadata-object, needs_download, needs_render_in_env)

    You get one tuple per variant.  Outputs are not factored in here (subpackages won't affect these
    results returned here.)
    """

    metadata = MetaData(recipe_path, config=config)
    recipes = metadata.render_recipes(variants)

    metadatas: list[MetaData] = []
    if not recipes:
        return [metadata]

    for recipe in recipes:
        metadata = MetaData(recipe_path, rendered_recipe=recipe, config=config)
        # just to have the same interface as conda_build
        metadatas.append(metadata)

    return metadatas


def render(
    recipe_path: os.PathLike,
    config: Optional[Config] = None,
    variants: Optional[Dict[str, Any] | None] = None,
    **kwargs,
):
    """Given path to a recipe, return the MetaData object(s) representing that recipe, with jinja2
       templates evaluated.

    Returns a list of (metadata, needs_download, needs_reparse in env) tuples
    """

    config = get_or_merge_config(config, **kwargs)

    arg = recipe_path
    if os.path.isfile(arg):
        if arg.endswith(".yaml"):
            recipe_dir = os.path.dirname(arg)
        else:
            raise ValueError("Recipe don't have a valid extension: %s" % arg)
    else:
        recipe_dir = os.path.abspath(arg)

    metadata_tuples = render_recipe(
        recipe_dir,
        config=config,
        variants=variants,
    )

    # conda-smithy treats list_of_metas[0].config.input_variants as the full
    # variant matrix for the whole feedstock (configure_feedstock.py), not
    # just the first output. Reducing per-output before that point can
    # silently collapse a variant key that this output doesn't use but a
    # sibling output does (e.g. a compiler version on a pure-python output
    # next to a compiled one), so the union of used vars across every output
    # is used instead of each meta's own. This is identical for every meta in
    # the render, so it's computed once.
    all_used_vars: set[str] = set()
    for m in metadata_tuples:
        all_used_vars.update(m.get_used_vars())

    shared_input_variants: Optional[List[Dict]] = None

    for m in metadata_tuples:
        if not hasattr(m.config, "variants") or not m.config.variant:
            m.config.ignore_system_variants = True

            recipe_variants_file = os.path.join(m.path, "variants.yaml")
            if os.path.isfile(recipe_variants_file):
                # keep variant config files passed by the caller. They go
                # after the recipe's own variants.yaml so they override it,
                # matching rattler-build, where `-m` files take precedence
                # over the auto-discovered variants.yaml.
                variant_config_files = [
                    f
                    for f in (m.config.variant_config_files or [])
                    if os.path.abspath(f) != os.path.abspath(recipe_variants_file)
                ]
                m.config.variant_config_files = [recipe_variants_file] + variant_config_files

            used_variant = m.get_used_variant()

            package_variants = rattler_get_package_variants(m, variants=variants)

            m.config.variants = package_variants[:]

            # Compute the shared matrix before `m.config.variant` is pinned
            # below: `get_package_combined_spec` feeds `config.variant` back in
            # as a spec, which would collapse every key that comes only from
            # the recipe's variants.yaml (not from `variants`) to this output's
            # single value.
            if shared_input_variants is None:
                if len(metadata_tuples) == 1:
                    shared_input_variants = m.config.variants
                else:
                    shared_input_variants = rattler_get_package_variants(
                        m, variants=variants, used_vars=all_used_vars
                    )

            # we need to discard variants that we don't use
            for pkg_variant in package_variants[:]:
                for (
                    used_variant_key,
                    used_variant_value,
                ) in used_variant.items():
                    if used_variant_key in pkg_variant:
                        if (
                            # compare as conda-build strings, since conda-smithy passes strings
                            # in variants, but package_variants contain actual types (e.g. bools
                            # from a variants.yaml)
                            _variant_value_str(pkg_variant[used_variant_key])
                            != _variant_value_str(used_variant_value)
                        ):
                            package_variants.remove(pkg_variant)
                            break

            if not package_variants:
                raise ValueError(
                    f"Could not match the variant rattler-build rendered for {m.name()!r} "
                    f"({used_variant}) against any of the variants computed for it "
                    f"({m.config.variants}). Please report this at "
                    "https://github.com/conda-forge/rattler-build-conda-compat/issues"
                )

            m.config.variant = package_variants[0]

            # input_variants is always the full set across every output in
            # this render.  'variants' is the one that gets used mostly, and
            # can be reduced to just this output's own used vars.
            m.config.input_variants = shared_input_variants
            m.config.variants = package_variants

    return [(m, False, False) for m in metadata_tuples]


def _drop_unset_zip_groups(spec: dict) -> None:
    """Drop zip_keys groups whose keys are all absent from ``spec``.

    A conditional variants file can remove every key of a zip group on some
    platforms; rattler-build skips such groups, so do the same here.
    """
    zip_keys = spec.get("zip_keys")
    if not zip_keys:
        return
    kept = [group for group in zip_keys if any(key in spec for key in group)]
    if kept:
        spec["zip_keys"] = kept
    else:
        del spec["zip_keys"]


def get_package_combined_spec(recipedir_or_metadata, config, variants=None):
    # this function is *vendored* version of
    # get_package_combined_spec from conda_build
    # with few changes to support rattler-build

    config = recipedir_or_metadata.config
    namespace = get_selectors(config)
    variants_paths = config.variant_config_files

    specs = OrderedDict(internal_defaults=get_default_variant(config))

    for variant_path in variants_paths:
        specs[variant_path] = parse_recipe_config_file(variant_path, namespace)
        _drop_unset_zip_groups(specs[variant_path])

    # this is the override of the variants from files and args with values from CLI or env vars
    if hasattr(config, "variant") and config.variant:
        specs["config.variant"] = config.variant
    if variants:
        specs["argument_variants"] = variants

    for f, spec in specs.items():
        validate_spec(f, spec)

    # this merges each of the specs, providing a debug message when a given setting is overridden
    #      by a later spec
    combined_spec = combine_specs(specs, log_output=config.verbose)

    return combined_spec, specs


def _reduce_variants(variants: dict | None, used_vars: set[str]) -> tuple[dict, dict]:
    """Reduce variants dict to the used subset

    Avoids combinatorial explosion in rattler_get_package_variants
    for unused variants. ``used_vars`` decides which variables count as used;
    pass the union across every output in a render (rather than just a single
    output's own) to compute the genuine full variant matrix.
    """
    if not variants:
        return {}, {}
    all_variants = variants
    # track the used variables
    all_used_vars = set(used_vars)
    # keep zip_keys when at least one of the keys are used
    # remove when none of the keys in the list are used
    all_zip_keys = variants.get("zip_keys", [])
    used_zip_keys = []
    for zip_key_list in all_zip_keys:
        for zip_key in zip_key_list:
            if zip_key in all_used_vars:
                all_used_vars.update(zip_key_list)
                used_zip_keys.append(zip_key_list)
                break

    # compute reduced variant dict,
    # only containing used keys
    reduced_variants = {key: all_variants[key] for key in all_variants if key in all_used_vars}
    if used_zip_keys:
        reduced_variants["zip_keys"] = used_zip_keys
    if not reduced_variants:
        # nothing used, return original
        return variants, {}

    # keep track of unused variants to put back
    # after exploding the list
    unused_variants = {}
    for key in all_variants:
        if key not in reduced_variants:
            # unused, but get first scalar to make sure it's the right shape
            # in case it's used outside (e.g. in conda-smithy)
            unused_value = all_variants[key]
            if isinstance(unused_value, list) and unused_value:
                unused_value = unused_value[0]

            unused_variants[key] = unused_value
    if all_zip_keys != used_zip_keys:
        unused_variants["zip_keys"] = all_zip_keys
    return reduced_variants, unused_variants


def rattler_get_package_variants(recipedir_or_metadata, config=None, variants=None, used_vars=None):
    # this function is *vendored* version of
    # get_package_variants from conda_build
    # with few changes to support rattler-build

    # reduce variants to used fields before exploding the matrix
    # avoids computing potentially thousands of unused variants
    # in e.g. conda-smithy rerender
    if used_vars is None:
        used_vars = recipedir_or_metadata.get_used_vars()
    reduced_variants, unused_variants = _reduce_variants(variants, used_vars)
    combined_spec, specs = get_package_combined_spec(
        recipedir_or_metadata, config=config, variants=reduced_variants
    )
    package_variants = filter_combined_spec_to_used_keys(combined_spec, specs=specs)
    # restore unused fields after exploding the list
    for pkg_variant in package_variants:
        pkg_variant.update(unused_variants)
    return package_variants
