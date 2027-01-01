from __future__ import annotations

import logging
import logging.config
import os
import re
import string
import warnings
from functools import partial
from pathlib import Path
from typing import Any, Callable

import yaml

from prefect.settings import (
    PREFECT_LOGGING_EXTRA_LOGGERS,
    PREFECT_LOGGING_SETTINGS_PATH,
    get_current_settings,
)
from prefect.utilities.collections import dict_to_flatdict, flatdict_to_dict

# This path will be used if `PREFECT_LOGGING_SETTINGS_PATH` is null
DEFAULT_LOGGING_SETTINGS_PATH = Path(__file__).parent / "logging.yml"

# Stores the configuration used to setup logging in this Python process
PROCESS_LOGGING_CONFIG: dict[str, Any] = {}

# Regex call to replace non-alphanumeric characters to '_' to create a valid env var
to_envvar: Callable[[str], str] = partial(re.sub, re.compile(r"[^0-9a-zA-Z]+"), "_")


def get_logging_config_env_vars(path: Path | None = None) -> set[str]:
    """Return valid `PREFECT_LOGGING_*` override names derived from the logging YAML."""
    if path is None:
        config_path = PREFECT_LOGGING_SETTINGS_PATH.value()
        if isinstance(config_path, Path) and config_path.exists():
            resolved_path = config_path
        else:
            resolved_path = DEFAULT_LOGGING_SETTINGS_PATH
    else:
        resolved_path = path

    config = yaml.safe_load(resolved_path.read_text())
    if not isinstance(config, dict):
        return set()

    return {
        to_envvar("PREFECT_LOGGING_" + "_".join(key_tup)).upper()
        for key_tup in dict_to_flatdict(config)
    }


def load_logging_config(path: Path) -> dict[str, Any]:
    """
    Loads logging configuration from a path allowing override from the environment
    """
    # Deferred to avoid circular imports with prefect.context
    from prefect.context import SettingsContext

    current_settings = get_current_settings()
    template = string.Template(path.read_text())

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=DeprecationWarning)
        config = yaml.safe_load(
            # Substitute settings into the template in format $SETTING / ${SETTING}
            template.substitute(
                current_settings.to_environment_variables(include_aliases=True)
            )
        )

    dotenv_path = Path(".env")
    if dotenv_path.is_file():
        import dotenv

        dotenv_vars = dotenv.dotenv_values(dotenv_path)
    else:
        dotenv_vars = {}
    settings_ctx = SettingsContext.get()
    profile_vars = (
        settings_ctx.profile.to_environment_variables()
        if settings_ctx is not None and settings_ctx.profile.settings
        else {}
    )

    # Load overrides from the environment, .env, and active profile
    flat_config = dict_to_flatdict(config)

    for key_tup, val in flat_config.items():
        env_var = to_envvar("PREFECT_LOGGING_" + "_".join(key_tup)).upper()
        env_val = (
            os.environ.get(env_var)
            or dotenv_vars.get(env_var)
            or profile_vars.get(env_var)
        )
        if env_val:
            if isinstance(val, list):
                val = env_val.split(",")
            else:
                val = env_val

        # reassign the updated value
        flat_config[key_tup] = val

    if path == DEFAULT_LOGGING_SETTINGS_PATH:
        console = ("handlers", "console")
        if flat_config[(*console, "class")] != config["handlers"]["console"]["class"]:
            flat_config.pop((*console, "rich_tracebacks"), None)

    return flatdict_to_dict(flat_config)


def ensure_logging_setup() -> None:
    """
    Ensure Prefect logging is configured in this process, calling
    `setup_logging` only if it has not already been called.

    Use this in remote execution environments (e.g. Dask/Ray workers) where
    the normal SDK entry point (`import prefect`) may not have triggered
    logging configuration.
    """
    if not PROCESS_LOGGING_CONFIG:
        setup_logging()


def setup_logging(incremental: bool | None = None) -> dict[str, Any]:
    """
    Sets up logging.

    Returns the config used.
    """
    global PROCESS_LOGGING_CONFIG

    # If the user has specified a logging path and it exists we will ignore the
    # default entirely rather than dealing with complex merging
    settings_path = PREFECT_LOGGING_SETTINGS_PATH.value()
    config_path = (
        settings_path if settings_path.exists() else DEFAULT_LOGGING_SETTINGS_PATH
    )
    config = load_logging_config(config_path)

    incremental = (
        incremental if incremental is not None else bool(PROCESS_LOGGING_CONFIG)
    )

    # Perform an incremental update if setup has already been run
    config.setdefault("incremental", incremental)

    root_logger = logging.getLogger()
    if root_logger.handlers and not incremental:
        from prefect.logging.handlers import PrefectConsoleHandler

        has_user_handlers = any(
            hasattr(handler, "formatter")
            and handler.formatter is not None
            and not isinstance(handler, PrefectConsoleHandler)
            and not handler.__class__.__name__.startswith("_")
            and not handler.__class__.__name__ == "LogCaptureHandler"
            for handler in root_logger.handlers
        )
        if has_user_handlers:
            config.pop("root", None)

    retry_non_incremental = False
    warning_message: str | None = None
    try:
        logging.config.dictConfig(config)
    except ValueError as exc:
        if incremental:
            retry_non_incremental = True
        else:
            warning_message = f"Failed to configure logging from {config_path}: {exc}."

    if retry_non_incremental:
        return setup_logging(incremental=False)

    if warning_message is not None:
        PROCESS_LOGGING_CONFIG.update(config)
        warnings.warn(
            warning_message,
            UserWarning,
            stacklevel=2,
        )
        return config

    # Copy configuration of the 'prefect.extra' logger to the extra loggers
    extra_config = logging.getLogger("prefect.extra")

    for logger_name in PREFECT_LOGGING_EXTRA_LOGGERS.value():
        logger = logging.getLogger(logger_name)
        if not config["incremental"]:
            for handler in extra_config.handlers:
                logger.addHandler(handler)

    PROCESS_LOGGING_CONFIG.update(config)

    return config
