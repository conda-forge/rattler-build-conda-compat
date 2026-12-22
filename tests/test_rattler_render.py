from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from rattler_build_conda_compat.loader import parse_recipe_config_file
from rattler_build_conda_compat.render import (
    MetaData,
    _drop_unset_zip_groups,
    _rattler_build_supports_no_config,
    render,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_render_recipe(python_recipe: Path, unix_namespace: dict[str, Any], snapshot) -> None:
    variants = parse_recipe_config_file(str(python_recipe / "variants.yaml"), unix_namespace)

    rendered = render(str(python_recipe), variants=variants, platform="linux", arch="64")

    all_used_variants = [meta[0].get_used_variant() for meta in rendered]

    assert len(all_used_variants) == 4

    assert snapshot == all_used_variants


def test_environ_is_passed_to_rattler_build(env_recipe, snapshot) -> None:
    try:
        os.environ["TEST_SHOULD_BE_PASSED"] = "false"
        rendered = render(str(env_recipe), platform="linux", arch="64")
        all_used_variants = [meta[0].meta for meta in rendered]
        assert len(all_used_variants) == 1
        # for this scenario recipe should not be rendered
        assert snapshot == all_used_variants

        os.environ["TEST_SHOULD_BE_PASSED"] = "true"

        rendered = render(str(env_recipe), platform="linux", arch="64")

        all_used_variants = [meta[0].meta for meta in rendered]
        assert len(all_used_variants) == 1
        # for this scenario recipe should be rendered
        assert snapshot == all_used_variants[0]["build_configuration"]["variant"]

    finally:
        os.environ.pop("TEST_SHOULD_BE_PASSED", None)


def test_metadata_parse_recipe_flattens_staging(
    feedstock_dir_with_recipe: Path, data_dir: Path
) -> None:
    """Staging outputs must be merged into inheriting outputs before smithy
    or any other consumer inspects ``MetaData.meta``. rattler-build's
    --render-only drops them, so the compat layer flattens them itself in
    ``parse_recipe()``.
    """
    (feedstock_dir_with_recipe / "recipe" / "recipe.yaml").write_text(
        (data_dir / "staging_outputs.yaml").read_text(),
        encoding="utf8",
    )

    meta = MetaData(feedstock_dir_with_recipe).meta

    names = []
    for output in meta["outputs"]:
        for key in ("package", "staging"):
            section = output.get(key)
            if isinstance(section, dict) and "name" in section:
                names.append(section["name"])
                break
    assert names == ["libfoo"]

    libfoo = meta["outputs"][0]
    assert "inherit" not in libfoo
    assert libfoo["requirements"]["build"]
    assert "source" in libfoo


def test_metadata_with_variant_dependent_context(
    feedstock_dir_with_recipe: Path, data_dir: Path
) -> None:
    """Recipes like vc-feedstock compute context values from variant variables
    (e.g. ``${{ (vcver | split(".")) [0] }}``). Those are only known once the
    variant matrix exists, so parsing the recipe must not require them.
    """
    (feedstock_dir_with_recipe / "recipe" / "recipe.yaml").write_text(
        (data_dir / "variant_context.yaml").read_text(),
        encoding="utf8",
    )

    meta = MetaData(feedstock_dir_with_recipe)

    assert meta.name() == "vc-feedstock"
    assert meta.meta["context"]["vc_major"] == '${{ (vcver | split(".")) [0] }}'


def test_metadata_for_single_output(feedstock_dir_with_recipe: Path, rich_recipe: Path) -> None:
    (feedstock_dir_with_recipe / "recipe" / "recipe.yaml").write_text(
        rich_recipe.read_text(), encoding="utf8"
    )

    rattler_metadata = MetaData(feedstock_dir_with_recipe)

    assert rattler_metadata.name() == "rich"
    assert rattler_metadata.version() == "13.4.2"
    assert rattler_metadata.dist() == "rich-13.4.2-unrendered_0"


def test_metadata_for_multiple_output(feedstock_dir_with_recipe: Path, mamba_recipe: Path) -> None:
    (feedstock_dir_with_recipe / "recipe" / "recipe.yaml").write_text(
        mamba_recipe.read_text(), encoding="utf8"
    )

    rattler_metadata = MetaData(feedstock_dir_with_recipe)

    assert rattler_metadata.name() == "mamba-split"
    assert rattler_metadata.version() == "1.5.8"


def test_metadata_when_rendering_single_output(
    feedstock_dir_with_recipe: Path, rich_recipe: Path
) -> None:
    recipe_path = feedstock_dir_with_recipe / "recipe" / "recipe.yaml"
    (recipe_path).write_text(rich_recipe.read_text(), encoding="utf8")

    rendered = render(str(recipe_path), platform="linux", arch="64")
    meta = rendered[0][0]
    assert meta.name() == "rich"
    assert meta.version() == "13.4.2"
    dist = meta.dist()
    dist_name, dist_version, build_id = dist.split("-")
    assert dist_name == meta.name()
    assert dist_version == meta.version()
    assert build_id.startswith("pyh")
    assert build_id.endswith("_0")


def test_metadata_when_rendering_multiple_output(
    feedstock_dir_with_recipe: Path, multiple_outputs: Path
) -> None:
    recipe_path = feedstock_dir_with_recipe / "recipe" / "recipe.yaml"
    (recipe_path).write_text(multiple_outputs.read_text(), encoding="utf8")

    rendered = render(
        str(recipe_path),
        variants={"python": ["3.12"]},
        platform="linux",
        arch="64",
    )

    assert rendered[0][0].name() == "libmamba"
    assert rendered[0][0].version() == "1.5.8"


def test_used_variant(feedstock_dir_with_recipe: Path, multiple_outputs: Path) -> None:
    recipe_path = feedstock_dir_with_recipe / "recipe" / "recipe.yaml"
    (recipe_path).write_text(multiple_outputs.read_text(), encoding="utf8")

    # e.g. conda-forge, variant file may include variants
    # on outputs from the given package
    variants = {
        "libmamba": ["1", "2"],
        "unused": ["scalar"],
        "python": ["3.12", "3.13"],
    }
    rendered = render(str(recipe_path), variants=variants, platform="linux", arch="64")
    # 3 outputs, 2 of which use python
    assert len(rendered) == 5
    meta = rendered[-1][0]
    assert "libmamba" not in meta.get_used_vars()
    assert "libmamba" not in meta.get_used_variant()
    assert "python" in meta.get_used_variant()
    assert "python" in meta.get_used_variant()

    # make sure unused variants are still in the variant dicts,
    # but reduced to first scalar
    assert "libmamba" in meta.config.variant
    for variant in meta.config.variants:
        assert variant["libmamba"] == "1"

    assert "unused" in meta.config.variant


def test_used_variant_dotted_output_name(
    feedstock_dir_with_recipe: Path, dotted_output_name: Path
) -> None:
    recipe_path = feedstock_dir_with_recipe / "recipe" / "recipe.yaml"
    (recipe_path).write_text(dotted_output_name.read_text(), encoding="utf8")

    # rattler-build normalizes "-" and "." in variant keys to "_", so the
    # variant file key for the output "libfoo-4.0" is "libfoo_4_0"
    variants = {"libfoo_4_0": ["4.0"]}
    rendered = render(str(recipe_path), variants=variants, platform="linux", arch="64")
    # one entry per output
    assert len(rendered) == 2
    meta = rendered[-1][0]
    assert meta.name() == "libfoo"
    # the exact pin on the sibling output must not be reported as a used variant
    assert "libfoo_4_0" not in meta.get_used_vars()
    assert "libfoo_4_0" not in meta.get_used_variant()

    # the key keeps its value from the variant config
    assert meta.config.variant["libfoo_4_0"] == "4.0"


def test_input_variants_reflects_full_output_matrix(
    feedstock_dir_with_recipe: Path, multiple_outputs_variant_collapse: Path
) -> None:
    """Regression test for
    https://github.com/conda-forge/rattler-build-conda-compat/issues/134.

    conda-smithy reads ``list_of_metas[0].config.input_variants`` and treats
    it as the full variant matrix for the whole feedstock
    (``configure_feedstock.py``). If the first output doesn't loop over a
    variant key that a later output does, ``input_variants`` must still carry
    every value for that key -- collapsing it to a single value silently
    drops the sibling output from CI.
    """
    recipe_path = feedstock_dir_with_recipe / "recipe" / "recipe.yaml"
    (recipe_path).write_text(multiple_outputs_variant_collapse.read_text(), encoding="utf8")

    variants = {"python": ["3.12", "3.13"], "extra_lib_version": ["1.0", "2.0"]}
    rendered = render(str(recipe_path), variants=variants, platform="linux", arch="64")

    first_meta = rendered[0][0]
    assert first_meta.name() == "repro"
    # this output never references extra_lib_version
    assert "extra_lib_version" not in first_meta.get_used_vars()

    input_variant_values = {
        v["extra_lib_version"] for v in first_meta.config.input_variants if "extra_lib_version" in v
    }
    assert input_variant_values == {"1.0", "2.0"}


def test_input_variants_keeps_keys_from_recipe_variants_file(
    feedstock_dir_with_recipe: Path, staging_use_keys_variants_file: Path
) -> None:
    """Regression test for https://github.com/prefix-dev/rattler-build/issues/2968.

    A key that comes only from the recipe's own variants.yaml (not from the
    ``variants`` argument) must keep all of its values in ``input_variants``.
    It used to collapse to the first output's value because the shared matrix
    was computed after that output's ``config.variant`` had been pinned.
    """
    recipe_dir = feedstock_dir_with_recipe / "recipe"
    (recipe_dir / "recipe.yaml").write_text(
        staging_use_keys_variants_file.read_text(), encoding="utf8"
    )
    (recipe_dir / "variants.yaml").write_text("hardening:\n  - none\n  - debug\n", encoding="utf8")

    variants = {"c_compiler": ["gcc"], "c_compiler_version": ["14"]}
    rendered = render(
        str(recipe_dir / "recipe.yaml"), variants=variants, platform="linux", arch="64"
    )

    repro_metas = [meta for meta, _, _ in rendered if meta.name() == "repro"]
    assert {meta.config.variant["hardening"] for meta in repro_metas} == {"none", "debug"}

    for meta, _, _ in rendered:
        assert {v["hardening"] for v in meta.config.input_variants} == {"none", "debug"}


def test_bool_variant_from_recipe_variants_file(
    feedstock_dir_with_recipe: Path, bool_variant_from_variants_file: Path
) -> None:
    """Regression test for
    https://github.com/conda-forge/rattler-build-conda-compat/issues/137.

    A boolean from the recipe's variants.yaml is reported by rattler-build as
    a bool and spelled ``"true"`` / ``"false"`` by `get_used_variant`, while
    the candidate variants hold Python bools. Comparing them with plain
    `str()` (``"False"`` vs ``"false"``) dropped every candidate and
    `render()` failed with ``IndexError``.
    """
    recipe_dir = feedstock_dir_with_recipe / "recipe"
    (recipe_dir / "recipe.yaml").write_text(
        bool_variant_from_variants_file.read_text(), encoding="utf8"
    )
    (recipe_dir / "variants.yaml").write_text("with_cfg:\n  - true\n  - false\n", encoding="utf8")

    rendered = render(
        str(recipe_dir / "recipe.yaml"), variants={"python": ["3.12"]}, platform="linux", arch="64"
    )

    tool_metas = [meta for meta, _, _ in rendered if meta.name() == "repro-tool"]
    assert {meta.config.variant["with_cfg"] for meta in tool_metas} == {True, False}
    for meta in tool_metas:
        assert meta.get_used_variant()["with_cfg"] == str(meta.config.variant["with_cfg"]).lower()


def test_bool_roundtrip(feedstock_dir_with_recipe: Path, py_abi3_recipe: Path) -> None:
    recipe_path = feedstock_dir_with_recipe / "recipe" / "recipe.yaml"
    (recipe_path).write_text(py_abi3_recipe.read_text(), encoding="utf8")

    # conda-build variants are all always strings
    # booleans 'true' and 'false' should be treated as bools
    # during render, but still return conda-build-style string values in used variant dict
    variants = {
        "is_abi3": ["true", "false"],
        "python": ["3.12", "3.13"],
        "zip_keys": [
            ["python", "is_abi3"],
        ],
    }
    rendered = render(str(recipe_path), variants=variants, platform="linux", arch="64")
    # 2 outputs, one is_abi3=true, one is_abi3=false
    assert len(rendered) == 2
    metas_by_abi3 = {
        meta[0].meta["build_configuration"]["variant"]["is_abi3"]: meta[0] for meta in rendered
    }
    meta_abi3, meta_noabi3 = metas_by_abi3[True], metas_by_abi3[False]
    # make sure result is still conda-build-style string
    assert meta_abi3.get_used_variant()["is_abi3"] == "true"
    assert meta_noabi3.get_used_variant()["is_abi3"] == "false"

    # make sure it was treated as a bool during render
    assert meta_abi3.meta["build_configuration"]["variant"]["is_abi3"] is True
    assert meta_noabi3.meta["build_configuration"]["variant"]["is_abi3"] is False
    assert "python-abi3" in meta_abi3.meta["recipe"]["requirements"]["host"]
    assert "python-abi3" not in meta_noabi3.meta["recipe"]["requirements"]["host"]


def test_variant_config_files_are_passed_to_rattler_build(
    feedstock_dir_with_recipe: Path,
) -> None:
    """Regression test for
    https://github.com/conda-forge/rattler-build-conda-compat/issues/112.

    Variant config files given to `render()` (as for ``conda_build.api.render``)
    must reach rattler-build, or recipes using their keys fail to render.
    """
    recipe_dir = feedstock_dir_with_recipe / "recipe"
    (recipe_dir / "recipe.yaml").write_text(
        """\
package:
  name: cdt-repro
  version: "1.0"
build:
  number: ${{ cdt_build_number | int }}
  string: ${{ distro }}_${{ cdt_build_number }}
  noarch: generic
  script: echo hi
""",
        encoding="utf8",
    )
    config_file = feedstock_dir_with_recipe / "conda_build_config.yaml"
    config_file.write_text(
        'cdt_build_number:\n  - "111"\ndistro:\n  - alma9\n  - centos7\n', encoding="utf8"
    )

    rendered = render(
        str(recipe_dir),
        variant_config_files=[str(config_file)],
        platform="linux",
        arch="64",
    )

    assert {meta.build_id() for meta, _, _ in rendered} == {"alma9_111", "centos7_111"}
    assert {meta.build_number() for meta, _, _ in rendered} == {111}


def test_staging_recipe_renders_without_symlinks(
    feedstock_dir_with_recipe: Path, staging_use_keys_variants_file: Path, monkeypatch
) -> None:
    """Regression test for
    https://github.com/conda-forge/rattler-build-conda-compat/issues/120.

    Creating symlinks fails on Windows without developer mode; the recipe
    files must then be copied instead.
    """

    def no_symlinks(*_args: object, **_kwargs: object) -> None:
        msg = "symbolic link privilege not held"
        raise OSError(msg)

    monkeypatch.setattr(os, "symlink", no_symlinks)

    recipe_dir = feedstock_dir_with_recipe / "recipe"
    (recipe_dir / "recipe.yaml").write_text(
        staging_use_keys_variants_file.read_text(), encoding="utf8"
    )
    (recipe_dir / "variants.yaml").write_text("hardening:\n  - none\n  - debug\n", encoding="utf8")
    (recipe_dir / "patches").mkdir()
    (recipe_dir / "patches" / "fix.patch").write_text("", encoding="utf8")

    rendered = render(
        str(recipe_dir / "recipe.yaml"),
        variants={"c_compiler": ["gcc"], "c_compiler_version": ["14"]},
        platform="linux",
        arch="64",
    )

    repro_metas = [meta for meta, _, _ in rendered if meta.name() == "repro"]
    assert {meta.config.variant["hardening"] for meta in repro_metas} == {"none", "debug"}


@pytest.mark.skipif(
    not _rattler_build_supports_no_config(),
    reason="rattler-build does not support --no-config",
)
def test_user_pixi_config_is_ignored(
    feedstock_dir_with_recipe: Path, tmp_path: Path, monkeypatch
) -> None:
    """Regression test for
    https://github.com/conda-forge/rattler-build-conda-compat/issues/135.

    A user's pixi config with ``default-channels`` must not leak into the
    render (it used to clash with ``channel_sources``).
    """
    pixi_home = tmp_path / "pixi-home"
    pixi_home.mkdir()
    (pixi_home / "config.toml").write_text(
        'default-channels = ["https://prefix.dev/meso-forge", "conda-forge"]\n',
        encoding="utf8",
    )
    monkeypatch.setenv("PIXI_HOME", str(pixi_home))

    recipe_dir = feedstock_dir_with_recipe / "recipe"
    (recipe_dir / "recipe.yaml").write_text(
        'package:\n  name: repro\n  version: "0.1.0"\nbuild:\n  script: echo hi\n',
        encoding="utf8",
    )

    rendered = render(
        str(recipe_dir),
        variants={
            "channel_sources": ["conda-forge"],
            "channel_targets": ["conda-forge main"],
            "target_platform": ["linux-64"],
        },
        platform="linux",
        arch="64",
    )

    assert [meta.name() for meta, _, _ in rendered] == ["repro"]


def test_variant_config_files_override_recipe_variants_file(
    feedstock_dir_with_recipe: Path,
) -> None:
    """Variant config files passed to `render()` narrow the recipe's own
    variants.yaml, as `-m` files do in rattler-build.
    """
    recipe_dir = feedstock_dir_with_recipe / "recipe"
    (recipe_dir / "recipe.yaml").write_text(
        'package:\n  name: repro\n  version: "1.0"\n'
        "build:\n  string: ${{ flavor }}_0\n  script: echo hi\n",
        encoding="utf8",
    )
    (recipe_dir / "variants.yaml").write_text("flavor:\n  - a\n  - b\n", encoding="utf8")
    config_file = feedstock_dir_with_recipe / "ci.yaml"
    config_file.write_text("flavor:\n  - b\n", encoding="utf8")

    rendered = render(
        str(recipe_dir),
        variant_config_files=[str(config_file)],
        platform="linux",
        arch="64",
    )

    assert [meta.build_id() for meta, _, _ in rendered] == ["b_0"]
    for meta, _, _ in rendered:
        assert meta.config.variant["flavor"] == "b"
        assert {v["flavor"] for v in meta.config.input_variants} == {"b"}


_CONDITIONAL_ZIP_VARIANTS = """\
c_compiler:
  - if: not unix and x86_64
    then: [vs, gcc]
c_compiler_version:
  - if: not unix and x86_64
    then: ["2022", "15"]
zip_keys:
  - - c_compiler
    - c_compiler_version
"""


def _write_zip_recipe(recipe_dir: Path, variants: str) -> None:
    (recipe_dir / "recipe.yaml").write_text(
        'package:\n  name: repro\n  version: "1.0"\n'
        "build:\n"
        '  string: ${{ c_compiler | default("none") }}_${{ c_compiler_version | default("0") }}_0\n'
        "  script: echo hi\n",
        encoding="utf8",
    )
    (recipe_dir / "variants.yaml").write_text(variants, encoding="utf8")


def test_zip_group_with_all_keys_conditioned_out_is_skipped(
    feedstock_dir_with_recipe: Path,
) -> None:
    recipe_dir = feedstock_dir_with_recipe / "recipe"
    _write_zip_recipe(recipe_dir, _CONDITIONAL_ZIP_VARIANTS)

    rendered = render(str(recipe_dir), platform="linux", arch="64")

    assert len(rendered) == 1
    for meta, _, _ in rendered:
        assert "c_compiler_version" not in meta.config.variant or (
            meta.config.variant["c_compiler_version"] not in ("2022", "15")
        )


def test_zip_group_is_kept_when_keys_are_set(feedstock_dir_with_recipe: Path) -> None:
    recipe_dir = feedstock_dir_with_recipe / "recipe"
    _write_zip_recipe(recipe_dir, _CONDITIONAL_ZIP_VARIANTS)

    rendered = render(str(recipe_dir), platform="win", arch="64")

    # zipped: 2 combinations, not 4
    assert len(rendered) == 2


def test_drop_unset_zip_groups_keeps_partially_set_groups() -> None:
    spec = {
        "c_compiler": ["gcc"],
        "zip_keys": [["c_compiler", "c_compiler_version"], ["a", "b"]],
    }

    _drop_unset_zip_groups(spec)

    assert spec["zip_keys"] == [["c_compiler", "c_compiler_version"]]

    empty: dict = {"zip_keys": [["a", "b"]]}
    _drop_unset_zip_groups(empty)
    assert "zip_keys" not in empty


def test_staging_script_env_vars_are_used(
    feedstock_dir_with_recipe: Path, staging_script_env: Path
) -> None:
    """Regression test for
    https://github.com/conda-forge/rattler-build-conda-compat/issues/150.

    Variant variables referenced only in a staging output's ``build.script.env``
    are used by every output inheriting from it (as rattler-build reports when
    rendering the staging recipe natively), so they must not be dropped.
    """
    recipe_dir = feedstock_dir_with_recipe / "recipe"
    (recipe_dir / "recipe.yaml").write_text(staging_script_env.read_text(), encoding="utf8")

    variants = {
        "c_compiler": ["gcc"],
        "c_compiler_version": ["14"],
        "meson_cpu_family": ["aarch64", "x86_64"],
        "uname_machine": ["aarch64", "x86_64"],
        "zip_keys": [["meson_cpu_family", "uname_machine"]],
    }
    rendered = render(
        str(recipe_dir / "recipe.yaml"), variants=variants, platform="linux", arch="64"
    )

    assert len(rendered) == 4
    for meta, _, _ in rendered:
        assert {"meson_cpu_family", "uname_machine"} <= meta.get_used_vars()
        assert {v["meson_cpu_family"] for v in meta.config.input_variants} == {
            "aarch64",
            "x86_64",
        }
