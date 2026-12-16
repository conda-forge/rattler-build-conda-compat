from pathlib import Path

from rattler_build_conda_compat.modify_recipe import update_build_number, update_version


def _text_with_replacements(orig_text: str, rpls: list[dict[str, str]]) -> list[str]:
    def _do_replace(text: str, rpl: list[dict[str, str]]) -> str:
        for k, v in rpl.items():
            text = text.replace(k, v)
        return text

    return [_do_replace(orig_text, rpl) for rpl in rpls]


def test_build_number_mod(data_dir: Path) -> None:
    tests = data_dir / "build_number"
    result = update_build_number(tests / "test_1/recipe.yaml", 0)
    expected = tests / "test_1/expected.yaml"
    assert result == expected.read_text()

    result = update_build_number(tests / "test_2/recipe.yaml", 0)
    expected = tests / "test_2/expected.yaml"
    assert result == expected.read_text()


def test_version_mod(data_dir: Path) -> None:
    tests = data_dir / "version"
    test_recipes = [tests / "test_1/recipe.yaml", tests / "test_2/recipe.yaml"]

    replacements = [
        {},
        {
            "5994fbb81f1678325862414f58328cdc2c46d47efa1f23218e9416a4da431ce2": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        },
    ]
    for recipe in test_recipes:
        result = update_version(recipe, "0.25.0", None)
        expected = recipe.parent / "expected.yaml"
        assert any(
            result == val for val in _text_with_replacements(expected.read_text(), replacements)
        )

    test_python = tests / "test_3/recipe.yaml"
    result = update_version(test_python, "1.9.0", None)
    expected = test_python.parent / "expected.yaml"
    assert any(result == val for val in _text_with_replacements(expected.read_text(), replacements))

    test_cran = tests / "test_4/recipe.yaml"
    result = update_version(test_cran, "1.1-30", None)
    expected = test_cran.parent / "expected.yaml"
    assert any(result == val for val in _text_with_replacements(expected.read_text(), replacements))


def test_multi_source(data_dir: Path) -> None:
    tests = data_dir / "version"
    test_recipe = tests / "embree/recipe.yaml"
    result = update_version(test_recipe, "3.7.0", None)
    expected = test_recipe.parent / "expected.yaml"
    replacements = [
        {},
        {
            "671a3aa7cc1c8501f1290dd051b42a337a692ea6552a07436779439d649e3e29": "bef140a1a96994029153dca8c00b1750b9a5a764fb9db2dc68d7bb40e8a29e8a"
        },
    ]

    def _do_replace(text: str, rpl: list[dict[str, str]]) -> str:
        for k, v in rpl.items():
            text = text.replace(k, v)
        return text

    assert any(result == val for val in _text_with_replacements(expected.read_text(), replacements))


def test_mpich(data_dir: Path) -> None:
    tests = data_dir / "version"
    test_recipe = tests / "mpich/recipe.yaml"
    result = update_version(test_recipe, "4.1.1", None)
    print(result)
    expected = test_recipe.parent / "expected.yaml"
    assert result == expected.read_text()
