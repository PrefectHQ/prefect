"""
Schedule schemas
"""

from __future__ import annotations

import calendar
import datetime
import sys
from collections.abc import Callable, Iterator
from heapq import heappop, heappush, merge
from itertools import islice, takewhile
from math import gcd
from typing import (
    Annotated,
    Any,
    ClassVar,
    Generator,
    List,
    Optional,
    Tuple,
    TypeVar,
    Union,
)
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import dateutil
import dateutil.rrule
import dateutil.tz
import whenever
from pydantic import ConfigDict, Field, field_validator, model_validator
from typing_extensions import TypeAlias
from whenever import Instant, ZonedDateTime

from prefect._internal.schemas.validators import (
    default_timezone,
    validate_cron_string,
    validate_rrule_string,
)
from prefect._vendor.croniter import croniter
from prefect.server.utilities.schemas.bases import PrefectBaseModel
from prefect.types import DateTime, TimeZone
from prefect.types._datetime import (
    PositiveInterval,
    _pendulum_call,
    _whenever_to_stdlib,
    _whenever_zdt_from_py,
    create_datetime_instance,
    now,
)

MAX_ITERATIONS = 1000

# Whenever 0.11 renamed this keyword. Keep the existing gap/fold policy explicit
# on both supported versions, without suppressing disambiguation warnings.
_CALENDAR_DISAMBIGUATION: dict[str, Any] = {
    "disambiguation" if hasattr(whenever, "SYSTEM_TZ") else "disambiguate": "compatible"
}

if sys.version_info >= (3, 13):
    try:
        from whenever import ItemizedDelta as _ItemizedDelta

        _WHENEVER_DELTA_TYPES: tuple[type, ...] = (_ItemizedDelta,)
    except ImportError:
        from whenever import DateTimeDelta

        _ItemizedDelta = None  # type: ignore[assignment]
        _WHENEVER_DELTA_TYPES = (DateTimeDelta,)

    AnchorDate: TypeAlias = datetime.datetime
else:
    from pydantic import AfterValidator

    from prefect._internal.schemas.validators import default_anchor_date

    AnchorDate: TypeAlias = Annotated[DateTime, AfterValidator(default_anchor_date)]


def _prepare_scheduling_start_and_end(
    start: Any, end: Any, timezone: str
) -> Tuple[DateTime, Optional[DateTime]]:
    """Uniformly prepares the start and end dates for any Schedule's get_dates call,
    coercing the arguments into timezone-aware datetimes."""
    timezone = timezone or "UTC"

    if start is not None:
        if sys.version_info >= (3, 13):
            start = create_datetime_instance(start).astimezone(ZoneInfo(timezone))
        else:
            start = _pendulum_call(create_datetime_instance(start), "in_tz", timezone)

    if end is not None:
        if sys.version_info >= (3, 13):
            end = create_datetime_instance(end).astimezone(ZoneInfo(timezone))
        else:
            end = _pendulum_call(create_datetime_instance(end), "in_tz", timezone)

    return start, end


def _make_start_aware(
    start: datetime.datetime, schedule: SCHEDULE_TYPES
) -> datetime.datetime:
    """Convert a naive `start` to UTC, interpreting it in the same timezone as the
    schedule's `_get_dates_generator`."""
    if start.tzinfo is not None:
        return start
    if isinstance(schedule, IntervalSchedule) and sys.version_info >= (3, 13):
        start = start.replace(tzinfo=ZoneInfo(schedule.timezone or "UTC"))
    return _prepare_scheduling_start_and_end(start, None, "UTC")[0]


_SeekDateTime = TypeVar("_SeekDateTime", datetime.datetime, ZonedDateTime)


def _seek_calendar_interval(
    anchor: _SeekDateTime,
    start: _SeekDateTime,
    timezone: str,
    *,
    days: int = 0,
    months: int = 0,
    seconds: float = 0,
    advance: Callable[[_SeekDateTime, int, int | None], _SeekDateTime],
) -> _SeekDateTime:
    """Seek calendar intervals without replaying their historical occurrences.

    A calendar addition can permanently normalize the series at a timezone gap,
    and the exact `seconds` of a mixed day-and-time interval shift its local
    time at every transition it crosses. Jump only within transition-free
    segments, and let the caller's datetime library advance across each
    boundary to preserve its gap/fold policy.
    Month-end clamping is cumulative and repeats within 400 Gregorian years.
    Work depends on timezone transitions, not the number of elapsed days.
    `ZonedDateTime` values are advanced as-is, so the seek keeps their
    nanosecond precision; stdlib views are only used to plan each jump.
    """

    def as_stdlib(dt: _SeekDateTime) -> datetime.datetime:
        return dt if isinstance(dt, datetime.datetime) else _whenever_to_stdlib(dt)

    def is_before(a: _SeekDateTime, b: _SeekDateTime) -> bool:
        # Same-zone stdlib comparisons ignore `fold`, so compare instants.
        if isinstance(a, datetime.datetime):
            return a.timestamp() < b.timestamp()
        return a < b

    start_dt = as_stdlib(start)
    current = anchor
    while is_before(current, start):
        current_dt = as_stdlib(current)
        transition = (
            Instant.from_timestamp(current_dt.timestamp())
            .to_tz(timezone)
            .next_transition()
        )
        boundary = start_dt
        if transition is not None:
            transition_dt = _whenever_to_stdlib(transition)
            if transition_dt.timestamp() < start_dt.timestamp():
                boundary = transition_dt

        # Leave at least one occurrence before the boundary. Stepping across it
        # normally also handles intervals that skip over several transitions.
        if seconds:
            elapsed = boundary.timestamp() - current_dt.timestamp()
            count = max(1, int(elapsed // (days * 86400 + seconds)) - 1)
        elif months:
            distance = (
                (boundary.year - current_dt.year) * 12
                + boundary.month
                - current_dt.month
            )
            count = max(1, distance // months - 1)
        else:
            count = max(1, (boundary.date() - current_dt.date()).days // days - 1)

        clamped_day = None
        if months and count > 1 and current_dt.day > 28:
            clamped_day = current_dt.day
            month_index = current_dt.year * 12 + current_dt.month - 1
            # Stop at 28: no later month can shorten the day further. For steps
            # that never visit February, inspect at most one Gregorian cycle.
            for step in range(1, min(count, 4800 // gcd(months, 4800)) + 1):
                year, month = divmod(month_index + step * months, 12)
                clamped_day = min(clamped_day, calendar.monthrange(year, month + 1)[1])
                if clamped_day == 28:
                    break
        current = advance(current, count, clamped_day)
    return current


class IntervalSchedule(PrefectBaseModel):
    """
    A schedule formed by adding `interval` increments to an `anchor_date`. If no
    `anchor_date` is supplied, the current UTC time is used.  If a
    timezone-naive datetime is provided for `anchor_date`, it is assumed to be
    in the schedule's timezone (or UTC). Even if supplied with an IANA timezone,
    anchor dates are always stored as UTC offsets, so a `timezone` can be
    provided to determine localization behaviors like DST boundary handling. If
    none is provided it will be inferred from the anchor date.

    NOTE: If the `IntervalSchedule` `anchor_date` or `timezone` is provided in a
    DST-observing timezone, then the schedule will adjust itself appropriately.
    Intervals greater than 24 hours will follow DST conventions, while intervals
    of less than 24 hours will follow UTC intervals. For example, an hourly
    schedule will fire every UTC hour, even across DST boundaries. When clocks
    are set back, this will result in two runs that *appear* to both be
    scheduled for 1am local time, even though they are an hour apart in UTC
    time. For longer intervals, like a daily schedule, the interval schedule
    will adjust for DST boundaries so that the clock-hour remains constant. This
    means that a daily schedule that always fires at 9am will observe DST and
    continue to fire at 9am in the local time zone.

    Args:
        interval (datetime.timedelta): an interval to schedule on.
        anchor_date (DateTime, optional): an anchor date to schedule increments against;
            if not provided, the current timestamp will be used.
        timezone (str, optional): a valid timezone string.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    interval: PositiveInterval = Field()
    anchor_date: AnchorDate = Field(
        default_factory=lambda: now("UTC"),
        examples=["2020-01-01T00:00:00Z"],
    )
    timezone: str | None = Field(default=None, examples=["America/New_York"])

    @model_validator(mode="after")
    def validate_timezone(self):
        self.timezone = default_timezone(self.timezone, self.model_dump())
        return self

    async def get_dates(
        self,
        n: Optional[int] = None,
        start: Optional[datetime.datetime] = None,
        end: Optional[datetime.datetime] = None,
    ) -> List[DateTime]:
        """Retrieves dates from the schedule. Up to 1,000 candidate dates are checked
        following the start date.

        Args:
            n (int): The number of dates to generate
            start (datetime.datetime, optional): The first returned date will be on or
                after this date. Defaults to None.  If a timezone-naive datetime is
                provided, it is assumed to be in the schedule's timezone.
            end (datetime.datetime, optional): The maximum scheduled date to return. If
                a timezone-naive datetime is provided, it is assumed to be in the
                schedule's timezone.

        Returns:
            List[DateTime]: A list of dates
        """
        return sorted(self._get_dates_generator(n=n, start=start, end=end))

    def _get_dates_generator(
        self,
        n: Optional[int] = None,
        start: Optional[datetime.datetime] = None,
        end: Optional[datetime.datetime] = None,
    ) -> Generator[DateTime, None, None]:
        """Retrieves dates from the schedule. Up to 1,000 candidate dates are checked
        following the start date.

        Args:
            n (Optional[int]): The number of dates to generate
            start (Optional[datetime.datetime]): The first returned date will be on or
                after this date. Defaults to None.  If a timezone-naive datetime is
                provided, it is assumed to be in the schedule's timezone.
            end (Optional[datetime.datetime]): The maximum scheduled date to return. If
                a timezone-naive datetime is provided, it is assumed to be in the
                schedule's timezone.

        Returns:
            List[DateTime]: a list of dates
        """
        if n is None:
            # if an end was supplied, we do our best to supply all matching dates (up to
            # MAX_ITERATIONS)
            if end is not None:
                n = MAX_ITERATIONS
            else:
                n = 1

        if sys.version_info >= (3, 13):
            # `pendulum` is not supported in Python 3.13, so we use `whenever` instead
            from whenever import PlainDateTime

            if start is None:
                _zdt = ZonedDateTime.now("UTC")
                start = (
                    _zdt.to_stdlib()
                    if hasattr(_zdt, "to_stdlib")
                    else _zdt.py_datetime()
                )

            target_timezone = self.timezone or "UTC"
            _zdt_from_dt = (
                ZonedDateTime
                if hasattr(ZonedDateTime, "to_stdlib")
                else ZonedDateTime.from_py_datetime
            )
            _pdt_from_dt = (
                PlainDateTime
                if hasattr(PlainDateTime, "to_stdlib")
                else PlainDateTime.from_py_datetime
            )

            def to_local_zdt(dt: datetime.datetime | None) -> ZonedDateTime | None:
                if dt is None:
                    return None
                if dt.tzinfo is None:
                    return _pdt_from_dt(dt).assume_tz(target_timezone)
                if isinstance(dt.tzinfo, ZoneInfo):
                    return _zdt_from_dt(dt).to_tz(target_timezone)
                # For offset-based tzinfo instances (e.g. datetime.timezone(+09:00)),
                # use astimezone to preserve the instant, then convert to ZonedDateTime.
                return _zdt_from_dt(dt.astimezone(ZoneInfo(target_timezone)))

            anchor_zdt = to_local_zdt(self.anchor_date)
            assert anchor_zdt is not None

            local_start = to_local_zdt(start)
            assert local_start is not None

            local_end = to_local_zdt(end)

            interval = self.interval
            if isinstance(interval, _WHENEVER_DELTA_TYPES):
                # whenever delta types distinguish calendar days from exact hours,
                # so we can use them directly. We still need the components for
                # the initial offset jump.
                if _ItemizedDelta is None:
                    _months, _days, _secs, _nanos = interval.in_months_days_secs_nanos()
                    _interval_nanos = _secs * 1_000_000_000 + _nanos
                else:  # ItemizedDelta (whenever >= 0.10.0)
                    _date, _time = interval.date_and_time_parts()
                    _months = (
                        (_date.get("years") or 0) * 12 + (_date.get("months") or 0)
                        if _date
                        else 0
                    )
                    _days = (
                        (_date.get("weeks") or 0) * 7 + (_date.get("days") or 0)
                        if _date
                        else 0
                    )
                    _interval_nanos = int(_time.total("nanoseconds")) if _time else 0

                def _advance(zdt: ZonedDateTime) -> ZonedDateTime:
                    return zdt.add(interval, **_CALENDAR_DISAMBIGUATION)

            else:
                # break the interval into `days` and `seconds` because
                # ZonedDateTime.add will handle DST boundaries properly if
                # days are provided, but not if we add `total seconds`.
                _months = 0
                _days = interval.days
                _interval_nanos = (
                    interval.seconds * 1_000_000 + interval.microseconds
                ) * 1000

                def _advance(zdt: ZonedDateTime) -> ZonedDateTime:
                    return zdt.add(
                        days=_days,
                        nanoseconds=_interval_nanos,
                        **_CALENDAR_DISAMBIGUATION,
                    )

            # Steps add exact nanoseconds, so n steps equal one n-fold addition.
            _interval_seconds = _interval_nanos / 1e9

            approx_total_seconds = (
                _months * 30 * 86400 + _days * 86400 + _interval_seconds
            )

            # A direct jump is exact for pure seconds and UTC calendar days.
            # Other intervals seek from the anchor below; the elapsed-time
            # estimate is only used for mixed intervals before the anchor.
            if _months == 0 and (_days == 0 or _interval_seconds == 0):

                def _jump(intervals: int) -> ZonedDateTime:
                    return anchor_zdt.add(
                        days=_days * intervals,
                        nanoseconds=_interval_nanos * intervals,
                        **_CALENDAR_DISAMBIGUATION,
                    )

            else:

                def _jump(intervals: int) -> ZonedDateTime:
                    return anchor_zdt.add(
                        seconds=approx_total_seconds * intervals,
                        **_CALENDAR_DISAMBIGUATION,
                    )

            _diff = local_start - anchor_zdt
            _diff_secs = (
                _diff.total("seconds")
                if hasattr(_diff, "total")
                else _diff.in_seconds()
            )
            before_anchor_days = (
                local_start < anchor_zdt
                and _months == 0
                and _days != 0
                and _interval_seconds == 0
            )
            offset = 0

            def _next_date(zdt: ZonedDateTime) -> ZonedDateTime:
                nonlocal offset
                if before_anchor_days and offset < 0:
                    # Forward addition from a normalized gap cannot recover
                    # the future anchor, so keep earlier dates relative to it.
                    offset += 1
                    return _jump(offset)
                return _advance(zdt)

            if local_start >= anchor_zdt and (
                _months != 0
                or (_days != 0 and (_interval_seconds != 0 or target_timezone != "UTC"))
            ):
                # Repeated calendar additions may clamp a month-end date or
                # normalize a nonexistent local time, and the exact time of a
                # mixed interval shifts its local time at each DST change. A
                # direct jump loses that change for all subsequent dates.
                if not _months or not (_days or _interval_seconds):

                    def advance_calendar(
                        zdt: ZonedDateTime, count: int, clamped_day: int | None
                    ) -> ZonedDateTime:
                        result = zdt.add(
                            months=_months * count,
                            days=_days * count,
                            nanoseconds=_interval_nanos * count,
                            **_CALENDAR_DISAMBIGUATION,
                        )
                        if clamped_day is not None:
                            result = result.replace(
                                day=clamped_day, **_CALENDAR_DISAMBIGUATION
                            )
                        return result

                    next_date = _seek_calendar_interval(
                        anchor_zdt,
                        local_start,
                        target_timezone,
                        days=_days,
                        months=_months,
                        seconds=_interval_seconds,
                        advance=advance_calendar,
                    )
                else:
                    # Mixed month and day/time intervals retain sequential semantics.
                    next_date = anchor_zdt
            else:
                offset = int(_diff_secs / approx_total_seconds)
                next_date = _jump(offset)

                # the exact-seconds estimate may overshoot the start date when a DST
                # change lies between the anchor and the start, so step back if needed
                while next_date > local_start:
                    offset -= 1
                    next_date = _jump(offset)

            # daylight saving time boundaries can create a situation where the next
            # date is before the start date, so we advance it if necessary
            while next_date < local_start:
                next_date = _next_date(next_date)

            counter = 0
            dates: set[ZonedDateTime] = set()

            while True:
                # if the end date was exceeded, exit
                if local_end and next_date > local_end:
                    break

                # ensure no duplicates; weird things can happen with DST
                if next_date not in dates:
                    dates.add(next_date)
                    yield (
                        next_date.to_stdlib()
                        if hasattr(next_date, "to_stdlib")
                        else next_date.py_datetime()
                    )

                # if enough dates have been collected or enough attempts were made, exit
                if len(dates) >= n or counter > MAX_ITERATIONS:
                    break

                counter += 1

                next_date = _next_date(next_date)

        else:
            if start is None:
                start = now("UTC")
            anchor_tz = _pendulum_call(self.anchor_date, "in_tz", self.timezone)
            start, end = _prepare_scheduling_start_and_end(start, end, self.timezone)

            # break the interval into `days` and `seconds` because the datetime
            # library will handle DST boundaries properly if days are provided, but not
            # if we add `total seconds`. Therefore, `next_date + self.interval`
            # fails while `next_date.add(days=days, seconds=seconds)` works.
            interval_days = self.interval.days
            interval_seconds = self.interval.total_seconds() - (
                interval_days * 24 * 60 * 60
            )

            # A direct jump is exact for pure seconds and UTC calendar days.
            # Other intervals seek from the anchor below; the elapsed-time
            # estimate is only used for mixed intervals before the anchor.
            if interval_days == 0 or interval_seconds == 0:

                def _jump(intervals: int) -> DateTime:
                    return _pendulum_call(
                        anchor_tz,
                        "add",
                        days=interval_days * intervals,
                        seconds=interval_seconds * intervals,
                    )

            else:

                def _jump(intervals: int) -> DateTime:
                    return _pendulum_call(
                        anchor_tz,
                        "add",
                        seconds=self.interval.total_seconds() * intervals,
                    )

            offset = 0
            if (
                start >= anchor_tz
                and interval_days != 0
                and (interval_seconds != 0 or self.timezone != "UTC")
            ):
                # A skipped local time or the exact time of a mixed interval
                # crossing a DST change can shift every subsequent occurrence,
                # so advance from the anchor through that date.
                next_date = _seek_calendar_interval(
                    anchor_tz,
                    start,
                    self.timezone or "UTC",
                    days=interval_days,
                    seconds=interval_seconds,
                    advance=lambda dt, count, _day: _pendulum_call(
                        dt,
                        "add",
                        days=interval_days * count,
                        seconds=interval_seconds * count,
                    ),
                )
            else:
                offset = int(
                    (start - anchor_tz).total_seconds() / self.interval.total_seconds()
                )
                next_date = _jump(offset)

                # the exact-seconds estimate may overshoot the start date when a DST
                # change lies between the anchor and the start, so step back if needed
                while next_date > start:
                    offset -= 1
                    next_date = _jump(offset)

            before_anchor_days = (
                start < anchor_tz and interval_days != 0 and interval_seconds == 0
            )

            def _next_date(zdt: DateTime) -> DateTime:
                nonlocal offset
                if before_anchor_days and offset < 0:
                    offset += 1
                    return _jump(offset)
                return _pendulum_call(
                    zdt, "add", days=interval_days, seconds=interval_seconds
                )

            # daylight saving time boundaries can create a situation where the next
            # date is before the start date, so we advance it if necessary.
            # Compare instants: same-zone comparisons ignore `fold` in a
            # repeated hour.
            while next_date.timestamp() < start.timestamp():
                next_date = _next_date(next_date)

            counter = 0
            dates = set()

            while True:
                # if the end date was exceeded, exit
                if end and next_date.timestamp() > end.timestamp():
                    break

                # ensure no duplicates; weird things can happen with DST
                if next_date not in dates:
                    dates.add(next_date)
                    yield next_date

                # if enough dates have been collected or enough attempts were made, exit
                if len(dates) >= n or counter > MAX_ITERATIONS:
                    break

                counter += 1

                next_date = _next_date(next_date)


class CronSchedule(PrefectBaseModel):
    """
    Cron schedule

    NOTE: If the timezone is a DST-observing one, then the schedule will adjust
    itself appropriately. Cron's rules for DST are based on schedule times, not
    intervals. This means that an hourly cron schedule will fire on every new
    schedule hour, not every elapsed hour; for example, when clocks are set back
    this will result in a two-hour pause as the schedule will fire *the first
    time* 1am is reached and *the first time* 2am is reached, 120 minutes later.
    Longer schedules, such as one that fires at 9am every morning, will
    automatically adjust for DST.

    Args:
        cron (str): a valid cron string
        timezone (str): a valid timezone string in IANA tzdata format (for example,
            America/New_York).
        day_or (bool, optional): Control how croniter handles `day` and `day_of_week`
            entries. Defaults to True, matching cron which connects those values using
            OR. If the switch is set to False, the values are connected using AND. This
            behaves like fcron and enables you to e.g. define a job that executes each
            2nd friday of a month by setting the days of month and the weekday.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    cron: str = Field(default=..., examples=["0 0 * * *"])
    timezone: Optional[str] = Field(default=None, examples=["America/New_York"])
    day_or: bool = Field(
        default=True,
        description=(
            "Control croniter behavior for handling day and day_of_week entries."
        ),
    )

    @model_validator(mode="after")
    def validate_timezone(self):
        self.timezone = default_timezone(self.timezone, self.model_dump())
        return self

    @field_validator("cron")
    @classmethod
    def valid_cron_string(cls, v: str) -> str:
        return validate_cron_string(v)

    async def get_dates(
        self,
        n: Optional[int] = None,
        start: Optional[datetime.datetime] = None,
        end: Optional[datetime.datetime] = None,
    ) -> List[DateTime]:
        """Retrieves dates from the schedule. Up to 1,000 candidate dates are checked
        following the start date.

        Args:
            n (int): The number of dates to generate
            start (datetime.datetime, optional): The first returned date will be on or
                after this date. Defaults to None.  If a timezone-naive datetime is
                provided, it is assumed to be in the schedule's timezone.
            end (datetime.datetime, optional): The maximum scheduled date to return. If
                a timezone-naive datetime is provided, it is assumed to be in the
                schedule's timezone.

        Returns:
            List[DateTime]: A list of dates
        """
        return sorted(self._get_dates_generator(n=n, start=start, end=end))

    def _get_dates_generator(
        self,
        n: Optional[int] = None,
        start: Optional[datetime.datetime] = None,
        end: Optional[datetime.datetime] = None,
    ) -> Generator[DateTime, None, None]:
        """Retrieves dates from the schedule. Up to 1,000 candidate dates are checked
        following the start date.

        Args:
            n (int): The number of dates to generate
            start (datetime.datetime, optional): The first returned date will be on or
                after this date. Defaults to the current date. If a timezone-naive
                datetime is provided, it is assumed to be in the schedule's timezone.
            end (datetime.datetime, optional): No returned date will exceed this date.
                If a timezone-naive datetime is provided, it is assumed to be in the
                schedule's timezone.

        Returns:
            List[DateTime]: a list of dates
        """
        if start is None:
            start = now("UTC")

        start, end = _prepare_scheduling_start_and_end(start, end, self.timezone)

        if n is None:
            # if an end was supplied, we do our best to supply all matching dates (up to
            # MAX_ITERATIONS)
            if end is not None:
                n = MAX_ITERATIONS
            else:
                n = 1

        # `whenever` is a server dependency on every supported Python, so all
        # versions share one engine and one DST policy.
        yield from self._get_dates_whenever(n, start, end)

    def _get_dates_whenever(
        self, n: int, start: datetime.datetime, end: Optional[datetime.datetime]
    ) -> Generator[DateTime, None, None]:
        """Generate cron dates with instant bounds and first-occurrence fold resolution."""
        start = datetime.datetime.combine(start, start.timetz())
        start_naive = start.replace(tzinfo=None) - datetime.timedelta(seconds=1)
        if start.microsecond > 0:
            start_naive += datetime.timedelta(seconds=1)
        start_instant = _whenever_zdt_from_py(start)
        transition = start_instant.add(seconds=1).prev_transition()
        gap = 0.0
        if transition is not None:
            gap = (transition.offset - transition.subtract(seconds=1).offset).total(
                "seconds"
            )
            if 0 <= (start_instant - transition).total("seconds") < -gap:
                # Seek past repeated wall times without consuming the candidate budget.
                fold_end = _whenever_to_stdlib(transition).replace(
                    tzinfo=None
                ) - datetime.timedelta(seconds=gap)
                start_naive = fold_end - datetime.timedelta(seconds=1)

        def localize(wall_time: datetime.datetime) -> datetime.datetime:
            # Resolve independently of start so scheduler refills cannot add repeats.
            return _whenever_to_stdlib(
                _whenever_zdt_from_py(wall_time.replace(tzinfo=start.tzinfo, fold=0))
            )

        cron = croniter(self.cron, start_naive, day_or=self.day_or)  # type: ignore
        wall_times = iter(lambda: cron.get_next(datetime.datetime), None)
        candidate_dates: Iterator[datetime.datetime] = map(localize, wall_times)
        if transition is not None:
            if 0 <= (start_instant - transition).total("seconds") < gap:
                lookback = croniter(
                    self.cron,
                    start_naive - datetime.timedelta(seconds=gap),
                    day_or=self.day_or,
                )
                gap_end = _whenever_to_stdlib(transition).replace(tzinfo=None)
                shifted_times = takewhile(
                    lambda wall: wall < gap_end,
                    iter(lambda: lookback.get_next(datetime.datetime), None),
                )
                candidate_dates = merge(
                    map(localize, shifted_times),
                    candidate_dates,
                    key=lambda date: date.astimezone(datetime.timezone.utc),
                )

        start_utc = start.astimezone(datetime.timezone.utc)
        end_utc = end.astimezone(datetime.timezone.utc) if end else None
        dates = set()
        for next_date in islice(candidate_dates, MAX_ITERATIONS + 2):
            next_utc = next_date.astimezone(datetime.timezone.utc)
            if end_utc and next_utc > end_utc:
                break
            if next_utc >= start_utc and next_utc not in dates:
                dates.add(next_utc)
                yield create_datetime_instance(next_date)
            if len(dates) >= n:
                break


DEFAULT_ANCHOR_DATE = datetime.date(2020, 1, 1)


def _rrule_lookback_start(start: datetime.datetime) -> datetime.datetime:
    """Return an earlier `xafter` start when `start` is near a spring-forward gap.

    `dateutil` interprets nonexistent wall-clock times with the post-transition
    offset, placing them `gap` seconds earlier than their RFC 5545 forward-shifted
    instant. Looking back to `transition - gap` ensures `xafter` visits those
    occurrences when `start` falls within `gap` before or after a forward transition.
    """
    start_std = datetime.datetime.combine(start, start.timetz()).replace(
        fold=start.fold
    )
    start_zdt = _whenever_zdt_from_py(start_std)
    query_start = start_zdt

    prev = start_zdt.add(seconds=1).prev_transition()
    if prev is not None:
        gap = (prev.offset - prev.subtract(seconds=1).offset).total("seconds")
        if gap > 0 and 0 <= (start_zdt - prev).total("seconds") < gap:
            candidate = prev.subtract(seconds=gap)
            if candidate < query_start:
                query_start = candidate

    nxt = start_zdt.next_transition()
    if nxt is not None:
        gap = (nxt.offset - nxt.subtract(seconds=1).offset).total("seconds")
        if gap > 0 and 0 < (nxt - start_zdt).total("seconds") <= gap:
            candidate = nxt.subtract(seconds=gap)
            if candidate < query_start:
                query_start = candidate

    if query_start == start_zdt:
        return start
    return _whenever_to_stdlib(query_start)


def _rrule_wall_time_key(
    dt: datetime.datetime,
) -> tuple[int, int, int, int, int, int, int]:
    return (
        dt.year,
        dt.month,
        dt.day,
        dt.hour,
        dt.minute,
        dt.second,
        dt.microsecond,
    )


def _iter_resolved_rrule(
    rr: dateutil.rrule.rrule,
    query_start: datetime.datetime,
    tz: ZoneInfo,
    excluded_imaginary_wall_times: set[tuple[int, int, int, int, int, int, int]]
    | None = None,
) -> Generator[tuple[datetime.datetime, DateTime], None, None]:
    """Yield `(utc_instant, local_datetime)` in UTC order, shifting gap times forward."""
    pending: list[tuple[datetime.datetime, int, DateTime]] = []
    seq = 0

    # pass count = None to account for discrepancies with duplicates around DST
    # boundaries
    for next_date in rr.xafter(query_start, count=None, inc=True):
        exists = dateutil.tz.datetime_exists(next_date)
        if not exists:
            if (
                excluded_imaginary_wall_times
                and _rrule_wall_time_key(next_date) in excluded_imaginary_wall_times
            ):
                continue
            next_date = dateutil.tz.resolve_imaginary(next_date)

        resolved = create_datetime_instance(next_date).astimezone(tz)
        resolved_utc = resolved.astimezone(datetime.UTC)
        heappush(pending, (resolved_utc, seq, resolved))
        seq += 1

        if exists:
            while pending and pending[0][0] <= resolved_utc:
                item_utc, _, item_date = heappop(pending)
                yield item_utc, item_date

    while pending:
        item_utc, _, item_date = heappop(pending)
        yield item_utc, item_date


def _get_tzinfo(timezone: Optional[str]) -> Optional[datetime.tzinfo]:
    tz = dateutil.tz.gettz(timezone)
    if tz is not None or not timezone:
        return tz
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _format_rdate(dt: datetime.datetime, timezone: str) -> str:
    """
    Format an RDATE or EXDATE as wall-clock time in the schedule's timezone,
    which is how `RRuleSchedule.to_rrule()` reads a value ending in `Z` back.

    The second occurrence of a repeated hour has the same wall-clock time as
    the first, so it is written with its UTC offset instead.
    """
    if dt.tzinfo is None:
        return dt.strftime("%Y%m%dT%H%M%SZ")
    local = dt.astimezone(_get_tzinfo(timezone))
    if not (local.fold and dateutil.tz.datetime_ambiguous(local)):
        return local.strftime("%Y%m%dT%H%M%SZ")
    if not local.utcoffset():
        # the parser reads a zero offset as `Z`, so use the first occurrence's
        first_offset = dateutil.tz.enfold(local, fold=0).utcoffset()
        assert first_offset is not None
        local = dt.astimezone(datetime.timezone(first_offset))
    return local.strftime("%Y%m%dT%H%M%S%z")


def _localize_rdate(
    dt: datetime.datetime, timezone: Optional[datetime.tzinfo]
) -> datetime.datetime:
    """
    Read back an RDATE or EXDATE written by `_format_rdate`.
    """
    # A value ending in `Z` parses as `tzutc()`, or as `tzlocal()` when the
    # local timezone is UTC. `_format_rdate` never writes a zero offset, so
    # check the offset rather than the tzinfo type.
    if dt.tzinfo is None or not dt.utcoffset():
        return dt.replace(tzinfo=timezone)
    # A value with a UTC offset is already an exact instant. Keep its offset:
    # datetimes that share a tzinfo compare by wall-clock time and ignore `fold`.
    return dt


class RRuleSchedule(PrefectBaseModel):
    """
    RRule schedule, based on the iCalendar standard
    ([RFC 5545](https://datatracker.ietf.org/doc/html/rfc5545)) as
    implemented in `dateutils.rrule`.

    RRules are appropriate for any kind of calendar-date manipulation, including
    irregular intervals, repetition, exclusions, week day or day-of-month
    adjustments, and more.

    Note that as a calendar-oriented standard, `RRuleSchedules` are sensitive to
    to the initial timezone provided. A 9am daily schedule with a daylight saving
    time-aware start date will maintain a local 9am time through DST boundaries;
    a 9am daily schedule with a UTC start date will maintain a 9am UTC time.

    Args:
        rrule (str): a valid RRule string
        timezone (str, optional): a valid timezone string
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    rrule: str
    timezone: Optional[TimeZone] = "UTC"

    @field_validator("rrule")
    @classmethod
    def validate_rrule_str(cls, v: str) -> str:
        return validate_rrule_string(v)

    @field_validator("timezone")
    @classmethod
    def default_timezone_to_utc(cls, v: Optional[str]) -> str:
        # an explicit null means UTC, as in the client schema
        return "UTC" if v is None else v

    @classmethod
    def from_rrule(
        cls, rrule: dateutil.rrule.rrule | dateutil.rrule.rruleset
    ) -> "RRuleSchedule":
        if isinstance(rrule, dateutil.rrule.rrule):
            if rrule._dtstart.tzinfo is not None:
                timezone = getattr(rrule._dtstart.tzinfo, "name", None) or getattr(
                    rrule._dtstart.tzinfo, "key", "UTC"
                )
            else:
                timezone = "UTC"
            return RRuleSchedule(rrule=str(rrule), timezone=timezone)
        elif isinstance(rrule, dateutil.rrule.rruleset):
            dtstarts = [rr._dtstart for rr in rrule._rrule if rr._dtstart is not None]
            unique_dstarts = set(
                create_datetime_instance(d).astimezone(ZoneInfo("UTC"))
                for d in dtstarts
            )
            unique_timezones = set(d.tzinfo for d in dtstarts if d.tzinfo is not None)

            if len(unique_timezones) > 1:
                raise ValueError(
                    f"rruleset has too many dtstart timezones: {unique_timezones}"
                )

            if len(unique_dstarts) > 1:
                raise ValueError(f"rruleset has too many dtstarts: {unique_dstarts}")

            if unique_dstarts and unique_timezones:
                tzinfo = dtstarts[0].tzinfo
                timezone = getattr(tzinfo, "name", None) or getattr(
                    tzinfo, "key", "UTC"
                )
            else:
                timezone = "UTC"

            rruleset_string = ""
            if rrule._rrule:
                rruleset_string += "\n".join(str(r) for r in rrule._rrule)
            if rrule._exrule:
                rruleset_string += "\n" if rruleset_string else ""
                rruleset_string += "\n".join(str(r) for r in rrule._exrule).replace(
                    "RRULE", "EXRULE"
                )
            if rrule._rdate:
                rruleset_string += "\n" if rruleset_string else ""
                rruleset_string += "RDATE:" + ",".join(
                    _format_rdate(rd, timezone) for rd in rrule._rdate
                )
            if rrule._exdate:
                rruleset_string += "\n" if rruleset_string else ""
                rruleset_string += "EXDATE:" + ",".join(
                    _format_rdate(exd, timezone) for exd in rrule._exdate
                )
            return RRuleSchedule(rrule=rruleset_string, timezone=timezone)
        else:
            raise ValueError(f"Invalid RRule object: {rrule}")

    def to_rrule(self) -> dateutil.rrule.rrule:
        """
        Since rrule doesn't properly serialize/deserialize timezones, we localize dates
        here
        """
        rrule = dateutil.rrule.rrulestr(
            self.rrule,
            dtstart=DEFAULT_ANCHOR_DATE,
            cache=True,
        )
        timezone = _get_tzinfo(self.timezone)
        if isinstance(rrule, dateutil.rrule.rrule):
            kwargs = dict(dtstart=rrule._dtstart.replace(tzinfo=timezone))
            if rrule._until:
                kwargs.update(
                    until=rrule._until.replace(tzinfo=timezone),
                )
            return rrule.replace(**kwargs)
        elif isinstance(rrule, dateutil.rrule.rruleset):
            # update rrules
            localized_rrules = []
            for rr in rrule._rrule:
                kwargs = dict(dtstart=rr._dtstart.replace(tzinfo=timezone))
                if rr._until:
                    kwargs.update(
                        until=rr._until.replace(tzinfo=timezone),
                    )
                localized_rrules.append(rr.replace(**kwargs))
            rrule._rrule = localized_rrules

            # update exrules
            localized_exrules = []
            for exr in rrule._exrule:
                kwargs = dict(dtstart=exr._dtstart.replace(tzinfo=timezone))
                if exr._until:
                    kwargs.update(
                        until=exr._until.replace(tzinfo=timezone),
                    )
                localized_exrules.append(exr.replace(**kwargs))
            rrule._exrule = localized_exrules

            # update rdates
            localized_rdates = []
            for rd in rrule._rdate:
                localized_rdates.append(_localize_rdate(rd, timezone))
            rrule._rdate = localized_rdates

            # update exdates
            localized_exdates = []
            for exd in rrule._exdate:
                localized_exdates.append(_localize_rdate(exd, timezone))
            rrule._exdate = localized_exdates

            return rrule

    async def get_dates(
        self,
        n: Optional[int] = None,
        start: datetime.datetime = None,
        end: datetime.datetime = None,
    ) -> List[DateTime]:
        """Retrieves dates from the schedule. Up to 1,000 candidate dates are checked
        following the start date.

        Args:
            n (int): The number of dates to generate
            start (datetime.datetime, optional): The first returned date will be on or
                after this date. Defaults to None.  If a timezone-naive datetime is
                provided, it is assumed to be in the schedule's timezone.
            end (datetime.datetime, optional): The maximum scheduled date to return. If
                a timezone-naive datetime is provided, it is assumed to be in the
                schedule's timezone.

        Returns:
            List[DateTime]: A list of dates
        """
        return sorted(self._get_dates_generator(n=n, start=start, end=end))

    def _get_dates_generator(
        self,
        n: Optional[int] = None,
        start: Optional[datetime.datetime] = None,
        end: Optional[datetime.datetime] = None,
    ) -> Generator[DateTime, None, None]:
        """Retrieves dates from the schedule. Up to 1,000 candidate dates are checked
        following the start date.

        Args:
            n (int): The number of dates to generate
            start (datetime.datetime, optional): The first returned date will be on or
                after this date. Defaults to the current date. If a timezone-naive
                datetime is provided, it is assumed to be in the schedule's timezone.
            end (datetime.datetime, optional): No returned date will exceed this date.
                If a timezone-naive datetime is provided, it is assumed to be in the
                schedule's timezone.

        Returns:
            List[DateTime]: a list of dates
        """
        if start is None:
            start = now("UTC")

        start, end = _prepare_scheduling_start_and_end(start, end, self.timezone)

        if n is None:
            # if an end was supplied, we do our best to supply all matching dates (up
            # to MAX_ITERATIONS)
            if end is not None:
                n = MAX_ITERATIONS
            else:
                n = 1

        tz = ZoneInfo(self.timezone)
        start_utc = start.astimezone(datetime.UTC)
        end_utc = end.astimezone(datetime.UTC) if end is not None else None
        query_start = _rrule_lookback_start(start)

        rrule = self.to_rrule()
        excluded_instants: set[datetime.datetime] = set()
        excluded_imaginary_wall_times: set[tuple[int, int, int, int, int, int, int]] = (
            set()
        )
        exrule_stream: Iterator[datetime.datetime] = iter(())

        if isinstance(rrule, dateutil.rrule.rruleset):
            # Resolve each rruleset component before deduplicating so an
            # unresolved gap candidate (which dateutil maps to `gap` earlier)
            # cannot collide with an explicit-offset RDATE or EXDATE at that
            # earlier instant.
            for exd in rrule._exdate:
                if dateutil.tz.datetime_exists(exd):
                    excluded_instants.add(exd.astimezone(datetime.UTC))
                else:
                    excluded_imaginary_wall_times.add(_rrule_wall_time_key(exd))

            if rrule._exrule:
                exrule_stream = merge(
                    *(
                        (
                            ex_utc
                            for ex_utc, _ in _iter_resolved_rrule(exr, query_start, tz)
                        )
                        for exr in rrule._exrule
                    )
                )

            streams: list[Iterator[tuple[datetime.datetime, DateTime]]] = [
                _iter_resolved_rrule(rr, query_start, tz, excluded_imaginary_wall_times)
                for rr in rrule._rrule
            ]
            if rrule._rdate:
                resolved_rdates: list[tuple[datetime.datetime, DateTime]] = []
                for rd in rrule._rdate:
                    if not dateutil.tz.datetime_exists(rd):
                        if _rrule_wall_time_key(rd) in excluded_imaginary_wall_times:
                            continue
                        rd = dateutil.tz.resolve_imaginary(rd)
                    resolved_rd = create_datetime_instance(rd).astimezone(tz)
                    resolved_rdates.append(
                        (resolved_rd.astimezone(datetime.UTC), resolved_rd)
                    )
                resolved_rdates.sort(key=lambda item: item[0])
                streams.append(iter(resolved_rdates))

            candidates: Iterator[tuple[datetime.datetime, DateTime]] = (
                merge(*streams, key=lambda item: item[0])
                if len(streams) > 1
                else (streams[0] if streams else iter(()))
            )
        else:
            candidates = _iter_resolved_rrule(rrule, query_start, tz)

        seen: set[datetime.datetime] = set()
        emitted = 0
        counter = 0
        next_ex_utc = next(exrule_stream, None)

        for resolved_utc, resolved in candidates:
            if end_utc is not None and resolved_utc > end_utc:
                break
            if resolved_utc < start_utc:
                continue

            while next_ex_utc is not None and next_ex_utc < resolved_utc:
                next_ex_utc = next(exrule_stream, None)
            if next_ex_utc == resolved_utc or resolved_utc in excluded_instants:
                continue

            if resolved_utc not in seen:
                # ensure no duplicates; weird things can happen with DST. Compare
                # instants: datetimes in the same timezone compare by wall-clock
                # time, so both 01:30s of a fall-back day would count as one.
                seen.add(resolved_utc)
                emitted += 1
                yield resolved

                if emitted >= n or counter > MAX_ITERATIONS:
                    break

                counter += 1


SCHEDULE_TYPES = Union[IntervalSchedule, CronSchedule, RRuleSchedule]
