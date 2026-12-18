import inspect
import io
import os
import stat
import sys
import threading
import warnings
from pathlib import Path, PureWindowsPath
from typing import (
    Annotated,
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Type,
    get_origin,
)

import dotenv
from cachetools import TTLCache
from pydantic import AliasChoices, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
)
from pydantic_settings.exceptions import SettingsError
from pydantic_settings.sources import (
    ENV_FILE_SENTINEL,
    ConfigFileSourceMixin,
    DotenvType,
)
from pydantic_settings.sources.utils import parse_env_vars

from prefect._internal.compatibility.backports import tomllib
from prefect.settings.constants import DEFAULT_PREFECT_HOME, DEFAULT_PROFILES_PATH
from prefect.utilities.collections import get_from_dict

_file_cache: TTLCache[str, Any] = TTLCache(maxsize=100, ttl=60)
_file_cache_lock = threading.Lock()
_dotenv_file_lock = threading.Lock()


def _read_toml_file(path: Path) -> dict[str, Any]:
    """use ttl cache to cache toml files

    `TTLCache` is not thread-safe, so all access is guarded by a lock to avoid
    corrupting its internal state under concurrent settings loads.
    """
    modified_time = path.stat().st_mtime
    cache_key = f"toml_file:{path}:{modified_time}"
    with _file_cache_lock:
        if value := _file_cache.get(cache_key):
            return value
    data = tomllib.loads(path.read_text(encoding="utf-8"))  # type: ignore
    with _file_cache_lock:
        _file_cache[cache_key] = data
    return data


def _read_dotenv_file(path: Path, encoding: str | None = None) -> dict[str, str | None]:
    """Read a dotenv file, sharing its contents across all settings sources.

    Each settings class builds its own dotenv source, so without a cache `.env`
    is opened once per settings class every time settings are loaded. Regular
    files are re-read when they change. FIFOs (e.g. 1Password Environments
    mounts) are slow to open and their `stat` may not reflect content
    changes, so they are re-read once the cache TTL expires.

    Only the file contents are cached. Values are parsed on each call, so
    `${VAR}` interpolation uses the current environment. Loads are serialized
    so that concurrent cache misses open the file only once.
    """
    path_stat = path.stat()
    if stat.S_ISFIFO(path_stat.st_mode):
        version = "fifo"
    else:
        version = f"{path_stat.st_ino}:{path_stat.st_size}:{path_stat.st_mtime_ns}"
    cache_key = f"dotenv_file:{path.absolute()}:{encoding}:{version}"
    with _dotenv_file_lock:
        with _file_cache_lock:
            content: str | None = _file_cache.get(cache_key)
        if content is None:
            with open(path, encoding=encoding or "utf8") as f:
                content = f.read()
            with _file_cache_lock:
                _file_cache[cache_key] = content
    return dotenv.dotenv_values(stream=io.StringIO(content))


class EnvFilterSettingsSource(EnvSettingsSource):
    """
    Custom pydantic settings source to filter out specific environment variables.

    All validation aliases are loaded from environment variables by default. We use
    `AliasPath` to maintain the ability set fields via model initialization, but those
    shouldn't be loaded from environment variables. This loader allows use to say which
    environment variables should be ignored.
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        case_sensitive: Optional[bool] = None,
        env_prefix: Optional[str] = None,
        env_nested_delimiter: Optional[str] = None,
        env_ignore_empty: Optional[bool] = None,
        env_parse_none_str: Optional[str] = None,
        env_parse_enums: Optional[bool] = None,
        env_filter: Optional[List[str]] = None,
    ) -> None:
        super().__init__(
            settings_cls=settings_cls,
            case_sensitive=case_sensitive,
            env_prefix=env_prefix,
            env_nested_delimiter=env_nested_delimiter,
            env_ignore_empty=env_ignore_empty,
            env_parse_none_str=env_parse_none_str,
            env_parse_enums=env_parse_enums,
        )
        self.env_vars: Mapping[str, str | None]
        if env_filter:
            if isinstance(self.env_vars, dict):
                for key in env_filter:
                    self.env_vars.pop(key, None)
            else:
                self.env_vars = {
                    key: value
                    for key, value in self.env_vars.items()  # type: ignore
                    if key.lower() not in env_filter
                }


class FilteredDotEnvSettingsSource(DotEnvSettingsSource):
    def __init__(
        self,
        settings_cls: type[BaseSettings],
        env_file: Optional[DotenvType] = ENV_FILE_SENTINEL,
        env_file_encoding: Optional[str] = None,
        case_sensitive: Optional[bool] = None,
        env_prefix: Optional[str] = None,
        env_nested_delimiter: Optional[str] = None,
        env_ignore_empty: Optional[bool] = None,
        env_parse_none_str: Optional[str] = None,
        env_parse_enums: Optional[bool] = None,
        env_blacklist: Optional[List[str]] = None,
    ) -> None:
        super().__init__(
            settings_cls=settings_cls,
            env_file=env_file,
            env_file_encoding=env_file_encoding,
            case_sensitive=case_sensitive,
            env_prefix=env_prefix,
            env_nested_delimiter=env_nested_delimiter,
            env_ignore_empty=env_ignore_empty,
            env_parse_none_str=env_parse_none_str,
            env_parse_enums=env_parse_enums,
        )
        self.env_blacklist = env_blacklist
        if self.env_blacklist:
            if isinstance(self.env_vars, dict):
                for key in self.env_blacklist:
                    self.env_vars.pop(key, None)
            else:
                self.env_vars: dict[str, str | None] = {
                    key: value
                    for key, value in self.env_vars.items()  # type: ignore
                    if key.lower() not in env_blacklist
                }

    def _read_env_file(self, file_path: Path) -> Mapping[str, str | None]:
        return parse_env_vars(
            _read_dotenv_file(file_path, self.env_file_encoding),
            self.case_sensitive,
            self.env_ignore_empty,
            self.env_parse_none_str,
        )


class ProfileSettingsTomlLoader(PydanticBaseSettingsSource):
    """
    Custom pydantic settings source to load profile settings from a toml file.

    See https://docs.pydantic.dev/latest/concepts/pydantic_settings/#customise-settings-sources
    """

    def __init__(self, settings_cls: Type[BaseSettings]):
        super().__init__(settings_cls)
        self.settings_cls = settings_cls
        self.profiles_path: Path = _get_profiles_path()
        self._profile_name: str | None = None
        self.profile_settings: dict[str, Any] = self._load_profile_settings()

    def _load_profile_settings(self) -> Dict[str, Any]:
        """Helper method to load the profile settings from the profiles.toml file"""
        if not self.profiles_path.exists():
            return self._get_default_profile()

        try:
            all_profile_data = _read_toml_file(self.profiles_path)
        except tomllib.TOMLDecodeError:
            warnings.warn(
                f"Failed to load profiles from {self.profiles_path}. Please ensure the file is valid TOML."
            )
            return {}

        if (
            sys.argv[0].endswith("/prefect")
            and len(sys.argv) >= 3
            and sys.argv[1] == "--profile"
        ):
            active_profile = sys.argv[2]

        else:
            active_profile = os.environ.get("PREFECT_PROFILE") or all_profile_data.get(
                "active"
            )

        profiles_data = all_profile_data.get("profiles", {})

        if not active_profile or active_profile not in profiles_data:
            return self._get_default_profile()
        self._profile_name = active_profile
        return profiles_data[active_profile]

    def _get_default_profile(self) -> Dict[str, Any]:
        """Helper method to get the default profile"""
        default_profile_data = _read_toml_file(DEFAULT_PROFILES_PATH)
        default_profile = default_profile_data.get("active", "ephemeral")
        assert isinstance(default_profile, str)
        return default_profile_data.get("profiles", {}).get(default_profile, {})

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> Tuple[Any, str, bool]:
        """Concrete implementation to get the field value from the profile settings"""
        if field.validation_alias:
            # Use validation alias as the key to ensure profile value does not
            # higher priority sources. Lower priority sources that use the
            # field name can override higher priority sources that use the
            # validation alias as seen in https://github.com/PrefectHQ/prefect/issues/15981
            if isinstance(field.validation_alias, str):
                value = self.profile_settings.get(field.validation_alias.upper())
                if value is not None:
                    return value, field.validation_alias, self.field_is_complex(field)
            elif isinstance(field.validation_alias, AliasChoices):
                value = None
                lowest_priority_alias = next(
                    choice
                    for choice in reversed(field.validation_alias.choices)
                    if isinstance(choice, str)
                )
                for alias in field.validation_alias.choices:
                    if not isinstance(alias, str):
                        continue
                    value = self.profile_settings.get(alias.upper())
                    if value is not None:
                        return (
                            value,
                            lowest_priority_alias,
                            self.field_is_complex(field),
                        )

        name = f"{self.config.get('env_prefix', '')}{field_name.upper()}"
        value = self.profile_settings.get(name)
        return value, field_name, self.field_is_complex(field)

    def __call__(self) -> Dict[str, Any]:
        """Called by pydantic to get the settings from our custom source"""
        if _is_test_mode():
            return {}
        recovery = _is_profile_recovery_command()
        profile_settings: Dict[str, Any] = {}
        for field_name, field in self.settings_cls.model_fields.items():
            value, key, is_complex = self.get_field_value(field, field_name)
            if value is not None:
                try:
                    prepared_value = self.prepare_field_value(
                        field_name, field, value, is_complex
                    )
                except (ValueError, TypeError):
                    if not recovery:
                        raise
                    self._warn_invalid_value(
                        field, field_name, "not a valid JSON string"
                    )
                    continue
                if recovery and not self._is_valid_value(
                    field, field_name, prepared_value
                ):
                    continue
                profile_settings[key] = prepared_value
        return profile_settings

    def _is_valid_value(self, field: FieldInfo, field_name: str, value: Any) -> bool:
        """
        Check a single profile value against its field, in isolation.

        Used only by the commands that repair profiles (see
        `_is_profile_recovery_command`): an invalid value is reported as a
        warning and skipped, so the setting falls back to lower priority
        sources or its default and the command can still fix the profile.

        Nested settings models are left alone; their own fields are checked by
        the loader of the nested model.
        """
        annotation = field.annotation
        if inspect.isclass(annotation) and issubclass(annotation, BaseSettings):
            return True

        try:
            adapter = TypeAdapter(
                Annotated[(annotation, *field.metadata)]
                if field.metadata
                else annotation
            )
        except Exception:
            # Leave anything we cannot describe on our own to the model's
            # validation, which raises as before.
            return True

        try:
            adapter.validate_python(value)
        except ValidationError as exc:
            problems = "; ".join(error["msg"] for error in exc.errors())
            self._warn_invalid_value(field, field_name, problems)
            return False
        except Exception:
            # Some validators need the model's other values (for example
            # `profiles_path` reads `home`), which a check in isolation does
            # not have. Leave those to the model's validation.
            return True
        return True

    def _warn_invalid_value(
        self, field: FieldInfo, field_name: str, problems: str
    ) -> None:
        name = self._profile_key(field, field_name)
        if self._profile_name:
            where = f"profile {self._profile_name!r}"
            command = f"prefect --profile {self._profile_name} config"
        else:
            where = "the active profile"
            command = "prefect config"
        # The value itself is left out of the message, since it may be a
        # secret such as an API key.
        warnings.warn(
            f"Ignoring invalid value for setting {name} in {where}: "
            f"{problems}. Fix it with `{command} set {name}=<value>` or "
            f"remove it with `{command} unset {name}`.",
            stacklevel=3,
        )

    def _profile_key(self, field: FieldInfo, field_name: str) -> str:
        """
        The key the profile uses for this field, which may be a legacy alias,
        looked up in the same order as `get_field_value`.
        """
        alias = field.validation_alias
        if isinstance(alias, str):
            choices: list[Any] = [alias]
        elif isinstance(alias, AliasChoices):
            choices = list(alias.choices)
        else:
            choices = []
        for choice in choices:
            if (
                isinstance(choice, str)
                and self.profile_settings.get(choice.upper()) is not None
            ):
                return choice.upper()
        return f"{self.config.get('env_prefix', '')}{field_name.upper()}"


DEFAULT_PREFECT_TOML_PATH = Path("prefect.toml")


class TomlConfigSettingsSourceBase(PydanticBaseSettingsSource, ConfigFileSourceMixin):
    def __init__(self, settings_cls: Type[BaseSettings]):
        super().__init__(settings_cls)
        self.settings_cls = settings_cls
        self.toml_data: dict[str, Any] = {}

    def _read_file(self, path: Path) -> dict[str, Any]:
        try:
            return _read_toml_file(path)
        except tomllib.TOMLDecodeError as e:
            raise SettingsError(
                f"Failed to load Prefect settings from {path}: invalid TOML ({e})"
            ) from e

    @staticmethod
    def _field_is_dict_type(field: FieldInfo) -> bool:
        """Return True if the field's annotation is a dict type."""
        annotation = field.annotation
        if annotation is None:
            return False
        return get_origin(annotation) is dict or annotation is dict

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> tuple[Any, str, bool]:
        """Concrete implementation to get the field value from toml data"""
        value = self.toml_data.get(field_name)
        if isinstance(value, dict) and not self._field_is_dict_type(field):
            # Dict values from TOML are likely nested settings objects and a
            # nested source will handle them — but not if the field itself
            # is typed as a dict (e.g. dict[str, ...]).
            value = None
        name = field_name
        # Use validation alias as the key to ensure profile value does not
        # higher priority sources. Lower priority sources that use the
        # field name can override higher priority sources that use the
        # validation alias as seen in https://github.com/PrefectHQ/prefect/issues/15981
        if value is not None:
            if field.validation_alias and isinstance(field.validation_alias, str):
                name = field.validation_alias
            elif field.validation_alias and isinstance(
                field.validation_alias, AliasChoices
            ):
                for alias in reversed(field.validation_alias.choices):
                    if isinstance(alias, str):
                        name = alias
                        break
        return value, name, self.field_is_complex(field)

    def prepare_field_value(
        self,
        field_name: str,
        field: FieldInfo,
        value: Any,
        value_is_complex: bool,
    ) -> Any:
        """Override to skip JSON decoding for dict values already parsed from TOML."""
        if isinstance(value, dict) and self._field_is_dict_type(field):
            return value
        return super().prepare_field_value(field_name, field, value, value_is_complex)

    def __call__(self) -> dict[str, Any]:
        """Called by pydantic to get the settings from our custom source"""
        toml_setings: dict[str, Any] = {}
        for field_name, field in self.settings_cls.model_fields.items():
            value, key, is_complex = self.get_field_value(field, field_name)
            if value is not None:
                prepared_value = self.prepare_field_value(
                    field_name, field, value, is_complex
                )
                toml_setings[key] = prepared_value
        return toml_setings


class PrefectTomlConfigSettingsSource(TomlConfigSettingsSourceBase):
    """Custom pydantic settings source to load settings from a prefect.toml file"""

    def __init__(
        self,
        settings_cls: Type[BaseSettings],
    ):
        super().__init__(settings_cls)
        self.toml_file_path: Path | str | Sequence[Path | str] | None = (
            settings_cls.model_config.get("toml_file", DEFAULT_PREFECT_TOML_PATH)
        )
        self.toml_data: dict[str, Any] = self._read_files(self.toml_file_path)
        self.toml_table_header: tuple[str, ...] = settings_cls.model_config.get(
            "prefect_toml_table_header", tuple()
        )
        for key in self.toml_table_header:
            self.toml_data: dict[str, Any] = self.toml_data.get(key, {})


class PyprojectTomlConfigSettingsSource(TomlConfigSettingsSourceBase):
    """Custom pydantic settings source to load settings from a pyproject.toml file"""

    def __init__(
        self,
        settings_cls: Type[BaseSettings],
    ):
        super().__init__(settings_cls)
        self.toml_file_path: Path = Path("pyproject.toml")
        self.toml_data: dict[str, Any] = self._read_files(self.toml_file_path)
        self.toml_table_header: tuple[str, ...] = settings_cls.model_config.get(
            "pyproject_toml_table_header", ("tool", "prefect")
        )
        for key in self.toml_table_header:
            self.toml_data: dict[str, Any] = self.toml_data.get(key, {})


def _is_test_mode() -> bool:
    """Check if the current process is in test mode."""
    return bool(
        os.getenv("PREFECT_TEST_MODE")
        or os.getenv("PREFECT_UNIT_TEST_MODE")
        or os.getenv("PREFECT_TESTING_UNIT_TEST_MODE")
        or os.getenv("PREFECT_TESTING_TEST_MODE")
    )


# `profiles` is the alias of `profile` in the CLI.
_PROFILE_RECOVERY_COMMANDS = frozenset({"config", "profile", "profiles"})


def _is_profile_recovery_command(argv: Sequence[str] | None = None) -> bool:
    """
    Whether this process runs a `prefect config` or `prefect profile` command.

    These commands repair profiles, so they skip an invalid profile value with
    a warning instead of failing. Everywhere else profiles are validated
    strictly. Settings are loaded when `prefect` is imported, before the CLI
    parses its arguments, so this reads `sys.argv`.
    """
    if argv is None:
        argv = sys.argv
        if argv[:1] == ["-m"]:
            # `python -m prefect` imports `prefect` while it looks for
            # `prefect.__main__`, before `sys.argv` holds the arguments.
            original = sys.orig_argv
            start = original.index("-m") + 1 if "-m" in original else len(original)
            if original[start : start + 1] != ["prefect"]:
                return False
            argv = ["prefect", *original[start + 1 :]]
    if not argv:
        return False
    # Splits on both separators, so a Windows path is read on any platform.
    program = PureWindowsPath(argv[0])
    if program.name.lower() not in ("prefect", "prefect.exe") and not (
        program.name == "__main__.py" and program.parent.name == "prefect"
    ):
        return False
    args = iter(argv[1:])
    for arg in args:
        if arg in ("--profile", "-p"):
            next(args, None)
        elif not arg.startswith("-"):
            return arg.lower() in _PROFILE_RECOVERY_COMMANDS
    return False


def _get_profiles_path() -> Path:
    """Helper to get the profiles path"""

    if _is_test_mode():
        return DEFAULT_PROFILES_PATH
    if env_path := os.getenv("PREFECT_PROFILES_PATH"):
        return Path(env_path)
    if Path(".env").is_file() and (
        dotenv_path := _read_dotenv_file(Path(".env")).get("PREFECT_PROFILES_PATH")
    ):
        return Path(dotenv_path)
    if toml_path := _get_profiles_path_from_toml("prefect.toml", ["profiles_path"]):
        return Path(toml_path)
    if pyproject_path := _get_profiles_path_from_toml(
        "pyproject.toml", ["tool", "prefect", "profiles_path"]
    ):
        return Path(pyproject_path)

    if os.environ.get("PREFECT_HOME"):
        return Path(os.environ["PREFECT_HOME"]) / "profiles.toml"

    if not (DEFAULT_PREFECT_HOME / "profiles.toml").exists():
        return DEFAULT_PROFILES_PATH
    return DEFAULT_PREFECT_HOME / "profiles.toml"


def _get_profiles_path_from_toml(path: str, keys: List[str]) -> Optional[str]:
    """Helper to get the profiles path from a toml file."""

    try:
        toml_data = _read_toml_file(Path(path))
    except FileNotFoundError:
        return None

    return get_from_dict(toml_data, keys)
