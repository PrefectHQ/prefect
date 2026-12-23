from pathlib import Path

import pytest

from prefect.settings import sources

TEST_MODE_VARS = (
    "PREFECT_TEST_MODE",
    "PREFECT_UNIT_TEST_MODE",
    "PREFECT_TESTING_UNIT_TEST_MODE",
    "PREFECT_TESTING_TEST_MODE",
)


@pytest.fixture
def clear_test_mode_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in TEST_MODE_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize("var", TEST_MODE_VARS)
@pytest.mark.parametrize("value", ["false", "False", "0", "no", "off", ""])
def test_is_test_mode_false_like_values(
    clear_test_mode_env: None,
    monkeypatch: pytest.MonkeyPatch,
    var: str,
    value: str,
) -> None:
    monkeypatch.setenv(var, value)
    assert sources._is_test_mode() is False


@pytest.mark.parametrize("var", TEST_MODE_VARS)
@pytest.mark.parametrize("value", ["true", "True", "1", "yes"])
def test_is_test_mode_true_like_values(
    clear_test_mode_env: None,
    monkeypatch: pytest.MonkeyPatch,
    var: str,
    value: str,
) -> None:
    monkeypatch.setenv(var, value)
    assert sources._is_test_mode() is True


def test_is_test_mode_unset(clear_test_mode_env: None) -> None:
    assert sources._is_test_mode() is False


def test_is_test_mode_multiple_vars(
    clear_test_mode_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PREFECT_TEST_MODE", "false")
    monkeypatch.setenv("PREFECT_UNIT_TEST_MODE", "0")
    assert sources._is_test_mode() is False

    monkeypatch.setenv("PREFECT_TESTING_TEST_MODE", "1")
    assert sources._is_test_mode() is True


def test_profiles_path_and_loader_respect_false_test_mode(
    clear_test_mode_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    default_profiles = tmp_path / "default_profiles.toml"
    custom_profiles = tmp_path / "custom_profiles.toml"
    default_profiles.write_text(
        'active = "ephemeral"\n[profiles.ephemeral]\n', encoding="utf-8"
    )
    custom_profiles.write_text(
        'active = "prod"\n[profiles.prod]\nPREFECT_API_URL = "https://example.invalid/api"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(sources, "DEFAULT_PROFILES_PATH", default_profiles)
    monkeypatch.setenv("PREFECT_PROFILES_PATH", str(custom_profiles))
    monkeypatch.setenv("PREFECT_TEST_MODE", "false")

    assert sources._get_profiles_path() == custom_profiles

    class FakeField:
        validation_alias = None

    class FakeSettingsCls:
        model_fields = {"api_url": FakeField()}

    loader = sources.ProfileSettingsTomlLoader.__new__(sources.ProfileSettingsTomlLoader)
    loader.settings_cls = FakeSettingsCls
    loader.config = {"env_prefix": "PREFECT_"}
    loader.profile_settings = {"PREFECT_API_URL": "https://example.invalid/api"}
    loader.field_is_complex = lambda f: False
    loader.prepare_field_value = lambda n, f, v, c: v

    assert loader() == {"api_url": "https://example.invalid/api"}

    monkeypatch.setenv("PREFECT_TEST_MODE", "true")
    assert sources._get_profiles_path() == default_profiles
    assert loader() == {}
