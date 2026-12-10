import json
import math
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from enum import Enum
from typing import Any
from uuid import UUID

import pydantic_core


def _finite_float(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("JSON number must be finite")
    return number


def from_json(data: str | bytes | bytearray) -> Any:
    """Decode UTF-8 JSON, rejecting non-finite numbers and unpaired surrogates."""
    if isinstance(data, str):
        if not data.isascii():
            data.encode("utf-8")
    else:
        data = data.decode("utf-8")
    try:
        # The stdlib accepts unpaired surrogate escapes, including in duplicate
        # fields it later discards. Check the original text when one is possible.
        if "\\ud" in data or "\\uD" in data:
            pydantic_core.from_json(data, allow_inf_nan=False)
        value = json.loads(
            data, parse_float=_finite_float, parse_constant=_finite_float
        )
    except RecursionError as exc:
        raise ValueError("JSON exceeds the nesting limit") from exc
    return value


def _numpy_value(value: Any) -> Any:
    """Convert supported NumPy values without making NumPy a dependency."""
    import numpy as np

    if not isinstance(value, (np.ndarray, np.generic)):
        return NotImplemented
    if isinstance(value, np.ndarray):
        if not value.flags.c_contiguous or not value.ndim:
            return NotImplemented
        if not value.dtype.isnative:
            raise TypeError("NumPy array must use native byte order")
    if value.dtype.kind == "M":
        # Match datetime's ISO representation, including microsecond precision.
        return value.astype("datetime64[us]").tolist()
    if value.dtype.kind == "f" and value.dtype.itemsize in (2, 4):
        # tolist() alone widens float32 before formatting, adding spurious digits.
        return value.astype("float32").astype(str).astype("float64").tolist()
    if value.dtype.kind in "biu" or value.dtype == np.float64:
        return value.tolist()
    return NotImplemented


def _json_key(key: Any) -> str:
    if isinstance(key, Enum):
        key = key.value
    if isinstance(key, str):
        return key
    if type(key) in (datetime, date, time):
        return _isoformat(key)
    if type(key) is UUID:
        return str(key)
    if isinstance(key, (int, float)) or key is None:
        return pydantic_core.to_json(
            _json_value(key, None, False), inf_nan_mode="null"
        ).decode()
    raise TypeError(f"Unsupported JSON key: {type(key).__name__}")


def _isoformat(value: date | time) -> str:
    if isinstance(value, time) and value.tzinfo is not None:
        raise TypeError("Time with tzinfo is not supported")
    return value.isoformat()


def _json_value(
    value: Any, default: Callable[[Any], Any] | None, extra_compatible: bool
) -> Any:
    """Keep native types and the caller's fallback distinct for schema and log data."""
    if value is None or isinstance(value, str) or type(value) is float:
        return value
    if isinstance(value, int):
        if not -(2**63) <= value < 2**64:
            raise TypeError("Integer exceeds 64-bit range")
        return value
    if isinstance(value, dict):
        if extra_compatible:
            return {
                _json_key(k): _json_value(v, default, extra_compatible)
                for k, v in value.items()
            }
        if any(type(k) is not str for k in value):
            raise TypeError("Dict key must be str")
        return {k: _json_value(v, default, extra_compatible) for k, v in value.items()}
    if isinstance(value, list) or type(value) is tuple:
        return [_json_value(v, default, extra_compatible) for v in value]
    if type(value) in (date, datetime, time):
        return _isoformat(value)
    if type(value) is UUID:
        return str(value)
    if isinstance(value, Enum):
        return _json_value(value.value, default, extra_compatible)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _json_value(
                getattr(value, field.name), default, extra_compatible
            )
            for field in fields(value)
            if not field.name.startswith("_")
        }
    if extra_compatible and type(value).__module__ == "numpy":
        native = _numpy_value(value)
        if native is not NotImplemented:
            return _json_value(native, default, extra_compatible)
    if default is None:
        raise TypeError(f"Type is not JSON serializable: {type(value).__name__}")
    try:
        converted = default(value)
    except Exception as exc:
        raise TypeError(
            f"Type is not JSON serializable: {type(value).__name__}"
        ) from exc
    return _json_value(converted, default, extra_compatible)


def to_json_bytes(
    value: Any,
    *,
    default: Callable[[Any], Any] | None = None,
    indent: int | None = None,
    extra_compatible: bool = False,
) -> bytes:
    """Encode application values as UTF-8 JSON with the existing schema conventions."""
    try:
        return pydantic_core.to_json(
            _json_value(value, default, extra_compatible),
            indent=indent,
            inf_nan_mode="null",
        )
    except (ValueError, RecursionError) as exc:
        raise TypeError("Value cannot be serialized to JSON") from exc


# The JSONSerializer backend protocol uses the standard library's method names.
dumps = to_json_bytes
loads = from_json


def orjson_dumps(v: Any, *, default: Any) -> str:
    """Serialize a value to compact JSON using the supplied fallback."""
    return to_json_bytes(v, default=default).decode()


def orjson_dumps_extra_compatible(v: Any, *, default: Any) -> str:
    """Serialize a value to compact JSON with support for non-string keys and NumPy."""
    return to_json_bytes(v, default=default, extra_compatible=True).decode()
