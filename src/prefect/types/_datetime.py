from __future__ import annotations

import datetime
import sys
from contextlib import contextmanager
from functools import cache
from typing import Annotated, Any, Union, cast
from unittest import mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import humanize
from dateutil.parser import parse
from pydantic import AfterValidator, GetCoreSchemaHandler, WithJsonSchema
from pydantic_core import core_schema as _core_schema
from typing_extensions import TypeAlias

if sys.version_info >= (3, 13):
    import whenever as _whenever
    from whenever import ZonedDateTime as _ZDTProbe

    # True on whenever >= 0.10.0, which introduced ZonedDateTime(stdlib_dt),
    # start_of("day"), and to_stdlib(). False on 0.7.x–0.9.x.
    _WHENEVER_NEW_API: bool = hasattr(_ZDTProbe, "to_stdlib")
    del _ZDTProbe

    # SYSTEM_TZ replaces the system-timezone methods in whenever 0.11.
    _SYSTEM_TZ = getattr(_whenever, "SYSTEM_TZ", None)

    class _DateTime(datetime.datetime):
        """`datetime.datetime` with a Pydantic schema that coerces naive to UTC.

        On Python <= 3.12 the pendulum-backed `PydanticDateTime` enforces
        tz-awareness during validation. This class is the 3.13+ equivalent so
        any field typed as `DateTime` gets the same guarantee instead of
        deferring to ad-hoc per-field validators (see #21949). Coercion reuses
        the existing `create_datetime_instance` helper rather than open-coding
        the naive→UTC check.

        Runtime construction (`DateTime(2020, 1, 1)`) preserves the underlying
        `datetime.datetime` semantics — naive in, naive out. The coercion
        applies during Pydantic validation, which is where the silent
        server-side drop originated.
        """

        @classmethod
        def __get_pydantic_core_schema__(
            cls,
            source_type: Any,
            handler: GetCoreSchemaHandler,
        ) -> _core_schema.CoreSchema:
            return _core_schema.no_info_after_validator_function(
                create_datetime_instance,
                handler(datetime.datetime),
            )

    DateTime: TypeAlias = _DateTime
    Date: TypeAlias = datetime.date
    Duration: TypeAlias = datetime.timedelta
    if _WHENEVER_NEW_API:
        from whenever import ItemizedDelta

        Interval: TypeAlias = Union[datetime.timedelta, ItemizedDelta]
    else:
        from whenever import DateTimeDelta

        Interval: TypeAlias = Union[datetime.timedelta, DateTimeDelta]
else:
    _WHENEVER_NEW_API = False
    import pendulum
    import pendulum.tz

    # Retain existing import and pickle paths for the temporary implementation.
    from prefect.types._datetime_deprecations import (
        Date as Date,
    )
    from prefect.types._datetime_deprecations import (
        DateTime as DateTime,
    )
    from prefect.types._datetime_deprecations import (
        Duration as Duration,
    )
    from prefect.types._datetime_deprecations import (
        _datetime_instance,
        _wrap_pendulum_value,
    )
    from prefect.types._datetime_deprecations import (
        _deprecated_pendulum_members as _deprecated_pendulum_members,
    )
    from prefect.types._datetime_deprecations import (
        _deprecated_pendulum_method as _deprecated_pendulum_method,
    )
    from prefect.types._datetime_deprecations import _Interval as _Interval
    from prefect.types._datetime_deprecations import _Time as _Time
    from prefect.types._datetime_deprecations import (
        _warn_pendulum_member as _warn_pendulum_member,
    )

    Interval: TypeAlias = datetime.timedelta


def _pendulum_call(obj: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    """Invoke a Pendulum-only member without the deprecation warning.

    For internal Prefect use: bypasses the deprecation decorator
    so Prefect's own machinery can keep using Pendulum behavior
    silently. `obj` may be any Pendulum value.

    Prefect code must call Pendulum-only members through this helper on
    Python 3.11 and 3.12. The pytest config ignores these warnings, so
    direct calls are caught only by the guards in `tests/test_datetime.py`.
    """
    member = getattr(obj, name)
    original = getattr(member, "__prefect_task_source__", None)
    if original is not None and original is getattr(member, "__wrapped__", None):
        return original(member.__self__, *args, **kwargs)
    return member(*args, **kwargs)


def parse_datetime(dt: str) -> datetime.datetime:
    if sys.version_info >= (3, 13):
        parsed_dt = parse(dt)
        if parsed_dt.tzinfo is None:
            # Assume UTC if no timezone is provided
            return parsed_dt.replace(tzinfo=ZoneInfo("UTC"))
        else:
            return parsed_dt
    else:
        return cast(datetime.datetime, _wrap_pendulum_value(pendulum.parse(dt)))


@cache
def get_timezones() -> tuple[str, ...]:
    return tuple(available_timezones())


def create_datetime_instance(v: datetime.datetime) -> datetime.datetime:
    if sys.version_info >= (3, 13):
        if v.tzinfo is None:
            # Assume UTC if no timezone is provided
            return v.replace(tzinfo=ZoneInfo("UTC"))
        else:
            return v

    return _datetime_instance(v)


def from_timestamp(ts: float, tz: str | Any = "UTC") -> datetime.datetime:
    if sys.version_info >= (3, 13):
        if not isinstance(tz, str):
            # Handle pendulum edge case
            tz = tz.name
        return datetime.datetime.fromtimestamp(ts, ZoneInfo(tz))

    return _datetime_instance(pendulum.from_timestamp(ts, tz))


def human_friendly_diff(
    dt: datetime.datetime | None, other: datetime.datetime | None = None
) -> str:
    if dt is None:
        return ""

    def _normalize(ts: datetime.datetime) -> datetime.datetime:
        """Return *ts* with a valid ZoneInfo; fall back to UTC if needed."""
        if ts.tzinfo is None:
            local_tz = datetime.datetime.now().astimezone().tzinfo
            return _pendulum_call(ts, "replace", tzinfo=local_tz).astimezone(
                ZoneInfo("UTC")
            )

        if isinstance(ts.tzinfo, ZoneInfo):
            return ts  # already valid

        if tz_name := getattr(ts.tzinfo, "name", None):
            try:
                return _pendulum_call(ts, "replace", tzinfo=ZoneInfo(tz_name))
            except ZoneInfoNotFoundError:
                pass

        return ts.astimezone(ZoneInfo("UTC"))

    dt = _normalize(dt)

    if other is not None:
        other = _normalize(other)

    if sys.version_info >= (3, 13):
        # humanize expects ZoneInfo or None
        return humanize.naturaltime(dt, when=other)

    # Ensure consistency for pendulum path by using UTC
    pendulum_dt = _datetime_instance(dt.astimezone(ZoneInfo("UTC")))
    pendulum_other = (
        _datetime_instance(other.astimezone(ZoneInfo("UTC"))) if other else None
    )
    return _pendulum_call(pendulum_dt, "diff_for_humans", other=pendulum_other)


def _whenever_to_stdlib(obj: Any) -> datetime.datetime:
    """Convert a whenever datetime object to a stdlib datetime.

    Prefers `to_stdlib()` (newer whenever) and falls back to `py_datetime()`
    for older releases that don't yet expose `to_stdlib()`.
    """
    to_stdlib = getattr(obj, "to_stdlib", None)
    if callable(to_stdlib):
        return cast(datetime.datetime, to_stdlib())
    return cast(datetime.datetime, obj.py_datetime())


def _whenever_zdt_from_py(dt: datetime.datetime) -> Any:
    """Create a ZonedDateTime from a stdlib datetime.

    whenever >= 0.10.0 accepts a stdlib datetime directly in the constructor.
    Older versions require the `from_py_datetime()` classmethod.

    Server cron schedules call this on Python 3.11 and 3.12 as well, where
    `_WHENEVER_NEW_API` is never probed, so detect the API on the class.
    """
    from whenever import ZonedDateTime

    if hasattr(ZonedDateTime, "to_stdlib"):
        return ZonedDateTime(dt)  # type: ignore[arg-type]
    return ZonedDateTime.from_py_datetime(dt)


def _whenever_pdt_from_py(dt: datetime.datetime) -> Any:
    """Create a PlainDateTime from a naive stdlib datetime.

    whenever >= 0.10.0 accepts a stdlib datetime directly in the constructor.
    Older versions require the `from_py_datetime()` classmethod.
    """
    from whenever import PlainDateTime

    if _WHENEVER_NEW_API:
        return PlainDateTime(dt)  # type: ignore[arg-type]
    return PlainDateTime.from_py_datetime(dt)


def now(
    tz: str | Any = "UTC",
) -> datetime.datetime:
    if sys.version_info >= (3, 13):
        from whenever import ZonedDateTime

        if isinstance(getattr(tz, "name", None), str):
            tz = tz.name

        return _whenever_to_stdlib(ZonedDateTime.now(tz))
    else:
        return _datetime_instance(pendulum.now(tz))


def end_of_period(dt: datetime.datetime, period: str) -> datetime.datetime:
    """
    Returns the end of the specified unit of time.

    Args:
        dt: The datetime to get the end of.
        period: The period to get the end of.
                Valid values: 'second', 'minute', 'hour', 'day',
                'week'

    Returns:
        DateTime: A new DateTime representing the end of the specified unit.

    Raises:
        ValueError: If an invalid unit is specified.
    """
    if sys.version_info >= (3, 13):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))

        if not isinstance(dt.tzinfo, ZoneInfo):
            if period == "second":
                return dt.replace(microsecond=999999)
            elif period == "minute":
                return dt.replace(second=59, microsecond=999999)
            elif period == "hour":
                return dt.replace(minute=59, second=59, microsecond=999999)
            elif period == "day":
                return dt.replace(hour=23, minute=59, second=59, microsecond=999999)
            elif period == "week":
                days_till_end_of_week = 6 - dt.weekday()
                return (dt + datetime.timedelta(days=days_till_end_of_week)).replace(
                    hour=23,
                    minute=59,
                    second=59,
                    microsecond=999999,
                )
            else:
                raise ValueError(f"Invalid period: {period}")

        from whenever import Weekday

        zdt = _whenever_zdt_from_py(dt)
        if period == "second":
            zdt = zdt.replace(nanosecond=999999999)
        elif period == "minute":
            zdt = zdt.replace(second=59, nanosecond=999999999)
        elif period == "hour":
            zdt = zdt.replace(minute=59, second=59, nanosecond=999999999)
        elif period == "day":
            zdt = zdt.replace(hour=23, minute=59, second=59, nanosecond=999999999)
        elif period == "week":
            days_till_end_of_week: int = (
                Weekday.SUNDAY.value - zdt.date().day_of_week().value
            )
            if _WHENEVER_NEW_API:
                zdt = zdt.add(days=days_till_end_of_week)
            else:
                from whenever import days

                zdt = zdt + days(days_till_end_of_week)
            zdt = zdt.replace(
                hour=23,
                minute=59,
                second=59,
                nanosecond=999999999,
            )
        else:
            raise ValueError(f"Invalid period: {period}")

        return _whenever_to_stdlib(zdt)
    else:
        return _datetime_instance(
            _pendulum_call(_datetime_instance(dt), "end_of", period)
        )


def start_of_day(dt: datetime.datetime | DateTime) -> datetime.datetime:
    """
    Returns the start of the specified unit of time.

    Args:
        dt: The datetime to get the start of.

    Returns:
        datetime.datetime: A new datetime.datetime representing the start of the specified unit.

    Raises:
        ValueError: If an invalid unit is specified.
    """
    if sys.version_info >= (3, 13):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))

        if not isinstance(dt.tzinfo, ZoneInfo):
            return dt.replace(hour=0, minute=0, second=0, microsecond=0)

        zdt = _whenever_zdt_from_py(dt)
        zdt = (
            zdt.start_of("day")
            if callable(getattr(zdt, "start_of", None))
            else zdt.start_of_day()
        )

        return _whenever_to_stdlib(zdt)
    else:
        return _datetime_instance(
            _pendulum_call(_datetime_instance(dt), "start_of", "day")
        )


def earliest_possible_datetime() -> datetime.datetime:
    return datetime.datetime.min.replace(tzinfo=ZoneInfo("UTC"))


@contextmanager
def travel_to(dt: Any):
    if sys.version_info >= (3, 13):
        with mock.patch("prefect.types._datetime.now", return_value=dt):
            yield

    else:
        from pendulum import travel_to

        with travel_to(dt, freeze=True):
            yield


def in_local_tz(dt: datetime.datetime) -> datetime.datetime:
    if sys.version_info >= (3, 13):
        if dt.tzinfo is None:
            pdt = _whenever_pdt_from_py(dt)
            wdt = (
                pdt.assume_tz(_SYSTEM_TZ)
                if _SYSTEM_TZ is not None
                else pdt.assume_system_tz()
            )
        else:
            if not isinstance(dt.tzinfo, ZoneInfo):
                if key := getattr(dt.tzinfo, "key", None):
                    dt = dt.replace(tzinfo=ZoneInfo(key))
                else:
                    utc_dt = dt.astimezone(datetime.timezone.utc)
                    dt = utc_dt.replace(tzinfo=ZoneInfo("UTC"))

            zdt = _whenever_zdt_from_py(dt)
            wdt = (
                zdt.to_tz(_SYSTEM_TZ) if _SYSTEM_TZ is not None else zdt.to_system_tz()
            )

        return _whenever_to_stdlib(wdt)
    else:
        return _datetime_instance(
            _pendulum_call(
                _datetime_instance(dt), "in_tz", pendulum.tz.local_timezone()
            )
        )


def to_datetime_string(dt: datetime.datetime, include_tz: bool = True) -> str:
    if include_tz:
        return dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    else:
        return dt.strftime("%Y-%m-%d %H:%M:%S")


def _validate_positive_interval(v: Interval) -> Interval:
    if isinstance(v, datetime.timedelta):
        if v <= datetime.timedelta(0):
            raise ValueError("interval must be positive")
    elif sys.version_info >= (3, 13):
        if _WHENEVER_NEW_API:
            from whenever import ItemizedDelta

            if isinstance(v, ItemizedDelta) and v.sign() <= 0:
                raise ValueError("interval must be positive")
        elif isinstance(v, DateTimeDelta):
            _months, _days, _secs, _nanos = v.in_months_days_secs_nanos()
            if _months <= 0 and _days <= 0 and _secs <= 0 and _nanos <= 0:
                raise ValueError("interval must be positive")
    return v


PositiveInterval = Annotated[
    Interval,
    AfterValidator(_validate_positive_interval),
    # Pydantic's duration validation schema omits accepted numeric seconds.
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "number", "exclusiveMinimum": 0},
                {"type": "string"},
            ]
        },
        mode="validation",
    ),
]
