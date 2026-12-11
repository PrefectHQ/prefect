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


def load_logging_config(path: Path) -> dict[str, Any]:
    """
    Loads logging configuration from a path allowing override from the environment
    """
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

    # Load overrides from the environment
    flat_config = dict_to_flatdict(config)

    for key_tup, val in flat_config.items():
        env_val = os.environ.get(
            # Generate a valid environment variable with nesting indicated with '_'
            to_envvar("PREFECT_LOGGING_" + "_".join(key_tup)).upper()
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


def _has_user_root_handlers() -> bool:
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        return False

    from prefect.logging.handlers import PrefectConsoleHandler

    return any(
        hasattr(handler, "formatter")
        and handler.formatter is not None
        and not isinstance(handler, PrefectConsoleHandler)
        and not handler.__class__.__name__.startswith("_")
        and handler.__class__.__name__ != "LogCaptureHandler"
        for handler in root_logger.handlers
    )


def _prepare_logging_config(
    path: Path, incremental: bool, preserve_root_logger: bool
) -> dict[str, Any]:
    config = load_logging_config(path)

    # Perform an incremental update if setup has already been run
    config.setdefault("incremental", incremental)

    if preserve_root_logger and not incremental:
        config.pop("root", None)

    return config


def setup_logging(incremental: bool | None = None) -> dict[str, Any]:
    """
    Sets up logging.

    Returns the config used.
    """
    global PROCESS_LOGGING_CONFIG

    # If the user has specified a logging path and it exists we will ignore the
    # default entirely rather than dealing with complex merging
    settings_path = PREFECT_LOGGING_SETTINGS_PATH.value()
    using_custom_config = (
        settings_path.exists()
        and settings_path.resolve() != DEFAULT_LOGGING_SETTINGS_PATH.resolve()
    )
    config_path = (
        settings_path if settings_path.exists() else DEFAULT_LOGGING_SETTINGS_PATH
    )

    incremental = (
        incremental if incremental is not None else bool(PROCESS_LOGGING_CONFIG)
    )

    # Capture root logger state and pre-existing logger filters before dictConfig
    # so handlers or filters partially installed by a failing custom config do not
    # leak into the fallback configuration
    preserve_root_logger = _has_user_root_handlers()
    saved_logger_filters: dict[str, list[Any]] = {}

    config = _prepare_logging_config(
        config_path,
        incremental=incremental,
        preserve_root_logger=preserve_root_logger,
    )

    if using_custom_config:
        custom_loggers = config.get("loggers")
        logger_names = (
            [name for name in custom_loggers if isinstance(name, str)]
            if isinstance(custom_loggers, dict)
            else []
        )
        if "root" in config:
            logger_names.append("")
        for name in logger_names:
            saved_logger_filters[name] = list(logging.getLogger(name).filters)

    try:
        logging.config.dictConfig(config)
    except (ValueError, TypeError, AttributeError, ImportError) as exc:
        if isinstance(exc, ValueError) and incremental:
            return setup_logging(incremental=False)
        elif using_custom_config:
            for name, filters in saved_logger_filters.items():
                logging.getLogger(name).filters[:] = filters
            cause_detail = f" ({exc.__cause__})" if exc.__cause__ else ""
            warnings.warn(
                f"Failed to configure logging from {settings_path}: {exc}{cause_detail}. "
                "Falling back to default Prefect logging configuration.",
                UserWarning,
                stacklevel=2,
            )
            config = _prepare_logging_config(
                DEFAULT_LOGGING_SETTINGS_PATH,
                incremental=False,
                preserve_root_logger=preserve_root_logger,
            )
            logging.config.dictConfig(config)
        else:
            raise

    # Copy configuration of the 'prefect.extra' logger to the extra loggers
    extra_config = logging.getLogger("prefect.extra")

    for logger_name in PREFECT_LOGGING_EXTRA_LOGGERS.value():
        logger = logging.getLogger(logger_name)
        if not config["incremental"]:
            for handler in extra_config.handlers:
                logger.addHandler(handler)

    PROCESS_LOGGING_CONFIG.update(config)

    return config
