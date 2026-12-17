from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import NamedTuple
from uuid import UUID

import numpy as np
import pytest

from prefect._internal.schemas.serializers import from_json
from prefect.server.utilities.schemas.serializers import (
    orjson_dumps,
    orjson_dumps_extra_compatible,
)


@dataclass
class Reading:
    id: UUID
    timestamp: datetime
    _private: str


def test_schema_json_preserves_native_types_and_calls_fallback():
    reading = Reading(
        UUID(int=1),
        datetime(2026, 1, 2, tzinfo=timezone.utc),
        "hidden",
    )
    assert orjson_dumps([reading, Decimal("1.25"), float("nan")], default=str) == (
        '[{"id":"00000000-0000-0000-0000-000000000001",'
        '"timestamp":"2026-01-02T00:00:00+00:00"},"1.25",null]'
    )


def test_extra_compatible_schema_json_preserves_keys_arrays_and_float_precision():
    value = {
        1: np.array([3.14, 2.5], dtype=np.float32),
        None: np.array([1, 2], dtype=np.int64),
    }
    assert (
        orjson_dumps_extra_compatible(value, default=str)
        == '{"1":[3.14,2.5],"null":[1,2]}'
    )
    with pytest.raises(TypeError):
        orjson_dumps(value, default=str)


def test_schema_json_respects_fallback_for_tuple_and_datetime_subclasses():
    class Point(NamedTuple):
        x: int

    class Timestamp(datetime):
        pass

    values = [Point(4), Timestamp(2026, 1, 2)]
    assert orjson_dumps(values, default=str) == '["Point(x=4)","2026-01-02 00:00:00"]'

    def unsupported(value: object):
        raise RuntimeError("unsupported")

    with pytest.raises(TypeError) as error:
        orjson_dumps(values, default=unsupported)
    assert isinstance(error.value.__cause__, RuntimeError)


@pytest.mark.parametrize(
    "value",
    [
        b"NaN",
        b"1e999",
        b'"\xff"',
        rb'"\ud800"',
        rb'{"\ud800":1}',
        rb'{"name":"\ud800","name":"valid"}',
    ],
)
def test_invalid_json_is_rejected(value: bytes):
    with pytest.raises(ValueError):
        from_json(value)


def test_json_decoding_preserves_large_integers_and_unicode_pairs():
    assert from_json(rb'{"\ud83d\ude00":18446744073709551617}') == {
        "😀": 18446744073709551617
    }
