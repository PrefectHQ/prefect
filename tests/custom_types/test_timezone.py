import pytest
from pydantic import TypeAdapter, ValidationError

from prefect.types import TimeZone


def test_accepts_a_real_zone_name():
    assert TypeAdapter(TimeZone).validate_python("America/New_York") == "America/New_York"


@pytest.mark.parametrize(
    "value",
    [
        "UTCjunk",
        "junkUTC",
        "America/New_Yorkjunk",
        "Etc/GMT5",
        "Not/AZone",
        "utc",
    ],
)
def test_rejects_anything_that_is_not_exactly_a_zone_name(value):
    with pytest.raises(ValidationError):
        TypeAdapter(TimeZone).validate_python(value)
