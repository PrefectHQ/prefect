"""
Config command — native cyclopts implementation.

Manages Prefect settings and profiles.
"""

import os
from pathlib import Path
from typing import Annotated, Any, Literal, Union, cast

import cyclopts
import orjson
from dotenv import dotenv_values
from rich.markup import escape

import prefect.cli._app as _cli
import prefect.context
import prefect.settings
from prefect._internal.compatibility.backports import tomllib
from prefect.cli._utilities import exit_with_error, exit_with_success, print_verbatim
from prefect.exceptions import ProfileSettingsValidationError
from prefect.settings import Settings, get_current_settings
from prefect.settings.legacy import (
    Setting,
    _get_logging_override_setting,
    _get_settings_fields,
    _get_valid_setting_names,
    _is_logging_override_setting,
)
from prefect.utilities.annotations import NotSet
from prefect.utilities.collections import listrepr

config_app: cyclopts.App = cyclopts.App(
    name="config", help="View and set Prefect settings."
)


@config_app.command(name="set")
def set_(
    settings: Annotated[
        list[str], cyclopts.Parameter(help="Settings in VAR=VAL format")
    ],
) -> None:
    """
    Change the value for a setting by setting the value in the current profile.
    """
    valid_setting_names = _get_valid_setting_names(Settings)
    parsed_settings: dict[Union[str, Setting], Any] = {}

    for item in settings:
        try:
            setting, value = item.split("=", maxsplit=1)
        except ValueError:
            exit_with_error(
                f"Failed to parse argument {item!r}. Use the format 'VAR=VAL'."
            )

        if setting not in valid_setting_names and not _is_logging_override_setting(
            setting
        ):
            exit_with_error(f"Unknown setting name {setting!r}.")

        if setting in {"PREFECT_HOME", "PREFECT_PROFILES_PATH"}:
            exit_with_error(
                f"Setting {setting!r} cannot be changed with this command. "
                "Use an environment variable instead."
            )

        parsed_settings[setting] = value

    try:
        new_profile = prefect.settings.update_current_profile(parsed_settings)
    except ProfileSettingsValidationError as exc:
        help_message = ""
        for setting, problem in exc.errors:
            for error in problem.errors():
                help_message += (
                    f"[bold red]Validation error(s) for setting[/bold red] "
                    f"[blue]{escape(setting.name)}[/blue]\n\n - {escape(error['msg'])}\n\n"
                )
        exit_with_error(help_message, markup=True)

    for setting, value in parsed_settings.items():
        _cli.console.print(f"Set {setting!r} to {value!r}.")
        if setting in os.environ:
            _cli.console.print(
                f"[yellow]{setting} is also set by an environment variable which will "
                f"override your config value. Run `unset {setting}` to clear it."
            )

    exit_with_success(f"Updated profile {new_profile.name!r}.")


@config_app.command()
def validate() -> None:
    """
    Read and validate the current profile.

    Deprecated settings will be automatically converted to new names.
    """
    profiles = prefect.settings.load_profiles()
    profile = profiles[prefect.context.get_settings_context().profile.name]

    profile.validate_settings()

    prefect.settings.save_profiles(profiles)
    exit_with_success("Configuration valid!")


@config_app.command()
def unset(
    setting_names: Annotated[
        list[str], cyclopts.Parameter(help="Setting names to unset")
    ],
    *,
    yes: Annotated[
        bool, cyclopts.Parameter("--yes", alias="-y", help="Skip confirmation")
    ] = False,
) -> None:
    """
    Restore the default value for a setting.

    Removes the setting from the current profile.
    """
    valid_setting_names = _get_valid_setting_names(Settings)
    settings_context = prefect.context.get_settings_context()
    profiles = prefect.settings.load_profiles()
    profile = profiles[settings_context.profile.name]
    parsed: dict[str, Setting] = {}

    for setting_name in dict.fromkeys(setting_names):
        if setting_name in valid_setting_names:
            parsed[setting_name] = _get_settings_fields(Settings)[setting_name]
        elif _is_logging_override_setting(setting_name):
            parsed[setting_name] = _get_logging_override_setting(setting_name)
        else:
            exit_with_error(f"Unknown setting name {setting_name!r}.")

    for setting_name, setting in parsed.items():
        if setting not in profile.settings:
            exit_with_error(f"{setting_name!r} is not set in profile {profile.name!r}.")

    if not yes and _cli.is_interactive():
        from rich.prompt import Confirm

        if not Confirm.ask(
            f"Are you sure you want to unset the following setting(s): "
            f"{listrepr(parsed.keys())}?",
            console=_cli.console,
        ):
            exit_with_error("Unset aborted.")

    profiles.update_profile(
        name=profile.name, settings={setting_name: None for setting_name in parsed}
    )

    for setting_name in parsed:
        _cli.console.print(f"Unset {setting_name!r}.")
        if setting_name in os.environ:
            _cli.console.print(
                f"[yellow]{setting_name!r} is also set by an environment variable. "
                f"Use `unset {setting_name}` to clear it."
            )

    prefect.settings.save_profiles(profiles)
    exit_with_success(f"Updated profile {profile.name!r}.")


@config_app.command()
def view(
    *,
    show_defaults: Annotated[
        bool,
        cyclopts.Parameter(
            "--show-defaults",
            negative="--hide-defaults",
            help="Show default values",
        ),
    ] = False,
    show_sources: Annotated[
        bool,
        cyclopts.Parameter(
            "--show-sources",
            negative="--hide-sources",
            help="Show value sources",
        ),
    ] = True,
    show_secrets: Annotated[
        bool,
        cyclopts.Parameter(
            "--show-secrets",
            negative="--hide-secrets",
            help="Show secret values",
        ),
    ] = False,
    output: Annotated[
        str | None,
        cyclopts.Parameter(
            "--output",
            alias="-o",
            help="Specify an output format. Currently supports: json",
        ),
    ] = None,
) -> None:
    """
    Display the current settings.
    """
    if output and output.lower() != "json":
        exit_with_error("Only 'json' output format is supported.")

    valid_setting_names = _get_valid_setting_names(Settings)
    settings_fields = _get_settings_fields(Settings)

    # Group valid names by their canonical Setting, with the canonical name first.
    setting_names_by_setting: dict[Setting, list[str]] = {}
    for name in sorted(valid_setting_names):
        setting = settings_fields[name]
        setting_names_by_setting.setdefault(setting, []).append(name)
    for setting, names in setting_names_by_setting.items():
        names.sort(key=lambda n: (n != setting.name, n))
    settings_order = sorted(setting_names_by_setting, key=lambda setting: setting.name)

    if show_secrets:
        dump_context = dict(include_secrets=True)
    else:
        dump_context = {}

    context = prefect.context.get_settings_context()
    current_profile_settings = context.profile.settings

    ui_url = get_current_settings().ui_url

    if ui_url and not (output and output.lower() == "json"):
        _cli.console.print(
            f"\N{ROCKET} you are connected to:\n[green]{ui_url}[/green]",
            soft_wrap=True,
        )

    if not (output and output.lower() == "json"):
        _cli.console.print(
            f"[bold blue]PREFECT_PROFILE={context.profile.name!r}[/bold blue]"
        )

    settings_output: list[dict[str, Any]] = []
    processed_settings: set[str] = set()

    def _process_setting(
        setting: Setting,
        value: Any,
        source: Literal[
            "env",
            "profile",
            "defaults",
            ".env file",
            "prefect.toml",
            "pyproject.toml",
        ],
    ):
        display_value = "********" if setting.is_secret and not show_secrets else value
        settings_output.append(
            {
                "name": setting.name,
                "value": display_value,
                "source": source,
            }
        )
        processed_settings.add(setting.name)

    def _collect_defaults(default_values: dict[str, Any], current_path: list[str]):
        for key, value in default_values.items():
            if isinstance(value, dict):
                _collect_defaults(cast(dict[str, Any], value), current_path + [key])
            else:
                setting = _get_settings_fields(Settings).get(
                    ".".join(current_path + [key])
                )
                if setting is None or setting.name in processed_settings:
                    continue
                _process_setting(setting, value, "defaults")

    def _process_toml_settings(
        settings: dict[str, Any],
        base_path: list[str],
        source: Literal["prefect.toml", "pyproject.toml"],
    ):
        for key, value in settings.items():
            if isinstance(value, dict):
                _process_toml_settings(
                    cast(dict[str, Any], value), base_path + [key], source
                )
            else:
                setting = _get_settings_fields(Settings).get(
                    ".".join(base_path + [key]), NotSet
                )
                if setting is NotSet:
                    continue
                elif (
                    isinstance(setting, Setting) and setting.name in processed_settings
                ):
                    continue
                elif isinstance(setting, Setting):
                    _process_setting(setting, value, source)

    # Environment variables
    for setting in settings_order:
        if setting.name in processed_settings:
            continue
        for setting_name in setting_names_by_setting[setting]:
            if (env_value := os.getenv(setting_name)) is not None:
                _process_setting(setting, env_value, "env")
                break

    # .env file
    dotenv = dotenv_values(".env") if Path(".env").is_file() else {}
    for setting in settings_order:
        if setting.name in processed_settings:
            continue
        for setting_name in setting_names_by_setting[setting]:
            value = dotenv.get(setting_name)
            if value is not None:
                _process_setting(setting, value, ".env file")
                break

    # prefect.toml
    if Path("prefect.toml").exists():
        toml_settings = tomllib.loads(Path("prefect.toml").read_text(encoding="utf-8"))
        _process_toml_settings(toml_settings, base_path=[], source="prefect.toml")

    # pyproject.toml
    if Path("pyproject.toml").exists():
        pyproject_settings = tomllib.loads(
            Path("pyproject.toml").read_text(encoding="utf-8")
        )
        pyproject_settings = pyproject_settings.get("tool", {}).get("prefect", {})
        _process_toml_settings(
            pyproject_settings, base_path=[], source="pyproject.toml"
        )

    # Profile settings
    for setting, value in current_profile_settings.items():
        if setting.name not in processed_settings:
            if (env_value := os.getenv(setting.name)) is not None:
                _process_setting(setting, env_value, "env")
            elif (dotenv_value := dotenv.get(setting.name)) is not None:
                _process_setting(setting, dotenv_value, ".env file")
            else:
                _process_setting(setting, value, "profile")

    if show_defaults:
        _collect_defaults(
            Settings().model_dump(context=dump_context),
            current_path=[],
        )

    sorted_settings = sorted(settings_output, key=lambda setting: setting["name"])

    if output and output.lower() == "json":
        json_settings = [
            (
                {
                    "name": setting["name"],
                    "value": str(setting["value"]),
                    "source": setting["source"],
                }
                if show_sources
                else {"name": setting["name"], "value": str(setting["value"])}
            )
            for setting in sorted_settings
        ]
        config_data: dict[str, Any] = {
            "profile": context.profile.name,
            "settings": json_settings,
        }
        if ui_url:
            config_data["ui_url"] = ui_url
        json_output = orjson.dumps(config_data, option=orjson.OPT_INDENT_2).decode()
        print_verbatim(json_output)
        return

    formatted_settings = [
        (
            f"{setting['name']}='{setting['value']}' (from {setting['source']})"
            if show_sources
            else f"{setting['name']}='{setting['value']}'"
        )
        for setting in sorted_settings
    ]
    _cli.console.print("\n".join(formatted_settings), soft_wrap=True)
