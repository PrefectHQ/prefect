from __future__ import annotations

import re
from datetime import timedelta
from functools import partial
from typing import Annotated, Any, Dict, Optional, TypeVar, Union
from typing_extensions import Literal
import pydantic

from prefect._internal.schemas.serializers import from_json, to_json_bytes

from ._datetime import DateTime, Date, Interval, PositiveInterval
from .names import (
    Name,
    NameOrEmpty,
    NonEmptyishName,
    BANNED_CHARACTERS,
    WITHOUT_BANNED_CHARACTERS,
    MAX_VARIABLE_NAME_LENGTH,
    URILike,
    ValidAssetKey,
)
from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    TypeAdapter,
    WithJsonSchema,
)
from zoneinfo import available_timezones

T = TypeVar("T")

MAX_VARIABLE_VALUE_LENGTH = 5000

NonNegativeInteger = Annotated[int, Field(ge=0)]
PositiveInteger = Annotated[int, Field(gt=0)]
NonNegativeFloat = Annotated[float, Field(ge=0.0)]


def _validate_non_negative_timedelta(v: timedelta) -> timedelta:
    """Validate that a timedelta is non-negative."""
    if v.total_seconds() < 0:
        raise ValueError("schedule_after must be non-negative")
    return v


# Models serialize timedeltas as seconds via `ser_json_timedelta="float"`, but
# pydantic 2.14+ leaves the JSON Schema as `{"format": "duration"}`, so declare
# both accepted input representations explicitly. Serialization stays numeric.
# Some fields accept negative durations, so this schema has no lower bound.
# Pydantic leaves a timedelta field's `ge` out of the JSON Schema, so a field
# that rejects negative durations must publish `minimum` itself.
DurationOrSecondsTimeDelta = Annotated[
    timedelta,
    WithJsonSchema(
        {"anyOf": [{"type": "number"}, {"type": "string", "format": "duration"}]},
        mode="validation",
    ),
    WithJsonSchema({"type": "number"}, mode="serialization"),
]

# These `WithJsonSchema` annotations replace the ones on
# `DurationOrSecondsTimeDelta` and add the bound that the validator enforces.
NonNegativeTimeDelta = Annotated[
    DurationOrSecondsTimeDelta,
    AfterValidator(_validate_non_negative_timedelta),
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "number", "minimum": 0},
                {"type": "string", "format": "duration"},
            ]
        },
        mode="validation",
    ),
    WithJsonSchema({"type": "number", "minimum": 0}, mode="serialization"),
]


def _convert_seconds_to_timedelta(value: Any) -> Any:
    """
    Convert numeric values to timedelta for backward compatibility.

    Accepts:
    - int/float: interpreted as seconds
    - str that can be parsed as float: interpreted as seconds
    - timedelta: passed through unchanged
    - str in ISO 8601 duration or time format: handled by Pydantic
    """
    if isinstance(value, timedelta):
        return value

    if isinstance(value, (int, float)):
        return timedelta(seconds=value)

    if isinstance(value, str):
        # Try to parse as a numeric string first
        try:
            seconds = float(value)
            return timedelta(seconds=seconds)
        except ValueError:
            # Not a numeric string, let Pydantic handle it
            # (ISO 8601 duration format, time format, etc.)
            pass

    return value


SecondsTimeDelta = Annotated[timedelta, BeforeValidator(_convert_seconds_to_timedelta)]

# The pattern is an alternation of every zone name, so it must be anchored and
# each name escaped: unanchored, any string that merely contains a zone name
# passes ("UTCjunk"), and names such as "Etc/GMT+5" carry a regex quantifier, so
# "Etc/GMT5" would match the name for GMT+5.
TimeZone = Annotated[
    str,
    Field(
        pattern="^(?:{})$".format(
            "|".join(
                re.escape(z)
                for z in sorted(available_timezones())
                if "localtime" not in z
            )
        ),
        examples=["America/New_York"],
    ),
]


VariableValue = Union[
    StrictStr,
    StrictInt,
    StrictBool,
    StrictFloat,
    None,
    dict[str, Any],
    list[Any],
]


def check_variable_value(value: object) -> object:
    try:
        encoded = to_json_bytes(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Variable value must be serializable to JSON") from exc

    if value is not None and len(encoded) > MAX_VARIABLE_VALUE_LENGTH:
        raise ValueError(
            f"Variable value must be less than {MAX_VARIABLE_VALUE_LENGTH} characters"
        )
    return value


StrictVariableValue = Annotated[VariableValue, BeforeValidator(check_variable_value)]

LaxUrl = Annotated[str, BeforeValidator(lambda x: str(x).strip())]

StatusCode = Annotated[int, Field(ge=100, le=599)]


def cast_none_to_empty_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    return value


KeyValueLabels = Annotated[
    dict[str, Union[StrictBool, StrictInt, StrictFloat, str]],
    BeforeValidator(cast_none_to_empty_dict),
]


ListOfNonEmptyStrings = Annotated[
    list[str],
    BeforeValidator(lambda x: [str(s) for s in x if str(s).strip()]),
]


class SecretDict(pydantic.Secret[dict[str, Any]]):
    pass


def validate_set_T_from_delim_string(
    value: Union[str, T, set[T], None], type_: Any, delim: str | None = None
) -> set[T]:
    """
    "no-info" before validator useful in scooping env vars

    e.g. `PREFECT_CLIENT_RETRY_EXTRA_CODES=429,502,503` -> `{429, 502, 503}`
    e.g. `PREFECT_CLIENT_RETRY_EXTRA_CODES=429` -> `{429}`

    Empty items, e.g. from a trailing comma in `429,502,`, are ignored as long as at
    least one item is not empty. A value made only of separators, such as `,`, is
    validated as before, so e.g. `PREFECT_PLUGINS_ALLOW=,` still allows no plugin.
    """
    if not value:
        return set()

    T_adapter = TypeAdapter(type_)
    delim = delim or ","
    if isinstance(value, str):
        items = [s.strip() for s in value.split(delim)]
        if any(items):
            items = [s for s in items if s]
        return {T_adapter.validate_strings(s) for s in items}
    errors: list[pydantic.ValidationError] = []
    try:
        return {T_adapter.validate_python(value)}
    except pydantic.ValidationError as e:
        errors.append(e)
    try:
        return TypeAdapter(set[type_]).validate_python(value)
    except pydantic.ValidationError as e:
        errors.append(e)
    raise ValueError(f"Invalid set[{type_}]: {errors}")


ClientRetryExtraCodes = Annotated[
    Union[str, StatusCode, set[StatusCode], None],
    BeforeValidator(partial(validate_set_T_from_delim_string, type_=StatusCode)),
]


def parse_retry_delay_input(value: Any) -> Any:
    """
    Parses various inputs (string, int, float, list) into a format suitable
    for TaskRetryDelaySeconds (int, float, list[float], or None).
    Handles comma-separated strings for lists of delays.
    """
    if isinstance(value, str):
        stripped_value = value.strip()
        if not stripped_value:
            return None  # Treat empty or whitespace-only string as None

        delim = ","
        # Split and filter empty strings that result from multiple commas (e.g., "10,,20")
        parts = [s.strip() for s in stripped_value.split(delim) if s.strip()]

        if not parts:  # e.g., value was just "," or " , "
            return None

        def _parse_num_part(part_str: str) -> Union[float, int]:
            try:
                # Prefer float to align with list[float] in TaskRetryDelaySeconds
                return TypeAdapter(float).validate_strings(part_str)
            except pydantic.ValidationError:
                try:
                    return TypeAdapter(int).validate_strings(part_str)
                except pydantic.ValidationError as e_int:
                    raise ValueError(
                        f"Invalid number format '{part_str}' for retry delay."
                    ) from e_int

        if len(parts) == 1:
            return _parse_num_part(parts[0])
        else:
            return [_parse_num_part(p) for p in parts]

    # For non-string inputs (int, float, list, None, etc.), pass them through.
    # Pydantic will then validate them against Union[int, float, list[float], None].
    return value


TaskRetryDelaySeconds = Annotated[
    Union[str, int, float, list[float], None],
    BeforeValidator(parse_retry_delay_input),
]

LogLevel = Annotated[
    Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    BeforeValidator(lambda x: x.upper()),
]


def convert_none_to_empty_dict(v: Optional[KeyValueLabels]) -> KeyValueLabels:
    return v or {}


KeyValueLabelsField = Annotated[
    KeyValueLabels,
    Field(
        default_factory=dict,
        description="A dictionary of key-value labels. Values can be strings, numbers, or booleans.",
        examples=[{"key": "value1", "key2": 42}],
    ),
    BeforeValidator(convert_none_to_empty_dict),
]


def _deserialize_dict_if_string(value: Any) -> dict[str, str]:
    """
    Useful when a value is sometimes passed as a string or natively as a dict.

    Example, setting the custom headers via the CLI involves passing a string format of a dict:
    ```
    prefect settings set PREFECT_CLIENT_CUSTOM_HEADERS='{"X-Test-Header": "test-value", "Authorization": "Bearer token123"}'
    ```
    """
    if isinstance(value, str):
        return from_json(value)
    return value


# This is a Dict[str, str] and not a dict[str, str] because the latter causes errors with Pydantic
# 2.10.6 and Python < 3.11
JsonStringOrDict = Annotated[
    Dict[str, str],
    BeforeValidator(_deserialize_dict_if_string),
]


__all__ = [
    "BANNED_CHARACTERS",
    "WITHOUT_BANNED_CHARACTERS",
    "ClientRetryExtraCodes",
    "Date",
    "DateTime",
    "DurationOrSecondsTimeDelta",
    "JsonStringOrDict",
    "LogLevel",
    "KeyValueLabelsField",
    "MAX_VARIABLE_NAME_LENGTH",
    "MAX_VARIABLE_VALUE_LENGTH",
    "NonNegativeInteger",
    "PositiveInteger",
    "ListOfNonEmptyStrings",
    "NonNegativeFloat",
    "NonNegativeTimeDelta",
    "Name",
    "NameOrEmpty",
    "NonEmptyishName",
    "SecondsTimeDelta",
    "ValidAssetKey",
    "SecretDict",
    "StatusCode",
    "StrictVariableValue",
    "TaskRetryDelaySeconds",
    "URILike",
]
