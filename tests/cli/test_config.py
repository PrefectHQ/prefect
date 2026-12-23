import json
import os
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path

import pytest
import toml

import prefect.context
import prefect.settings
from prefect.context import use_profile
from prefect.logging.configuration import setup_logging
from prefect.settings import (
    PREFECT_API_KEY,
    PREFECT_CLIENT_RETRY_EXTRA_CODES,
    PREFECT_LOGGING_TO_API_MAX_LOG_SIZE,
    PREFECT_PROFILES_PATH,
    PREFECT_SERVER_DATABASE_TIMEOUT,
    PREFECT_SERVER_EPHEMERAL_ENABLED,
    PREFECT_TEST_SETTING,
    Profile,
    ProfilesCollection,
    load_profiles,
    save_profiles,
    temporary_settings,
)
from prefect.settings.legacy import _get_valid_setting_names
from prefect.testing.cli import invoke_and_assert
from prefect.utilities.filesystem import tmpchdir

# Source strings displayed by `prefect config view`
FROM_DEFAULT = "(from defaults)"
FROM_ENV = "(from env)"
FROM_PROFILE = "(from profile)"
FROM_DOT_ENV = "(from .env file)"
FROM_PREFECT_TOML = "(from prefect.toml)"
FROM_PYPROJECT_TOML = "(from pyproject.toml)"


@pytest.fixture(autouse=True)
def interactive_console(monkeypatch):
    monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: True)

    # `readchar` does not like the fake stdin provided by typer isolation so we provide
    # a version that does not require a fd to be attached
    def readchar():
        sys.stdin.flush()
        position = sys.stdin.tell()
        if not sys.stdin.read():
            print("TEST ERROR: CLI is attempting to read input but stdin is empty.")
            raise SystemExit(-2)
        else:
            sys.stdin.seek(position)
        return sys.stdin.read(1)

    monkeypatch.setattr("readchar._posix_read.readchar", readchar)


@pytest.fixture(autouse=True)
def temporary_profiles_path(tmp_path):
    path = tmp_path / "profiles.toml"
    with temporary_settings({PREFECT_PROFILES_PATH: path}):
        yield path


@pytest.fixture(autouse=True)
def restore_logging_setup() -> Generator[None, None, None]:
    yield
    # Tests that invoke the CLI outside of test mode (e.g. with a fresh profile) run
    # `setup_logging()` with default settings, which lowers the process-wide `prefect`
    # logger level to INFO and drops DEBUG logs in later tests on the same worker.
    setup_logging(incremental=False)


def test_set_using_default_profile():
    with use_profile("ephemeral"):
        invoke_and_assert(
            ["config", "set", "PREFECT_TEST_SETTING=DEBUG"],
            expected_output="""
                Set 'PREFECT_TEST_SETTING' to 'DEBUG'.
                Updated profile 'ephemeral'.
                """,
        )

    profiles = load_profiles()
    assert "ephemeral" in profiles
    assert profiles["ephemeral"].settings == {
        PREFECT_TEST_SETTING: "DEBUG",
        PREFECT_SERVER_EPHEMERAL_ENABLED: "true",
    }


def test_set_legacy_alias_overrides_canonical_default_in_profile():
    with use_profile("ephemeral"):
        invoke_and_assert(
            ["config", "set", "PREFECT_SERVER_ALLOW_EPHEMERAL_MODE=false"],
            expected_output="""
                Set 'PREFECT_SERVER_ALLOW_EPHEMERAL_MODE' to 'false'.
                Updated profile 'ephemeral'.
                """,
        )

    profiles = load_profiles()
    assert "ephemeral" in profiles
    assert profiles["ephemeral"].settings == {
        PREFECT_SERVER_EPHEMERAL_ENABLED: "false",
    }
    env_vars = profiles["ephemeral"].to_environment_variables()
    assert "PREFECT_SERVER_ALLOW_EPHEMERAL_MODE" not in env_vars
    assert env_vars.get("PREFECT_SERVER_EPHEMERAL_ENABLED") == "false"


@pytest.mark.parametrize(
    "profile_settings",
    [
        'PREFECT_SERVER_DATABASE_TIMEOUT = "99"\nPREFECT_API_DATABASE_TIMEOUT = "42"\n',
        'PREFECT_API_DATABASE_TIMEOUT = "42"\nPREFECT_SERVER_DATABASE_TIMEOUT = "99"\n',
    ],
)
def test_validate_preserves_canonical_value_when_alias_present_in_profile(
    monkeypatch: pytest.MonkeyPatch,
    temporary_profiles_path: Path,
    profile_settings: str,
):
    """Canonical setting values take precedence over legacy aliases in profiles."""
    for key in list(os.environ):
        if key.startswith("PREFECT_"):
            monkeypatch.delenv(key, raising=False)

    temporary_profiles_path.write_text(
        f'active = "foo"\n\n[profiles.foo]\n{profile_settings}'
    )

    with prefect.context.use_profile("foo"):
        result = invoke_and_assert(["config", "validate"])

    assert result.exit_code == 0
    assert "Configuration valid!" in result.stdout

    profiles = load_profiles(include_defaults=False)
    assert profiles["foo"].settings == {PREFECT_SERVER_DATABASE_TIMEOUT: "99"}
    assert (
        "PREFECT_API_DATABASE_TIMEOUT" not in profiles["foo"].to_environment_variables()
    )


def test_set_using_profile_flag():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        ["--profile", "foo", "config", "set", "PREFECT_TEST_SETTING=DEBUG"],
        expected_output="""
            Set 'PREFECT_TEST_SETTING' to 'DEBUG'.
            Updated profile 'foo'.
            """,
    )

    profiles = load_profiles()
    assert "foo" in profiles
    assert profiles["foo"].settings == {PREFECT_TEST_SETTING: "DEBUG"}


def test_set_with_unknown_setting():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        ["--profile", "foo", "config", "set", "PREFECT_FOO=BAR"],
        expected_output="""
            Unknown setting name 'PREFECT_FOO'.
            """,
        expected_code=1,
    )


@pytest.mark.parametrize("setting", ["PREFECT_HOME", "PREFECT_PROFILES_PATH"])
def test_set_with_disallowed_setting(setting):
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        ["--profile", "foo", "config", "set", f"{setting}=BAR"],
        expected_output=f"""
            Setting {setting!r} cannot be changed with this command. Use an environment variable instead.
            """,
        expected_code=1,
    )


def test_set_with_invalid_value_type():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        ["--profile", "foo", "config", "set", "PREFECT_SERVER_DATABASE_TIMEOUT=HELLO"],
        expected_output_contains="Input should be a valid number",
        expected_code=1,
    )

    profiles = load_profiles()
    assert PREFECT_SERVER_DATABASE_TIMEOUT not in profiles["foo"].settings, (
        "The setting should not be saved"
    )


def test_set_with_invalid_value_for_union_type():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    result = invoke_and_assert(
        [
            "--profile",
            "foo",
            "config",
            "set",
            "PREFECT_FLOWS_DEFAULT_RETRY_DELAY_SECONDS=HELLO",
        ],
        expected_output_contains="Input should be a valid number",
        expected_code=1,
    )

    # One heading for the setting, with an error for each member of the union.
    assert result.stdout.count("Validation error(s) for setting") == 1
    assert "PREFECT_FLOWS_DEFAULT_RETRY_DELAY_SECONDS" not in {
        setting.name for setting in load_profiles()["foo"].settings
    }


def test_set_with_unparsable_setting():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        ["--profile", "foo", "config", "set", "PREFECT_FOO_BAR"],
        expected_output="""
            Failed to parse argument 'PREFECT_FOO_BAR'. Use the format 'VAR=VAL'.
            """,
        expected_code=1,
    )


def test_set_setting_with_equal_sign_in_value():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        ["--profile", "foo", "config", "set", "PREFECT_API_KEY=foo=bar"],
        expected_output="""
            Set 'PREFECT_API_KEY' to 'foo=bar'.
            Updated profile 'foo'.
            """,
    )

    profiles = load_profiles()
    assert "foo" in profiles
    assert profiles["foo"].settings == {PREFECT_API_KEY: "foo=bar"}


def test_set_multiple_settings():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        [
            "--profile",
            "foo",
            "config",
            "set",
            "PREFECT_API_KEY=FOO",
            "PREFECT_TEST_SETTING=DEBUG",
        ],
        expected_output="""
            Set 'PREFECT_API_KEY' to 'FOO'.
            Set 'PREFECT_TEST_SETTING' to 'DEBUG'.
            Updated profile 'foo'.
            """,
    )

    profiles = load_profiles()
    assert "foo" in profiles
    assert profiles["foo"].settings == {
        PREFECT_TEST_SETTING: "DEBUG",
        PREFECT_API_KEY: "FOO",
    }


def test_unset_retains_other_keys():
    save_profiles(
        ProfilesCollection(
            [
                Profile(
                    name="foo",
                    settings={
                        PREFECT_TEST_SETTING: "DEBUG",
                        PREFECT_API_KEY: "FOO",
                    },
                )
            ],
            active=None,
        )
    )

    invoke_and_assert(
        [
            "--profile",
            "foo",
            "config",
            "unset",
            "PREFECT_API_KEY",
        ],
        user_input="y",
        expected_output_contains="""
            Unset 'PREFECT_API_KEY'.
            Updated profile 'foo'.
            """,
    )

    profiles = load_profiles()
    assert "foo" in profiles
    assert profiles["foo"].settings == {PREFECT_TEST_SETTING: "DEBUG"}


@pytest.mark.parametrize(
    "setting, toml_value, secret",
    [
        ("PREFECT_SERVER_API_AUTH_STRING", "12345", "12345"),
        ("PREFECT_CLIENT_CUSTOM_HEADERS", '"{not-json secret-token"', "secret-token"),
    ],
)
def test_unset_repairs_active_profile_with_invalid_value(
    tmp_path: Path, setting: str, toml_value: str, secret: str
):
    # The profile loader is off in test mode, so this runs the CLI without it.
    profiles_path = tmp_path / "profiles.toml"
    profiles_path.write_text(
        f'active = "foo"\n\n[profiles.foo]\n{setting} = {toml_value}\n'
    )
    env = {key: value for key, value in os.environ.items() if "PREFECT" not in key}
    env.update(PREFECT_PROFILES_PATH=str(profiles_path), PREFECT_HOME=str(tmp_path))

    result = subprocess.run(
        [sys.executable, "-m", "prefect", "config", "unset", setting, "-y"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert f"Unset {setting!r}." in output
    assert secret not in output
    assert setting not in profiles_path.read_text()


def test_validate_reports_invalid_value_without_printing_it(
    temporary_profiles_path: Path,
):
    temporary_profiles_path.write_text(
        'active = "foo"\n\n[profiles.foo]\nPREFECT_SERVER_API_AUTH_STRING = 12345\n'
    )
    profile = load_profiles()["foo"]

    with prefect.context.SettingsContext(
        profile=profile, settings=prefect.settings.get_current_settings()
    ):
        result = invoke_and_assert(
            ["config", "validate"],
            expected_output_contains="PREFECT_SERVER_API_AUTH_STRING",
            expected_code=1,
        )

    assert "12345" not in result.stdout + result.stderr


@pytest.mark.parametrize("command", [["profile", "ls"], ["profiles", "ls"]])
def test_profile_commands_run_with_invalid_value_in_active_profile(
    tmp_path: Path, command: list[str]
):
    # The profile loader is off in test mode, so this runs the CLI without it.
    profiles_path = tmp_path / "profiles.toml"
    profiles_path.write_text(
        'active = "foo"\n\n[profiles.foo]\nPREFECT_SERVER_API_AUTH_STRING = 12345\n'
    )
    env = {key: value for key, value in os.environ.items() if "PREFECT" not in key}
    env.update(PREFECT_PROFILES_PATH=str(profiles_path), PREFECT_HOME=str(tmp_path))

    result = subprocess.run(
        [sys.executable, "-m", "prefect", *command],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "foo" in result.stdout
    assert "PREFECT_SERVER_API_AUTH_STRING" in result.stderr
    assert "12345" not in output


def test_unset_warns_if_present_in_environment(monkeypatch):
    monkeypatch.setenv("PREFECT_API_KEY", "TEST")
    save_profiles(
        ProfilesCollection(
            [
                Profile(
                    name="foo",
                    settings={PREFECT_API_KEY: "FOO"},
                )
            ],
            active=None,
        )
    )

    invoke_and_assert(
        [
            "--profile",
            "foo",
            "config",
            "unset",
            "PREFECT_API_KEY",
        ],
        user_input="y",
        expected_output_contains="""
            Unset 'PREFECT_API_KEY'.
            'PREFECT_API_KEY' is also set by an environment variable. Use `unset PREFECT_API_KEY` to clear it.
            Updated profile 'foo'.
            """,
    )

    profiles = load_profiles()
    assert "foo" in profiles
    assert profiles["foo"].settings == {}


def test_unset_with_unknown_setting():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        ["--profile", "foo", "config", "unset", "PREFECT_FOO"],
        expected_output="""
            Unknown setting name 'PREFECT_FOO'.
            """,
        expected_code=1,
    )


def test_unset_with_unknown_setting_containing_markup():
    save_profiles(ProfilesCollection([Profile(name="foo", settings={})], active=None))

    invoke_and_assert(
        ["--profile", "foo", "config", "unset", "foo[/x]"],
        expected_output="""
            Unknown setting name 'foo[/x]'.
            """,
        expected_code=1,
    )


def test_unset_with_setting_not_in_profile():
    save_profiles(
        ProfilesCollection(
            [
                Profile(
                    name="foo",
                    settings={PREFECT_API_KEY: "FOO"},
                )
            ],
            active=None,
        )
    )

    invoke_and_assert(
        [
            "--profile",
            "foo",
            "config",
            "unset",
            "PREFECT_TEST_SETTING",
        ],
        expected_output="""
           'PREFECT_TEST_SETTING' is not set in profile 'foo'.
            """,
        expected_code=1,
    )


def test_unset_multiple_settings():
    save_profiles(
        ProfilesCollection(
            [
                Profile(
                    name="foo",
                    settings={
                        PREFECT_TEST_SETTING: "DEBUG",
                        PREFECT_API_KEY: "FOO",
                    },
                )
            ],
            active=None,
        )
    )

    invoke_and_assert(
        [
            "--profile",
            "foo",
            "config",
            "unset",
            "PREFECT_API_KEY",
            "PREFECT_TEST_SETTING",
        ],
        user_input="y",
        expected_output_contains="""
            Unset 'PREFECT_API_KEY'.
            Unset 'PREFECT_TEST_SETTING'.
            Updated profile 'foo'.
            """,
    )

    profiles = load_profiles()
    assert "foo" in profiles
    assert profiles["foo"].settings == {}


def test_view_excludes_unset_settings_without_show_defaults_flag(monkeypatch):
    # Clear the environment
    for key in _get_valid_setting_names(prefect.settings.Settings):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT", "2.5")

    with prefect.context.use_profile(
        prefect.settings.Profile(
            name="foo",
            settings={
                PREFECT_SERVER_DATABASE_TIMEOUT: 2.0,
                PREFECT_LOGGING_TO_API_MAX_LOG_SIZE: 1000001,
            },
        ),
        include_current_context=True,
    ) as ctx:
        res = invoke_and_assert(["config", "view", "--hide-sources"])

        # Collect just settings that are set
        expected = ctx.settings.model_dump(exclude_unset=True)

    lines = res.stdout.splitlines()
    assert "PREFECT_PROFILE='foo'" in lines

    assert len(expected) < len(_get_valid_setting_names(prefect.settings.Settings)), (
        "All settings were not expected; we should only have a subset."
    )


def test_view_json_output(monkeypatch):
    monkeypatch.setenv("PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT", "2.5")

    with prefect.context.use_profile(
        prefect.settings.Profile(
            name="foo",
            settings={
                PREFECT_SERVER_DATABASE_TIMEOUT: 2.0,
                PREFECT_API_KEY: "secret-api-key",
            },
        ),
        include_current_context=False,
    ):
        result = invoke_and_assert(
            ["config", "view", "--output", "json"],
            expected_code=0,
        )

    payload = json.loads(result.stdout)
    assert payload["profile"] == "foo"
    assert isinstance(payload["settings"], list)
    by_name = {setting["name"]: setting for setting in payload["settings"]}
    assert by_name["PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT"]["source"] == "env"
    assert by_name["PREFECT_SERVER_DATABASE_TIMEOUT"]["source"] == "profile"
    assert by_name["PREFECT_API_KEY"]["value"] == "********"


def test_view_json_output_short_flag(monkeypatch):
    monkeypatch.setenv("PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT", "2.5")

    result = invoke_and_assert(
        ["config", "view", "-o", "json"],
        expected_code=0,
    )

    payload = json.loads(result.stdout)
    assert isinstance(payload["settings"], list)
    assert any(
        setting["name"] == "PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT"
        for setting in payload["settings"]
    )


def test_view_json_output_hide_sources(monkeypatch):
    monkeypatch.setenv("PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT", "2.5")

    result = invoke_and_assert(
        ["config", "view", "--output", "json", "--hide-sources"],
        expected_code=0,
    )

    payload = json.loads(result.stdout)
    assert isinstance(payload["settings"], list)
    assert all("source" not in setting for setting in payload["settings"])


def test_view_invalid_output_format():
    invoke_and_assert(
        ["config", "view", "--output", "xml"],
        expected_code=1,
        expected_output="Only 'json' output format is supported.",
    )


@pytest.mark.skip("TODO")
def test_view_includes_unset_settings_with_show_defaults():
    expected_settings = prefect.settings.get_current_settings().model_dump()

    res = invoke_and_assert(["config", "view", "--show-defaults", "--hide-sources"])

    lines = res.stdout.splitlines()

    # Parse the output for settings displayed, skip the first PREFECT_PROFILE line
    printed_settings = {}
    for line in lines[1:]:
        setting, value = line.split("=", maxsplit=1)
        assert setting not in printed_settings, (
            f"Setting displayed multiple times: {setting}"
        )
        printed_settings[setting] = value

    assert printed_settings.keys() == _get_valid_setting_names(
        prefect.settings.Settings
    ), "All settings should be displayed"

    for key, value in printed_settings.items():
        if key in (
            "PREFECT_API_KEY",
            "REST OF SECRETS",
        ):  # TODO: clean this up
            continue
        assert value == (
            expected_value
            := f"'{expected_settings[prefect.settings.env_var_to_accessor(key)]}'"
        ), (
            f"Displayed setting does not match set value: {key} = {value} != {expected_value}"
        )


@pytest.mark.parametrize(
    "command",
    [
        ["config", "view"],  # --show-sources is default behavior
        ["config", "view", "--show-sources"],
        ["config", "view", "--show-defaults"],
    ],
    ids=["default", "show-sources", "show-defaults"],
)
def test_view_shows_setting_sources(monkeypatch, command):
    monkeypatch.setenv("PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT", "2.5")

    with prefect.context.use_profile(
        prefect.settings.Profile(
            name="foo",
            settings={
                PREFECT_SERVER_DATABASE_TIMEOUT: 2.0,
                PREFECT_LOGGING_TO_API_MAX_LOG_SIZE: 1000001,
            },
        )
    ):
        res = invoke_and_assert(command)

    lines = res.stdout.splitlines()

    # Get index of line that has current profile
    i = next(i for i, line in enumerate(lines) if "PREFECT_PROFILE" in line)
    assert lines[i] == "PREFECT_PROFILE='foo'"

    for line in lines[i + 1 :]:
        # Assert that each line ends with a source
        assert any(line.endswith(s) for s in [FROM_DEFAULT, FROM_PROFILE, FROM_ENV]), (
            f"Source missing from line: {line}"
        )

    # Assert that sources are correct
    assert f"PREFECT_SERVER_DATABASE_TIMEOUT='2.0' {FROM_PROFILE}" in lines
    assert f"PREFECT_LOGGING_TO_API_MAX_LOG_SIZE='1000001' {FROM_PROFILE}" in lines
    assert f"PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT='2.5' {FROM_ENV}" in lines

    if "--show-defaults" in command:
        # Check that defaults sources are correct by checking an unset setting
        assert (
            f"PREFECT_SERVER_SERVICES_SCHEDULER_LOOP_SECONDS='60.0' {FROM_DEFAULT}"
            in lines
        )


@pytest.mark.parametrize(
    "command",
    [
        ["config", "view", "--hide-sources"],
        ["config", "view", "--hide-sources", "--show-defaults"],
    ],
)
def test_view_with_hide_sources_excludes_sources(monkeypatch, command):
    monkeypatch.setenv("PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT", "2.5")

    with prefect.context.use_profile(
        prefect.settings.Profile(
            name="foo",
            settings={
                PREFECT_SERVER_DATABASE_TIMEOUT: 2.0,
                PREFECT_LOGGING_TO_API_MAX_LOG_SIZE: 1000001,
            },
        ),
    ):
        res = invoke_and_assert(command)

    lines = res.stdout.splitlines()

    for line in lines:
        # Assert that each line does not end with a source
        assert not any(
            line.endswith(s) for s in [FROM_DEFAULT, FROM_PROFILE, FROM_ENV]
        ), f"Source included in line: {line}"

    # Ensure that the settings that we know are set are still included
    assert "PREFECT_SERVER_DATABASE_TIMEOUT='2.0'" in lines
    assert "PREFECT_LOGGING_TO_API_MAX_LOG_SIZE='1000001'" in lines
    assert "PREFECT_SERVER_DATABASE_CONNECTION_TIMEOUT='2.5'" in lines

    if "--show-defaults" in command:
        # Check that defaults are included correctly by checking an unset setting
        assert "PREFECT_SERVER_SERVICES_SCHEDULER_LOOP_SECONDS='60.0'" in lines


@pytest.mark.parametrize(
    "command",
    [
        ["config", "view"],  # --hide-secrets is default behavior
        ["config", "view", "--hide-secrets"],
        ["config", "view", "--show-defaults"],
    ],
)
def test_view_obfuscates_secrets(monkeypatch, command):
    monkeypatch.setenv(
        "PREFECT_SERVER_DATABASE_CONNECTION_URL", "secret-connection-url"
    )

    with prefect.context.use_profile(
        prefect.settings.Profile(
            name="foo",
            settings={PREFECT_API_KEY: "secret-api-key"},
        ),
        include_current_context=False,
    ):
        res = invoke_and_assert(command)

    lines = res.stdout.splitlines()
    assert f"PREFECT_SERVER_DATABASE_CONNECTION_URL='********' {FROM_ENV}" in lines
    assert f"PREFECT_API_KEY='********' {FROM_PROFILE}" in lines

    if "--show-defaults" in command:
        assert f"PREFECT_SERVER_DATABASE_PASSWORD='********' {FROM_DEFAULT}" in lines

    assert "secret-" not in res.stdout


@pytest.mark.parametrize(
    "command",
    [
        ["config", "view", "--show-secrets"],
        ["config", "view", "--show-secrets", "--show-defaults"],
    ],
)
def test_view_shows_secrets(monkeypatch, command):
    monkeypatch.setenv(
        "PREFECT_SERVER_DATABASE_CONNECTION_URL", "secret-connection-url"
    )

    with prefect.context.use_profile(
        prefect.settings.Profile(
            name="foo",
            settings={PREFECT_API_KEY: "secret-api-key"},
        ),
        include_current_context=False,
    ):
        res = invoke_and_assert(command)

    lines = res.stdout.splitlines()

    assert (
        f"PREFECT_SERVER_DATABASE_CONNECTION_URL='secret-connection-url' {FROM_ENV}"
        in lines
    )
    assert f"PREFECT_API_KEY='secret-api-key' {FROM_PROFILE}" in lines

    if "--show-defaults" in command:
        assert f"PREFECT_SERVER_DATABASE_PASSWORD='None' {FROM_DEFAULT}" in lines


def test_view_with_env_file_fifo_does_not_hang(tmp_path):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/21319"""
    with tmpchdir(tmp_path):
        os.mkfifo(".env")
        res = invoke_and_assert(["config", "view"])

    assert FROM_DOT_ENV not in res.stdout


def test_view_with_env_file(tmp_path):
    with tmpchdir(tmp_path):
        with open(".env", "w") as f:
            f.write("PREFECT_CLIENT_RETRY_EXTRA_CODES=300\n")

        res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='300'" in res.stdout
        assert FROM_DOT_ENV in res.stdout


def test_view_with_env_file_and_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("PREFECT_CLIENT_RETRY_EXTRA_CODES", "400")

    with tmpchdir(tmp_path):
        with open(".env", "w") as f:
            f.write("PREFECT_CLIENT_RETRY_EXTRA_CODES=300\n")

        res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='400'" in res.stdout
        assert FROM_DOT_ENV not in res.stdout


def test_view_with_env_file_and_profile(tmp_path):
    with tmpchdir(tmp_path):
        with open(".env", "w") as f:
            f.write("PREFECT_CLIENT_RETRY_EXTRA_CODES=300\n")

        with prefect.context.use_profile(
            prefect.settings.Profile(
                name="foo",
                settings={PREFECT_CLIENT_RETRY_EXTRA_CODES: [400]},
            ),
            include_current_context=False,
        ):
            res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='300'" in res.stdout
        assert FROM_DOT_ENV in res.stdout


def test_view_with_prefect_toml_file(tmp_path):
    with tmpchdir(tmp_path):
        toml_data = {"client": {"retry_extra_codes": "300"}}
        with open("prefect.toml", "w") as f:
            toml.dump(toml_data, f)

        res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='300'" in res.stdout
        assert FROM_PREFECT_TOML in res.stdout


def test_view_with_prefect_toml_file_and_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("PREFECT_CLIENT_RETRY_EXTRA_CODES", "400")

    with tmpchdir(tmp_path):
        toml_data = {"client": {"retry_extra_codes": "300"}}
        with open("prefect.toml", "w") as f:
            toml.dump(toml_data, f)

        res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='400'" in res.stdout
        assert FROM_PREFECT_TOML not in res.stdout


def test_view_with_prefect_toml_file_and_profile(tmp_path):
    with tmpchdir(tmp_path):
        toml_data = {"client": {"retry_extra_codes": "300"}}
        with open("prefect.toml", "w") as f:
            toml.dump(toml_data, f)

        with prefect.context.use_profile(
            prefect.settings.Profile(
                name="foo",
                settings={PREFECT_CLIENT_RETRY_EXTRA_CODES: [400]},
            ),
            include_current_context=False,
        ):
            res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='300'" in res.stdout
        assert FROM_PREFECT_TOML in res.stdout


def test_view_with_pyproject_toml_file(tmp_path):
    with tmpchdir(tmp_path):
        toml_data = {"tool": {"prefect": {"client": {"retry_extra_codes": "300"}}}}
        with open("pyproject.toml", "w") as f:
            toml.dump(toml_data, f)

        res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='300'" in res.stdout
        assert FROM_PYPROJECT_TOML in res.stdout


def test_view_with_pyproject_toml_file_and_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("PREFECT_CLIENT_RETRY_EXTRA_CODES", "400")

    with tmpchdir(tmp_path):
        toml_data = {"tool": {"prefect": {"client": {"retry_extra_codes": "300"}}}}
        with open("pyproject.toml", "w") as f:
            toml.dump(toml_data, f)

        res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='400'" in res.stdout
        assert FROM_PYPROJECT_TOML not in res.stdout


def test_view_with_pyproject_toml_file_and_profile(tmp_path):
    with tmpchdir(tmp_path):
        toml_data = {"tool": {"prefect": {"client": {"retry_extra_codes": "300"}}}}
        with open("pyproject.toml", "w") as f:
            toml.dump(toml_data, f)

        with prefect.context.use_profile(
            prefect.settings.Profile(
                name="foo",
                settings={PREFECT_CLIENT_RETRY_EXTRA_CODES: [400]},
            ),
            include_current_context=False,
        ):
            res = invoke_and_assert(["config", "view"])

        assert "PREFECT_CLIENT_RETRY_EXTRA_CODES='300'" in res.stdout
        assert FROM_PYPROJECT_TOML in res.stdout


def test_view_prefers_canonical_env_var_over_alias(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setenv("PREFECT_SERVER_DATABASE_TIMEOUT", "99")
    monkeypatch.setenv("PREFECT_API_DATABASE_TIMEOUT", "42")

    with tmpchdir(tmp_path):
        with prefect.context.use_profile(
            prefect.settings.Profile(name="foo", settings={}),
            include_current_context=False,
        ):
            result = invoke_and_assert(["config", "view", "--output", "json"])

    payload = json.loads(result.stdout)
    by_name = {setting["name"]: setting for setting in payload["settings"]}
    assert by_name["PREFECT_SERVER_DATABASE_TIMEOUT"]["value"] == "99"
    assert by_name["PREFECT_SERVER_DATABASE_TIMEOUT"]["source"] == "env"
    assert "PREFECT_API_DATABASE_TIMEOUT" not in by_name


def test_view_prefers_canonical_dot_env_value_over_alias(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    for key in list(os.environ):
        if key.startswith("PREFECT_"):
            monkeypatch.delenv(key, raising=False)

    with tmpchdir(tmp_path):
        with open(".env", "w") as f:
            f.write("PREFECT_SERVER_DATABASE_TIMEOUT=99\n")
            f.write("PREFECT_API_DATABASE_TIMEOUT=42\n")

        with prefect.context.use_profile(
            prefect.settings.Profile(name="foo", settings={}),
            include_current_context=False,
        ):
            result = invoke_and_assert(["config", "view", "--output", "json"])

    payload = json.loads(result.stdout)
    by_name = {setting["name"]: setting for setting in payload["settings"]}
    assert by_name["PREFECT_SERVER_DATABASE_TIMEOUT"]["value"] == "99"
    assert by_name["PREFECT_SERVER_DATABASE_TIMEOUT"]["source"] == ".env file"
    assert "PREFECT_API_DATABASE_TIMEOUT" not in by_name


def test_view_uses_alias_from_dot_env_when_canonical_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    for key in list(os.environ):
        if key.startswith("PREFECT_"):
            monkeypatch.delenv(key, raising=False)

    with tmpchdir(tmp_path):
        with open(".env", "w") as f:
            f.write("PREFECT_API_DATABASE_TIMEOUT=42\n")

        with prefect.context.use_profile(
            prefect.settings.Profile(name="foo", settings={}),
            include_current_context=False,
        ):
            result = invoke_and_assert(["config", "view", "--output", "json"])

    payload = json.loads(result.stdout)
    by_name = {setting["name"]: setting for setting in payload["settings"]}
    assert by_name["PREFECT_SERVER_DATABASE_TIMEOUT"]["value"] == "42"
    assert by_name["PREFECT_SERVER_DATABASE_TIMEOUT"]["source"] == ".env file"


def test_invalid_prefect_toml(tmp_path):
    """Malformed prefect.toml produces a clean settings error, not a traceback."""
    (tmp_path / "prefect.toml").write_text("[client\n")
    result = subprocess.run(
        [sys.executable, "-m", "prefect", "config", "view"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "Failed to load Prefect settings from prefect.toml: invalid TOML" in output
    assert "Failed to initialize plugins" not in output
    assert "Traceback" not in output


def test_invalid_pyproject_toml(tmp_path):
    """Malformed pyproject.toml produces a clean settings error, not a traceback."""
    (tmp_path / "pyproject.toml").write_text("[tool.prefect\n")
    result = subprocess.run(
        [sys.executable, "-m", "prefect", "config", "view"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "Failed to load Prefect settings from pyproject.toml: invalid TOML" in output
    assert "Failed to initialize plugins" not in output
    assert "Traceback" not in output


def test_version_with_invalid_toml(tmp_path):
    """prefect --version still works even with malformed TOML in the CWD."""
    (tmp_path / "prefect.toml").write_text("[client\n")
    result = subprocess.run(
        [sys.executable, "-m", "prefect", "--version"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.strip()
    assert "Traceback" not in (result.stdout + result.stderr)
