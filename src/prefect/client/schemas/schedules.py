"""
Schedule schemas
"""

import calendar
import datetime
import math
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Optional, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import dateutil
import dateutil.rrule
import dateutil.tz
from pydantic import AfterValidator, ConfigDict, Field, field_validator, model_validator
from typing_extensions import TypeAlias, TypeGuard

from prefect._internal.schemas.bases import PrefectBaseModel
from prefect._internal.schemas.validators import (
    default_anchor_date,
    default_timezone,
    validate_cron_string,
    validate_rrule_string,
)
from prefect.types._datetime import Date, DateTime, get_timezones, now

MAX_ITERATIONS = 1000
# approx. 1 years worth of RDATEs + buffer
MAX_RRULE_LENGTH = 6500


def _find_iana_timezone_name(
    tzinfo: datetime.tzinfo,
    dt: Optional[datetime.datetime] = None,
) -> Optional[str]:
    """Return a valid IANA timezone name for *tzinfo*, or `None`."""
    # zoneinfo exposes `key`, pendulum `name`, pytz `zone`
    for attr in ("key", "name", "zone"):
        value: Optional[str] = getattr(tzinfo, attr, None)
        if value and is_valid_timezone(value):
            return value

    filename: Optional[str] = getattr(tzinfo, "_filename", None)
    if filename:
        normalized = filename.replace("\\", "/")
        marker = "/zoneinfo/"
        idx = normalized.find(marker)
        if idx != -1:
            candidate = normalized[idx + len(marker) :]
            if candidate and is_valid_timezone(candidate):
                return candidate
        elif is_valid_timezone(normalized):
            # `dateutil` may store a bare IANA name (e.g. when resolving
            # through the `tzdata` package, as on Windows) rather than a
            # path into a zoneinfo directory.
            return normalized

    # Map whole-hour fixed offsets to their exact IANA Etc/GMT* zone (POSIX sign
    # inverted) so calendar recurrence rules never shift across month/day bounds.
    if _is_fixed_offset_timezone(tzinfo) and dt is not None:
        offset = tzinfo.utcoffset(dt)
        if offset is not None:
            if offset.microseconds != 0:
                raise ValueError(
                    "Cannot serialize fixed-offset timezone with fractional seconds "
                    f"({offset}) in RRULE"
                )
            total_seconds = int(offset.total_seconds())
            if total_seconds == 0:
                return "UTC"
            if total_seconds % 3600 == 0:
                hours = total_seconds // 3600
                if -12 <= hours <= 14:
                    candidate = f"Etc/GMT{-hours:+d}"
                    if is_valid_timezone(candidate):
                        return candidate

    return None


def _is_constant_offset_zone_name(name: Optional[str]) -> bool:
    """Return True for canonical IANA zone names guaranteed to have no DST."""
    return name is not None and (
        name in ("UTC", "Etc/UTC", "GMT", "Etc/GMT", "Etc/GMT0")
        or name.startswith(("Etc/GMT+", "Etc/GMT-"))
    )


def _is_constant_offset_timezone(
    tzinfo: datetime.tzinfo,
    dt: Optional[datetime.datetime] = None,
) -> bool:
    """Return True when *tzinfo* is fixed-offset or a canonical constant-offset zone."""
    return _is_fixed_offset_timezone(tzinfo) or _is_constant_offset_zone_name(
        _find_iana_timezone_name(tzinfo, dt)
    )


def _is_fixed_offset_timezone(tzinfo: datetime.tzinfo) -> bool:
    """Return True when *tzinfo* has a constant UTC offset with no DST rules."""
    if isinstance(tzinfo, (datetime.timezone, dateutil.tz.tzoffset, dateutil.tz.tzutc)):
        return True
    if type(tzinfo).__name__ in ("FixedTimezone", "_FixedOffset") and (
        type(tzinfo).__module__.startswith(("pendulum.", "pytz"))
    ):
        return True
    if type(tzinfo).__name__ == "TzInfo" and type(tzinfo).__module__.startswith(
        "pydantic_core"
    ):
        return True
    if isinstance(tzinfo, dateutil.tz.tzlocal):
        return not getattr(tzinfo, "_hasdst", True)
    if isinstance(tzinfo, dateutil.tz.tzrange):
        return not getattr(tzinfo, "hasdst", True)
    if isinstance(tzinfo, dateutil.tz.tzfile):
        return (
            not getattr(tzinfo, "_trans_list_utc", None)
            and getattr(tzinfo, "_ttinfo_dst", None) is None
        )
    return False


def _are_equivalent_iana_zones(
    tz_a: str,
    tz_b: str,
    *,
    r: Optional[dateutil.rrule.rrule] = None,
) -> bool:
    """Return True when two IANA zones match globally or across *r*'s active span."""
    if tz_a == tz_b:
        return True
    a = _get_tzinfo(tz_a)
    b = _get_tzinfo(tz_b)
    if a is None or b is None:
        return False
    trans_a = getattr(a, "_trans_list_utc", None)
    trans_b = getattr(b, "_trans_list_utc", None)
    if (
        isinstance(a, dateutil.tz.tzfile)
        and isinstance(b, dateutil.tz.tzfile)
        and trans_a == trans_b
        and getattr(a, "_trans_idx", None) == getattr(b, "_trans_idx", None)
        and [
            (t.offset, t.isdst, t.dstoffset)
            for t in (getattr(a, "_ttinfo_list", None) or ())
        ]
        == [
            (t.offset, t.isdst, t.dstoffset)
            for t in (getattr(b, "_ttinfo_list", None) or ())
        ]
    ):
        return True
    if r is None:
        return False
    count = getattr(r, "_count", None)
    if count == 0:
        return True
    dtstart = _rrule_dt(r)
    if dtstart is None or dtstart.tzinfo is None:
        return False
    plain_dtstart = datetime.datetime(
        dtstart.year,
        dtstart.month,
        dtstart.day,
        dtstart.hour,
        dtstart.minute,
        dtstart.second,
        dtstart.microsecond,
        tzinfo=dtstart.tzinfo,
        fold=dtstart.fold,
    )
    start_utc = plain_dtstart.astimezone(datetime.timezone.utc)
    freq = getattr(r, "_freq", None)
    if (
        count is not None
        and 1 <= count <= MAX_ITERATIONS
        and isinstance(freq, int)
        and freq <= dateutil.rrule.DAILY
        and not getattr(r, "_bysetpos", None)
    ):
        months: tuple[int, ...] = tuple(getattr(r, "_bymonth", ()) or ())
        monthdays: tuple[int, ...] = tuple(getattr(r, "_bymonthday", ()) or ())
        nmonthdays: tuple[int, ...] = tuple(getattr(r, "_bynmonthday", ()) or ())
        max_days = (0, 31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
        if (
            months
            and monthdays
            and not nmonthdays
            and all(d > max_days[m] for m in months for d in monthdays)
        ):
            return True
        try:
            scan_until = plain_dtstart + datetime.timedelta(days=366 * 4)
        except OverflowError:
            scan_until = datetime.datetime.max.replace(tzinfo=plain_dtstart.tzinfo)
        matched = 0
        for occ in r.replace(dtstart=plain_dtstart, count=None, until=scan_until):
            matched += 1
            occ_utc = occ.astimezone(datetime.timezone.utc)
            if occ_utc.astimezone(a).utcoffset() != occ_utc.astimezone(b).utcoffset():
                return False
            if matched == count:
                return True
    if start_utc.astimezone(a).utcoffset() != start_utc.astimezone(b).utcoffset():
        return False
    if trans_a is None or trans_b is None:
        return False
    end_utc: Optional[datetime.datetime] = None
    until_dt = _rrule_dt(r, "_until")
    if until_dt is not None:
        end_utc = (
            until_dt.astimezone(datetime.timezone.utc)
            if until_dt.tzinfo is not None
            else until_dt.replace(tzinfo=dtstart.tzinfo).astimezone(
                datetime.timezone.utc
            )
        )
    elif (
        count is not None
        and count >= 1
        and not any(
            getattr(r, "_original_rule", {}).get(k) is not None
            for k in (
                "bymonthday",
                "byweekday",
                "byyearday",
                "byweekno",
                "bymonth",
                "byeaster",
                "byhour",
                "byminute",
                "bysecond",
            )
        )
        and not getattr(r, "_bynweekday", None)
        and not getattr(r, "_bysetpos", None)
    ):
        interval = int(getattr(r, "_interval", 1) or 1)
        steps = (count - 1) * interval
        freq = getattr(r, "_freq", None)
        try:
            if steps == 0:
                end_utc = start_utc
            elif freq == dateutil.rrule.SECONDLY:
                end_utc = (
                    plain_dtstart + datetime.timedelta(seconds=steps)
                ).astimezone(datetime.timezone.utc)
            elif freq == dateutil.rrule.MINUTELY:
                end_utc = (
                    plain_dtstart + datetime.timedelta(minutes=steps)
                ).astimezone(datetime.timezone.utc)
            elif freq == dateutil.rrule.HOURLY:
                end_utc = (plain_dtstart + datetime.timedelta(hours=steps)).astimezone(
                    datetime.timezone.utc
                )
            elif freq == dateutil.rrule.DAILY:
                end_utc = (plain_dtstart + datetime.timedelta(days=steps)).astimezone(
                    datetime.timezone.utc
                )
            elif freq == dateutil.rrule.WEEKLY:
                end_utc = (plain_dtstart + datetime.timedelta(weeks=steps)).astimezone(
                    datetime.timezone.utc
                )
        except OverflowError:
            end_utc = None
    if end_utc is None:
        return False
    start_ts = start_utc.timestamp()
    end_ts = end_utc.timestamp()
    for ts in (*trans_a, *trans_b):
        if start_ts <= ts <= end_ts:
            probe = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
            if probe.astimezone(a).utcoffset() != probe.astimezone(b).utcoffset():
                return False
    return end_utc.astimezone(a).utcoffset() == end_utc.astimezone(b).utcoffset()


def _iana_timezone_name(
    tzinfo: datetime.tzinfo,
    dt: Optional[datetime.datetime] = None,
) -> str:
    """Return a valid IANA timezone name for *tzinfo*, or `"UTC"`."""
    return _find_iana_timezone_name(tzinfo, dt) or "UTC"


def _shift_rrule_clock_filters(
    r: dateutil.rrule.rrule,
    dtstart: datetime.datetime,
    offset_seconds: int,
) -> tuple[dict[str, tuple[int, ...]], bool]:
    """Shift explicit BYHOUR/BYMINUTE/BYSECOND filters by *offset_seconds*.

    Returns `(replacement_kwargs, crosses_date_boundary)` when the shifted
    time-of-day set is exactly representable without changing recurrence phase
    or BYSETPOS order, and fails closed with `ValueError` otherwise.
    """
    orig: dict[str, Any] = getattr(r, "_original_rule", {})
    freq = getattr(r, "_freq", None)
    if not any(orig.get(k) is not None for k in ("byhour", "byminute", "bysecond")):
        # Sub-daily recurrences sweep every clock slot across midnight, so any
        # non-zero offset crosses a date boundary for calendar selectors.
        return {}, freq in (
            dateutil.rrule.HOURLY,
            dateutil.rrule.MINUTELY,
            dateutil.rrule.SECONDLY,
        )

    raw_hours: Any = getattr(r, "_byhour", None)
    raw_minutes: Any = getattr(r, "_byminute", None)
    raw_seconds: Any = getattr(r, "_bysecond", None)
    interval = int(getattr(r, "_interval", 1) or 1)
    has_bysetpos = bool(getattr(r, "_bysetpos", None))

    def _validate_carries(
        carries: set[int], dtstart_carry: int, period_seconds: int
    ) -> None:
        if has_bysetpos and (len(carries) > 1 or any(c != 0 for c in carries)):
            raise ValueError(
                "Cannot normalize non-IANA rrule with BYSETPOS when clock filters "
                "cross a recurrence-period boundary"
            )
        if interval > 1 and (len(carries) > 1 or dtstart_carry not in carries):
            raise ValueError(
                "Cannot normalize interval-based rrule with explicit clock filters "
                "whose shifted recurrence phase crosses a period boundary"
            )
        # Validate hour/minute-level phase for sub-daily frequencies even when
        # coarser clock filters are explicitly set.
        if (
            interval > 1
            and freq == dateutil.rrule.HOURLY
            and period_seconds > 3600
            and offset_seconds % 3600 != 0
        ):
            raise ValueError(
                "Cannot normalize HOURLY interval rrule with explicit clock filters "
                "when the timezone offset has a sub-hour component"
            )
        if (
            interval > 1
            and freq == dateutil.rrule.MINUTELY
            and period_seconds > 60
            and offset_seconds % 60 != 0
        ):
            raise ValueError(
                "Cannot normalize MINUTELY interval rrule with explicit clock filters "
                "when the timezone offset has a sub-minute component"
            )

    if raw_hours is not None and raw_minutes is not None and raw_seconds is not None:
        shifted_with_carry = {
            (
                (total := h * 3600 + m * 60 + s + offset_seconds) // 86400,
                (total % 86400) // 3600,
                ((total % 86400) % 3600) // 60,
                total % 60,
            )
            for h in raw_hours
            for m in raw_minutes
            for s in raw_seconds
        }
        dtstart_carry = (
            dtstart.hour * 3600 + dtstart.minute * 60 + dtstart.second + offset_seconds
        ) // 86400
        carries = {t[0] for t in shifted_with_carry}
        _validate_carries(carries, dtstart_carry, 86400)
        shifted_triples = {(t[1], t[2], t[3]) for t in shifted_with_carry}
        new_h = tuple(sorted({t[0] for t in shifted_triples}))
        new_m = tuple(sorted({t[1] for t in shifted_triples}))
        new_s = tuple(sorted({t[2] for t in shifted_triples}))
        if len(shifted_triples) == len(new_h) * len(new_m) * len(new_s):
            return (
                {"byhour": new_h, "byminute": new_m, "bysecond": new_s},
                any(c != 0 for c in carries),
            )
        raise ValueError(
            "Cannot normalize non-IANA rrule whose shifted clock filters cannot be "
            "represented as RFC 5545 BYHOUR/BYMINUTE/BYSECOND filters"
        )

    if raw_hours is None and raw_minutes is not None and raw_seconds is not None:
        shifted_with_carry = {
            (
                (total := m * 60 + s + offset_seconds) // 3600,
                (total % 3600) // 60,
                total % 60,
            )
            for m in raw_minutes
            for s in raw_seconds
        }
        dtstart_carry = (dtstart.minute * 60 + dtstart.second + offset_seconds) // 3600
        carries = {t[0] for t in shifted_with_carry}
        _validate_carries(carries, dtstart_carry, 3600)
        shifted_pairs = {(t[1], t[2]) for t in shifted_with_carry}
        new_m = tuple(sorted({t[0] for t in shifted_pairs}))
        new_s = tuple(sorted({t[1] for t in shifted_pairs}))
        if len(shifted_pairs) == len(new_m) * len(new_s):
            return (
                {"byminute": new_m, "bysecond": new_s},
                any(c != 0 for c in carries),
            )
        raise ValueError(
            "Cannot normalize non-IANA rrule whose shifted clock filters cannot be "
            "represented as RFC 5545 BYHOUR/BYMINUTE/BYSECOND filters"
        )

    if raw_hours is None and raw_minutes is None and raw_seconds is not None:
        shifted_with_carry = {
            (
                (total := s + offset_seconds) // 60,
                total % 60,
            )
            for s in raw_seconds
        }
        dtstart_carry = (dtstart.second + offset_seconds) // 60
        carries = {t[0] for t in shifted_with_carry}
        _validate_carries(carries, dtstart_carry, 60)
        new_s = tuple(sorted({t[1] for t in shifted_with_carry}))
        return {"bysecond": new_s}, any(c != 0 for c in carries)

    raise ValueError(
        "Cannot normalize non-IANA rrule whose shifted clock filters cannot be "
        "represented as RFC 5545 BYHOUR/BYMINUTE/BYSECOND filters"
    )


def _convert_until_to_target_tz(
    plain_until: datetime.datetime,
    target_tz: Optional[datetime.tzinfo],
) -> datetime.datetime:
    """Convert *plain_until* into *target_tz*, rejecting gap times and clamping."""
    try:
        if not dateutil.tz.datetime_exists(plain_until):
            raise ValueError(
                "Cannot serialize rrule with a nonexistent gap-time UNTIL bound"
            )
        return plain_until.astimezone(target_tz)
    except OverflowError:
        bound = (
            datetime.datetime.max if plain_until.year >= 9999 else datetime.datetime.min
        )
        return bound.replace(tzinfo=target_tz)


def _find_nearby_spring_transition(
    end_ts: float, target_tz: Optional[datetime.tzinfo]
) -> Optional[float]:
    """Binary-search for a spring-forward DST transition within +-24h of *end_ts*."""
    if target_tz is None:
        return None
    lo = int(end_ts) - 86400
    hi = int(end_ts) + 86400
    try:
        lo_off = (
            datetime.datetime.fromtimestamp(lo, tz=datetime.timezone.utc)
            .astimezone(target_tz)
            .utcoffset()
        )
        hi_off = (
            datetime.datetime.fromtimestamp(hi, tz=datetime.timezone.utc)
            .astimezone(target_tz)
            .utcoffset()
        )
    except (ValueError, OverflowError, OSError):
        return None
    if lo_off is None or hi_off is None or hi_off <= lo_off:
        return None
    while lo < hi:
        mid = (lo + hi) // 2
        mid_off = (
            datetime.datetime.fromtimestamp(mid, tz=datetime.timezone.utc)
            .astimezone(target_tz)
            .utcoffset()
        )
        if mid_off == lo_off:
            lo = mid + 1
        else:
            hi = mid
    return float(lo)


def _spring_gap_delta(
    ts: float, tz: Optional[datetime.tzinfo]
) -> Optional[datetime.timedelta]:
    """Return positive offset jump at spring transition *ts*, or None."""
    if tz is None:
        return None
    try:
        before_off = (
            datetime.datetime.fromtimestamp(ts - 1, tz=datetime.timezone.utc)
            .astimezone(tz)
            .utcoffset()
        )
        after_off = (
            datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
            .astimezone(tz)
            .utcoffset()
        )
    except (ValueError, OverflowError, OSError):
        return None
    if before_off is None or after_off is None or after_off <= before_off:
        return None
    return after_off - before_off


def _matches_rrule_selectors_and_phase(
    exrule: dateutil.rrule.rrule,
    ex_naive: datetime.datetime,
    cand_naive: datetime.datetime,
) -> Optional[bool]:
    """Return exact O(1) membership for common unbounded rules, or None if fallback needed."""
    if getattr(exrule, "_bysetpos", None) or getattr(exrule, "_bynweekday", None):
        return None
    orig: dict[str, Any] = getattr(exrule, "_original_rule", {})
    if orig.get("byweekno") is not None or orig.get("byeaster") is not None:
        return None
    if orig.get("bymonth") is not None and cand_naive.month not in (
        getattr(exrule, "_bymonth", None) or ()
    ):
        return False
    if orig.get("bymonthday") is not None:
        bmd: set[int] = set(getattr(exrule, "_bymonthday", None) or ())
        bnmd: set[int] = set(getattr(exrule, "_bynmonthday", None) or ())
        days_in_month = calendar.monthrange(cand_naive.year, cand_naive.month)[1]
        if (
            cand_naive.day not in bmd
            and (cand_naive.day - days_in_month - 1) not in bnmd
        ):
            return False
    if orig.get("byweekday") is not None and cand_naive.weekday() not in (
        getattr(exrule, "_byweekday", None) or ()
    ):
        return False
    if orig.get("byyearday") is not None:
        byd: set[int] = set(getattr(exrule, "_byyearday", None) or ())
        doy = cand_naive.timetuple().tm_yday
        days_in_year = 366 if calendar.isleap(cand_naive.year) else 365
        if doy not in byd and (doy - days_in_year - 1) not in byd:
            return False
    if orig.get("byhour") is not None and cand_naive.hour not in (
        getattr(exrule, "_byhour", None) or ()
    ):
        return False
    if orig.get("byminute") is not None and cand_naive.minute not in (
        getattr(exrule, "_byminute", None) or ()
    ):
        return False
    if orig.get("bysecond") is not None and cand_naive.second not in (
        getattr(exrule, "_bysecond", None) or ()
    ):
        return False
    freq = getattr(exrule, "_freq", None)
    interval = int(getattr(exrule, "_interval", 1) or 1)
    if interval <= 0:
        return None
    if cand_naive.microsecond != ex_naive.microsecond:
        return False
    if freq == dateutil.rrule.SECONDLY:
        return int((cand_naive - ex_naive).total_seconds()) % interval == 0
    if freq == dateutil.rrule.MINUTELY:
        if orig.get("bysecond") is None and cand_naive.second != ex_naive.second:
            return False
        min_delta = (
            cand_naive.replace(second=0) - ex_naive.replace(second=0)
        ).total_seconds() // 60
        return min_delta % interval == 0
    if freq == dateutil.rrule.HOURLY:
        if orig.get("byminute") is None and cand_naive.minute != ex_naive.minute:
            return False
        if orig.get("bysecond") is None and cand_naive.second != ex_naive.second:
            return False
        hour_delta = (
            cand_naive.replace(minute=0, second=0)
            - ex_naive.replace(minute=0, second=0)
        ).total_seconds() // 3600
        return hour_delta % interval == 0
    if freq == dateutil.rrule.DAILY:
        if orig.get("byhour") is None and cand_naive.hour != ex_naive.hour:
            return False
        if orig.get("byminute") is None and cand_naive.minute != ex_naive.minute:
            return False
        if orig.get("bysecond") is None and cand_naive.second != ex_naive.second:
            return False
        return (cand_naive.date() - ex_naive.date()).days % interval == 0
    if freq == dateutil.rrule.WEEKLY:
        if orig.get("byweekday") is None and cand_naive.weekday() != ex_naive.weekday():
            return False
        if orig.get("byhour") is None and cand_naive.hour != ex_naive.hour:
            return False
        if orig.get("byminute") is None and cand_naive.minute != ex_naive.minute:
            return False
        if orig.get("bysecond") is None and cand_naive.second != ex_naive.second:
            return False
        wkst = getattr(exrule, "_wkst", 0)
        ex_wk_start = ex_naive.date() - datetime.timedelta(
            days=(ex_naive.weekday() - wkst) % 7
        )
        cand_wk_start = cand_naive.date() - datetime.timedelta(
            days=(cand_naive.weekday() - wkst) % 7
        )
        return ((cand_wk_start - ex_wk_start).days // 7) % interval == 0
    if freq == dateutil.rrule.MONTHLY:
        if (
            orig.get("bymonthday") is None
            and orig.get("byweekday") is None
            and cand_naive.day != ex_naive.day
        ):
            return False
        if orig.get("byhour") is None and cand_naive.hour != ex_naive.hour:
            return False
        if orig.get("byminute") is None and cand_naive.minute != ex_naive.minute:
            return False
        if orig.get("bysecond") is None and cand_naive.second != ex_naive.second:
            return False
        month_delta = (cand_naive.year - ex_naive.year) * 12 + (
            cand_naive.month - ex_naive.month
        )
        return month_delta % interval == 0
    if freq == dateutil.rrule.YEARLY:
        if (
            orig.get("bymonth") is None
            and orig.get("byyearday") is None
            and orig.get("byweekday") is None
            and orig.get("bymonthday") is None
            and cand_naive.month != ex_naive.month
        ):
            return False
        if (
            orig.get("bymonthday") is None
            and orig.get("byweekday") is None
            and orig.get("byyearday") is None
            and cand_naive.day != ex_naive.day
        ):
            return False
        if orig.get("byhour") is None and cand_naive.hour != ex_naive.hour:
            return False
        if orig.get("byminute") is None and cand_naive.minute != ex_naive.minute:
            return False
        if orig.get("bysecond") is None and cand_naive.second != ex_naive.second:
            return False
        return (cand_naive.year - ex_naive.year) % interval == 0
    return None


def _exrule_matches_rdate_via_dst_gap(
    exrule: dateutil.rrule.rrule,
    rd_src: datetime.datetime,
    rd_plain: datetime.datetime,
) -> bool:
    """Return True if *exrule* excludes *rd_src* via a nonexistent gap occurrence whose wall time differs from *rd_plain*."""
    ex_dt = _rrule_dt(exrule)
    if ex_dt is None or ex_dt.tzinfo is None or rd_src.tzinfo is ex_dt.tzinfo:
        return False
    ex_tz = ex_dt.tzinfo
    ex_naive = datetime.datetime(
        ex_dt.year,
        ex_dt.month,
        ex_dt.day,
        ex_dt.hour,
        ex_dt.minute,
        ex_dt.second,
        ex_dt.microsecond,
    )
    rd_utc = rd_src.astimezone(datetime.timezone.utc)
    ts = _find_nearby_spring_transition(rd_utc.timestamp(), ex_tz)
    if ts is None:
        return False
    try:
        before_off = (
            datetime.datetime.fromtimestamp(ts - 1, tz=datetime.timezone.utc)
            .astimezone(ex_tz)
            .utcoffset()
        )
        after_off = (
            datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
            .astimezone(ex_tz)
            .utcoffset()
        )
    except (ValueError, OverflowError, OSError):
        return False
    if before_off is None or after_off is None or after_off <= before_off:
        return False
    ex_until = _rrule_dt(exrule, "_until")
    ex_until_naive: Optional[datetime.datetime] = None
    if ex_until is not None:
        if ex_until.tzinfo is not None:
            _eu = ex_until.astimezone(ex_tz)
            ex_until_naive = datetime.datetime(
                _eu.year,
                _eu.month,
                _eu.day,
                _eu.hour,
                _eu.minute,
                _eu.second,
                _eu.microsecond,
            )
        else:
            ex_until_naive = datetime.datetime(
                ex_until.year,
                ex_until.month,
                ex_until.day,
                ex_until.hour,
                ex_until.minute,
                ex_until.second,
                ex_until.microsecond,
            )
    ex_count: Optional[int] = getattr(exrule, "_count", None)
    rd_plain_wall = datetime.datetime(
        rd_plain.year,
        rd_plain.month,
        rd_plain.day,
        rd_plain.hour,
        rd_plain.minute,
        rd_plain.second,
        rd_plain.microsecond,
    )
    for off in (after_off, before_off):
        cand_naive = (rd_utc + off).replace(tzinfo=None)
        if cand_naive == rd_plain_wall or cand_naive < ex_naive:
            continue
        if ex_until_naive is not None and cand_naive > ex_until_naive:
            continue
        cand = cand_naive.replace(tzinfo=ex_tz)
        if dateutil.tz.datetime_exists(cand):
            continue
        if cand != rd_src:
            continue
        if ex_count is not None and ex_count <= 4096:
            if exrule.between(cand, cand, inc=True):  # pyright: ignore[reportUnknownMemberType] missing type hints
                return True
            continue
        match = _matches_rrule_selectors_and_phase(exrule, ex_naive, cand_naive)
        if match is True:
            if ex_count is not None:
                orig: dict[str, Any] = getattr(exrule, "_original_rule", {})
                has_filters = any(
                    orig.get(k) is not None
                    for k in (
                        "bymonth",
                        "bymonthday",
                        "byweekday",
                        "byyearday",
                        "byweekno",
                        "byeaster",
                        "byhour",
                        "byminute",
                        "bysecond",
                    )
                )
                freq_val = getattr(exrule, "_freq", None)
                interval_val = int(getattr(exrule, "_interval", 1) or 1)
                if not has_filters and interval_val > 0 and isinstance(freq_val, int):
                    unit = {
                        dateutil.rrule.SECONDLY: 1,
                        dateutil.rrule.MINUTELY: 60,
                        dateutil.rrule.HOURLY: 3600,
                        dateutil.rrule.DAILY: 86400,
                    }.get(freq_val)
                    if unit is not None:
                        step_idx = (
                            int((cand_naive - ex_naive).total_seconds())
                            // (unit * interval_val)
                            + 1
                        )
                        if step_idx > ex_count:
                            continue
            return True
        if match is False:
            continue
        freq = getattr(exrule, "_freq", None)
        if freq in (
            dateutil.rrule.YEARLY,
            dateutil.rrule.MONTHLY,
            dateutil.rrule.WEEKLY,
        ) and (cand_naive.year - ex_naive.year <= 10):
            if exrule.between(cand, cand, inc=True):  # pyright: ignore[reportUnknownMemberType] missing type hints
                return True
            continue
        return True
    return False


def _validate_dst_gap_until_shift(
    r: dateutil.rrule.rrule,
    plain_dtstart: datetime.datetime,
    plain_until: datetime.datetime,
    target_tz: Optional[datetime.tzinfo],
    effective_tz: str,
) -> None:
    """Reject UNTIL normalization when a cutoff-changing DST gap is generated."""
    if _is_constant_offset_zone_name(effective_tz):
        return
    end_ts = plain_until.astimezone(datetime.timezone.utc).timestamp()
    trans = getattr(target_tz, "_trans_list_utc", None)
    if trans is None:
        nearby = _find_nearby_spring_transition(end_ts, target_tz)
        trans = (nearby,) if nearby is not None else ()
    if not trans:
        return
    start_ts = plain_dtstart.astimezone(datetime.timezone.utc).timestamp()
    freq = getattr(r, "_freq", None)
    interval = int(getattr(r, "_interval", 1) or 1)
    orig_rule: dict[str, Any] = getattr(r, "_original_rule", {})
    allowed_hours: Optional[set[int]] = None
    raw_byhour = orig_rule.get("byhour")
    if raw_byhour is not None:
        allowed_hours = {raw_byhour} if isinstance(raw_byhour, int) else set(raw_byhour)
    elif freq in (
        dateutil.rrule.YEARLY,
        dateutil.rrule.MONTHLY,
        dateutil.rrule.WEEKLY,
        dateutil.rrule.DAILY,
    ):
        allowed_hours = {plain_dtstart.hour}
    elif freq == dateutil.rrule.HOURLY and interval > 0:
        hour_step = math.gcd(interval, 24)
        allowed_hours = {
            (plain_dtstart.hour + k * hour_step) % 24 for k in range(24 // hour_step)
        }
    elif (
        freq == dateutil.rrule.MINUTELY
        and interval > 0
        and interval % 60 == 0
        and orig_rule.get("byminute") is None
    ):
        hour_step = math.gcd(interval // 60, 24)
        allowed_hours = {
            (plain_dtstart.hour + k * hour_step) % 24 for k in range(24 // hour_step)
        }
    elif (
        freq == dateutil.rrule.SECONDLY
        and interval > 0
        and interval % 3600 == 0
        and orig_rule.get("byminute") is None
        and orig_rule.get("bysecond") is None
    ):
        hour_step = math.gcd(interval // 3600, 24)
        allowed_hours = {
            (plain_dtstart.hour + k * hour_step) % 24 for k in range(24 // hour_step)
        }
    unit_seconds = (
        {
            dateutil.rrule.HOURLY: 3600,
            dateutil.rrule.MINUTELY: 60,
            dateutil.rrule.SECONDLY: 1,
        }.get(freq)
        if isinstance(freq, int)
        else None
    )
    has_subdaily_filters = (
        any(
            orig_rule.get(k) is not None
            for k in (
                "bymonth",
                "bymonthday",
                "byyearday",
                "byweekno",
                "byweekday",
                "byeaster",
                "byhour",
                "byminute",
                "bysecond",
            )
        )
        or bool(getattr(r, "_bynweekday", None))
        or bool(getattr(r, "_bysetpos", None))
    )
    allowed_months: Optional[set[int]] = (
        set(getattr(r, "_bymonth", ()) or ())
        if orig_rule.get("bymonth") is not None
        else None
    )
    allowed_weekdays: Optional[set[int]] = (
        set(getattr(r, "_byweekday", ()) or ())
        if orig_rule.get("byweekday") is not None
        and not getattr(r, "_bynweekday", None)
        else None
    )
    allowed_monthdays: set[int] = (
        set(getattr(r, "_bymonthday", ()) or ())
        if orig_rule.get("bymonthday") is not None
        else set()
    )
    allowed_nmonthdays: set[int] = (
        set(getattr(r, "_bynmonthday", ()) or ())
        if orig_rule.get("bymonthday") is not None
        else set()
    )
    naive_dtstart = plain_dtstart.replace(tzinfo=None)
    naive_rule = None
    for ts in trans:
        if ts <= start_ts:
            continue
        if ts - 86400 > end_ts:
            break
        before_local = datetime.datetime.fromtimestamp(
            ts - 1, tz=datetime.timezone.utc
        ).astimezone(target_tz)
        probe_local = datetime.datetime.fromtimestamp(
            ts, tz=datetime.timezone.utc
        ).astimezone(target_tz)
        before_off = before_local.utcoffset()
        after_off = probe_local.utcoffset()
        if before_off is None or after_off is None or after_off <= before_off:
            continue
        gap_seconds = int((after_off - before_off).total_seconds())
        if not (ts - gap_seconds <= end_ts < ts + gap_seconds):
            continue
        gap_end = probe_local.replace(tzinfo=None)
        gap_start = gap_end - datetime.timedelta(seconds=gap_seconds)
        gap_hours: set[int] = set()
        cursor = gap_start.replace(minute=0, second=0, microsecond=0)
        while cursor < gap_end:
            gap_hours.add(cursor.hour)
            cursor += datetime.timedelta(hours=1)
        if allowed_hours is not None and allowed_hours.isdisjoint(gap_hours):
            continue
        gap_last = gap_end - datetime.timedelta(microseconds=1)
        gap_dates = {
            gap_start.date() + datetime.timedelta(days=offset)
            for offset in range((gap_last.date() - gap_start.date()).days + 1)
        }
        if allowed_months is not None and allowed_months.isdisjoint(
            d.month for d in gap_dates
        ):
            continue
        if allowed_weekdays is not None and allowed_weekdays.isdisjoint(
            d.weekday() for d in gap_dates
        ):
            continue
        if (allowed_monthdays or allowed_nmonthdays) and not any(
            d.day in allowed_monthdays
            or (d.day - calendar.monthrange(d.year, d.month)[1] - 1)
            in allowed_nmonthdays
            for d in gap_dates
        ):
            continue
        if unit_seconds is not None and interval > 0 and not has_subdaily_filters:
            step_td = datetime.timedelta(seconds=interval * unit_seconds)
            delta = gap_start - naive_dtstart
            k = (
                0
                if delta <= datetime.timedelta(0)
                else (delta + step_td - datetime.timedelta(microseconds=1)) // step_td
            )
            first_in_gap = naive_dtstart + k * step_td
            if first_in_gap >= gap_end:
                continue
            plain_until_utc = plain_until.astimezone(datetime.timezone.utc).replace(
                tzinfo=None
            )
            norm_until_naive = plain_until.astimezone(target_tz).replace(tzinfo=None)
            if not dateutil.tz.datetime_exists(first_in_gap.replace(tzinfo=target_tz)):
                pre_in = (first_in_gap - before_off) <= plain_until_utc
                post_in = (first_in_gap - after_off) <= plain_until_utc
                norm_in = first_in_gap <= norm_until_naive
                if pre_in != norm_in or post_in != norm_in:
                    raise ValueError(
                        "Cannot normalize rrule UNTIL across a generated "
                        f"DST gap in timezone {effective_tz!r}"
                    )
            continue
        if freq is not None and freq <= dateutil.rrule.DAILY:
            if naive_rule is None:
                naive_rule = r.replace(dtstart=naive_dtstart, until=None)
            plain_until_utc = plain_until.astimezone(datetime.timezone.utc).replace(
                tzinfo=None
            )
            norm_until_naive = plain_until.astimezone(target_tz).replace(tzinfo=None)
            for occ in naive_rule.between(
                gap_start, gap_end - datetime.timedelta(microseconds=1), inc=True
            ):
                if not dateutil.tz.datetime_exists(occ.replace(tzinfo=target_tz)):
                    pre_in = (occ - before_off) <= plain_until_utc
                    post_in = (occ - after_off) <= plain_until_utc
                    norm_in = occ <= norm_until_naive
                    if pre_in != norm_in or post_in != norm_in:
                        raise ValueError(
                            "Cannot normalize rrule UNTIL across a generated "
                            f"DST gap in timezone {effective_tz!r}"
                        )
        else:
            raise ValueError(
                "Cannot normalize rrule UNTIL across a generated "
                f"DST gap in timezone {effective_tz!r}"
            )


def _normalize_rrule_dtstart(
    r: dateutil.rrule.rrule,
    target_timezone: Optional[str] = None,
) -> dateutil.rrule.rrule:
    """Normalize *r* into *target_timezone* (or UTC for non-IANA dtstarts).

    Preserves exact wall-clock recurrence when the target zone matches the
    source offset, shifts explicit clock filters alongside the bounds, converts
    day-1 MONTHLY rules crossing backward over a month boundary to
    `bymonthday=-1`, and fails closed when selectors cross a date boundary.
    """
    dtstart = _rrule_dt(r)
    if dtstart is None or dtstart.tzinfo is None:
        return r
    source_tz = _find_iana_timezone_name(dtstart.tzinfo, dtstart)
    if source_tz is None and not _is_fixed_offset_timezone(dtstart.tzinfo):
        raise ValueError(
            "Cannot normalize transition-aware non-IANA timezone without an "
            f"IANA name: {dtstart.tzinfo!r}"
        )
    effective_tz = target_timezone or source_tz
    if effective_tz is not None and (
        target_timezone is None or source_tz == target_timezone
    ):
        if (until := _rrule_dt(r, "_until")) is not None and until.tzinfo is not None:
            target_tz = _get_tzinfo(effective_tz)
            plain_until = datetime.datetime(
                until.year,
                until.month,
                until.day,
                until.hour,
                until.minute,
                until.second,
                until.microsecond,
                tzinfo=until.tzinfo,
                fold=until.fold,
            )
            shifted_until = _convert_until_to_target_tz(plain_until, target_tz)
            if shifted_until.replace(tzinfo=None) != plain_until.replace(tzinfo=None):
                plain_dtstart = datetime.datetime(
                    dtstart.year,
                    dtstart.month,
                    dtstart.day,
                    dtstart.hour,
                    dtstart.minute,
                    dtstart.second,
                    dtstart.microsecond,
                    tzinfo=dtstart.tzinfo,
                    fold=dtstart.fold,
                )
                if shifted_until.fold and dateutil.tz.datetime_ambiguous(shifted_until):
                    _raw_bh = getattr(r, "_original_rule", {}).get("byhour")
                    _freq_u = getattr(r, "_freq", None)
                    _sample_mins = {
                        0,
                        15,
                        30,
                        45,
                        plain_dtstart.minute,
                        shifted_until.minute,
                    }
                    _ambig_hours = {
                        h
                        for h in range(24)
                        if any(
                            dateutil.tz.datetime_ambiguous(
                                shifted_until.replace(
                                    hour=h, minute=m, second=0, microsecond=0
                                )
                            )
                            for m in _sample_mins
                        )
                    }
                    _hits_fold_hour = (
                        not _ambig_hours.isdisjoint(
                            {_raw_bh} if isinstance(_raw_bh, int) else set(_raw_bh)
                        )
                        if _raw_bh is not None
                        else (
                            plain_dtstart.hour in _ambig_hours
                            if _freq_u
                            in (
                                dateutil.rrule.YEARLY,
                                dateutil.rrule.MONTHLY,
                                dateutil.rrule.WEEKLY,
                                dateutil.rrule.DAILY,
                            )
                            else True
                        )
                    )
                    if _hits_fold_hour:
                        raise ValueError(
                            "Cannot serialize rrule with an ambiguous repeated-hour "
                            f"UNTIL bound in timezone {effective_tz!r}"
                        )
                if not dateutil.tz.datetime_exists(plain_dtstart):
                    raise ValueError(
                        "Cannot serialize rrule with a nonexistent gap-time "
                        f"DTSTART in timezone {effective_tz!r}"
                    )
                _validate_dst_gap_until_shift(
                    r, plain_dtstart, plain_until, target_tz, effective_tz
                )
                return r.replace(dtstart=plain_dtstart, until=shifted_until)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType] missing type hints
        return r
    if target_timezone is None:
        target_timezone = "UTC"

    target_tz = _get_tzinfo(target_timezone)
    # Convert to plain stdlib datetime so Pendulum-backed DateTime subclasses
    # never drop tzinfo on astimezone() or emit deprecated .replace() warnings.
    plain_dtstart = datetime.datetime(
        dtstart.year,
        dtstart.month,
        dtstart.day,
        dtstart.hour,
        dtstart.minute,
        dtstart.second,
        dtstart.microsecond,
        tzinfo=dtstart.tzinfo,
        fold=dtstart.fold,
    )
    shifted = plain_dtstart.astimezone(target_tz)
    orig: dict[str, Any] = getattr(r, "_original_rule", {})
    has_calendar_selector = any(
        orig.get(k) is not None
        for k in (
            "bymonthday",
            "byweekday",
            "byyearday",
            "byweekno",
            "bymonth",
            "byeaster",
        )
    ) or bool(getattr(r, "_bynweekday", None))
    has_explicit_clock = any(
        orig.get(k) is not None for k in ("byhour", "byminute", "bysecond")
    )
    if (
        _is_constant_offset_timezone(dtstart.tzinfo, dtstart)
        and source_tz != target_timezone
        and not _is_constant_offset_zone_name(target_timezone)
    ):
        if shifted.fold and dateutil.tz.datetime_ambiguous(shifted):
            raise ValueError(
                "Cannot normalize fixed-offset rrule onto an ambiguous "
                f"repeated-hour fold in timezone {target_timezone!r}"
            )
        base_offset = shifted.utcoffset()
        count = getattr(r, "_count", None)
        until_dt = _rrule_dt(r, "_until")
        offset_changes = False
        # Avoid iterating r directly (count limits yielded matches, not scanned
        # candidates). Only empty (count==0) or bare count==1 rules stop immediately.
        if count == 0 or (
            count == 1
            and not has_calendar_selector
            and not has_explicit_clock
            and not getattr(r, "_bysetpos", None)
        ):
            offset_changes = False
        elif until_dt is not None:
            start_utc = plain_dtstart.astimezone(datetime.timezone.utc)
            end_utc = (
                until_dt.astimezone(datetime.timezone.utc)
                if until_dt.tzinfo is not None
                else until_dt.replace(tzinfo=dtstart.tzinfo).astimezone(
                    datetime.timezone.utc
                )
            )
            freq = getattr(r, "_freq", None)
            interval = int(getattr(r, "_interval", 1) or 1)
            try:
                end_source_year = end_utc.astimezone(plain_dtstart.tzinfo).year
            except OverflowError:
                end_source_year = datetime.MAXYEAR
            is_bare_yearly = (
                freq == dateutil.rrule.YEARLY
                and not has_calendar_selector
                and not has_explicit_clock
                and not getattr(r, "_bysetpos", None)
                and (end_source_year - plain_dtstart.year) // interval <= 100
            )
            if end_utc < start_utc:
                offset_changes = False
            elif is_bare_yearly:
                for year in range(plain_dtstart.year, end_source_year + 1, interval):
                    try:
                        occ = plain_dtstart.replace(year=year)
                    except ValueError:
                        continue
                    occ_utc = occ.astimezone(datetime.timezone.utc)
                    if occ_utc > end_utc:
                        break
                    local_occ = occ_utc.astimezone(target_tz)
                    if (
                        local_occ.utcoffset() != base_offset
                        or dateutil.tz.datetime_ambiguous(local_occ)
                    ):
                        offset_changes = True
                        break
            elif (
                freq is not None
                and freq <= dateutil.rrule.DAILY
                and not getattr(r, "_bysetpos", None)
                and not has_explicit_clock
                and (end_utc - start_utc).days <= 366 * 4
            ):
                for occ in r.replace(dtstart=plain_dtstart, until=end_utc):
                    occ_utc = occ.astimezone(datetime.timezone.utc)
                    local_occ = occ_utc.astimezone(target_tz)
                    if (
                        local_occ.utcoffset() != base_offset
                        or dateutil.tz.datetime_ambiguous(local_occ)
                    ):
                        offset_changes = True
                        break
            else:
                trans = getattr(target_tz, "_trans_list_utc", None)
                if trans is None:
                    offset_changes = True
                else:
                    start_ts = start_utc.timestamp()
                    end_ts = end_utc.timestamp()
                    for ts in trans:
                        if start_ts <= ts <= end_ts:
                            probe = datetime.datetime.fromtimestamp(
                                ts, tz=datetime.timezone.utc
                            )
                            if probe.astimezone(target_tz).utcoffset() != base_offset:
                                offset_changes = True
                                break
                    if (
                        not offset_changes
                        and end_utc.astimezone(target_tz).utcoffset() != base_offset
                    ):
                        offset_changes = True
        else:
            freq = getattr(r, "_freq", None)
            interval = int(getattr(r, "_interval", 1) or 1)
            yearly_checked = False
            if (
                freq == dateutil.rrule.YEARLY
                and count is not None
                and 1 <= count <= 100
                and not has_calendar_selector
                and not has_explicit_clock
                and not getattr(r, "_bysetpos", None)
            ):
                seen = checked = 0
                year = plain_dtstart.year
                while seen < count and year <= datetime.MAXYEAR and checked < 500:
                    checked += 1
                    try:
                        occ = plain_dtstart.replace(year=year)
                    except ValueError:
                        year += interval
                        continue
                    occ_utc = occ.astimezone(datetime.timezone.utc)
                    local_occ = occ_utc.astimezone(target_tz)
                    if (
                        local_occ.utcoffset() != base_offset
                        or dateutil.tz.datetime_ambiguous(local_occ)
                    ):
                        offset_changes = True
                        break
                    seen += 1
                    year += interval
                yearly_checked = seen == count
            trans = (
                ()
                if (yearly_checked or offset_changes)
                else getattr(target_tz, "_trans_list_utc", None)
            )
            if not (yearly_checked or offset_changes):
                start_utc = plain_dtstart.astimezone(datetime.timezone.utc)
                start_ts = start_utc.timestamp()
                end_utc: Optional[datetime.datetime] = None
                if (
                    count is not None
                    and count >= 1
                    and not has_calendar_selector
                    and not has_explicit_clock
                    and not getattr(r, "_bysetpos", None)
                ):
                    interval = int(getattr(r, "_interval", 1) or 1)
                    steps = (count - 1) * interval
                    freq = getattr(r, "_freq", None)
                    step_delta: Optional[datetime.timedelta] = None
                    try:
                        if freq == dateutil.rrule.SECONDLY:
                            step_delta = datetime.timedelta(seconds=steps)
                        elif freq == dateutil.rrule.MINUTELY:
                            step_delta = datetime.timedelta(minutes=steps)
                        elif freq == dateutil.rrule.HOURLY:
                            step_delta = datetime.timedelta(hours=steps)
                        elif freq == dateutil.rrule.DAILY:
                            step_delta = datetime.timedelta(days=steps)
                        elif freq == dateutil.rrule.WEEKLY:
                            step_delta = datetime.timedelta(weeks=steps)
                        if step_delta is not None:
                            end_utc = (plain_dtstart + step_delta).astimezone(
                                datetime.timezone.utc
                            )
                    except OverflowError:
                        end_utc = None
                bounded_checked = False
                if (
                    (end_utc is None or trans is None)
                    and count is not None
                    and 1 <= count <= MAX_ITERATIONS
                    and freq is not None
                    and freq <= dateutil.rrule.DAILY
                    and not getattr(r, "_bysetpos", None)
                ):
                    months: tuple[int, ...] = tuple(getattr(r, "_bymonth", ()) or ())
                    monthdays: tuple[int, ...] = tuple(
                        getattr(r, "_bymonthday", ()) or ()
                    )
                    nmonthdays: tuple[int, ...] = tuple(
                        getattr(r, "_bynmonthday", ()) or ()
                    )
                    max_days = (0, 31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
                    if (
                        months
                        and monthdays
                        and not nmonthdays
                        and all(d > max_days[m] for m in months for d in monthdays)
                    ):
                        bounded_checked = True
                    else:
                        try:
                            scan_until = plain_dtstart + datetime.timedelta(
                                days=366 * 4
                            )
                        except OverflowError:
                            scan_until = datetime.datetime.max.replace(
                                tzinfo=plain_dtstart.tzinfo
                            )
                        matched = 0
                        for occ in r.replace(
                            dtstart=plain_dtstart, count=None, until=scan_until
                        ):
                            matched += 1
                            occ_utc = occ.astimezone(datetime.timezone.utc)
                            local_occ = occ_utc.astimezone(target_tz)
                            if (
                                local_occ.utcoffset() != base_offset
                                or dateutil.tz.datetime_ambiguous(local_occ)
                            ):
                                offset_changes = True
                                break
                            if matched == count:
                                break
                        bounded_checked = offset_changes or matched == count
                if bounded_checked:
                    pass
                elif trans is None:
                    offset_changes = True
                elif end_utc is not None:
                    end_ts = end_utc.timestamp()
                    for ts in trans:
                        if start_ts <= ts <= end_ts:
                            probe = datetime.datetime.fromtimestamp(
                                ts, tz=datetime.timezone.utc
                            )
                            if probe.astimezone(target_tz).utcoffset() != base_offset:
                                offset_changes = True
                                break
                    if (
                        not offset_changes
                        and end_utc.astimezone(target_tz).utcoffset() != base_offset
                    ):
                        offset_changes = True
                else:
                    for ts in trans:
                        if ts >= start_ts:
                            probe = datetime.datetime.fromtimestamp(
                                ts, tz=datetime.timezone.utc
                            )
                            if probe.astimezone(target_tz).utcoffset() != base_offset:
                                offset_changes = True
                                break
        if offset_changes:
            if (
                (u := _rrule_dt(r, "_until")) is not None
                and u.tzinfo is not None
                and (su := _convert_until_to_target_tz(u, target_tz)).fold
                and dateutil.tz.datetime_ambiguous(su)
            ):
                raise ValueError(
                    "Cannot serialize EXRULE with an ambiguous repeated-hour "
                    f"UNTIL bound in timezone {target_timezone!r}"
                )
            raise ValueError(
                "Cannot normalize fixed-offset rrule into timezone "
                f"{target_timezone!r} whose UTC offset changes across occurrences"
            )
    offset_seconds = int(
        (
            shifted.replace(tzinfo=None) - plain_dtstart.replace(tzinfo=None)
        ).total_seconds()
    )
    if offset_seconds == 0:
        if (until := _rrule_dt(r, "_until")) is not None and until.tzinfo is not None:
            plain_until = datetime.datetime(
                until.year,
                until.month,
                until.day,
                until.hour,
                until.minute,
                until.second,
                until.microsecond,
                tzinfo=until.tzinfo,
                fold=until.fold,
            )
            shifted_until = _convert_until_to_target_tz(plain_until, target_tz)
            if shifted_until.fold and dateutil.tz.datetime_ambiguous(shifted_until):
                raise ValueError(
                    "Cannot serialize EXRULE with an ambiguous repeated-hour "
                    f"UNTIL bound in timezone {target_timezone!r}"
                )
            if shifted_until.replace(tzinfo=None) != plain_until.replace(tzinfo=None):
                _validate_dst_gap_until_shift(
                    r, shifted, plain_until, target_tz, target_timezone
                )
                return r.replace(dtstart=plain_dtstart, until=shifted_until)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType] missing type hints
        return r
    if shifted.date() != plain_dtstart.date() and has_calendar_selector:
        raise ValueError(
            "Cannot normalize non-IANA rrule with calendar selectors across a "
            "date boundary"
        )

    kwargs: dict[str, Any] = {"dtstart": shifted}
    plain_until_for_gap: Optional[datetime.datetime] = None
    if (until := _rrule_dt(r, "_until")) is not None and until.tzinfo is not None:
        plain_until = datetime.datetime(
            until.year,
            until.month,
            until.day,
            until.hour,
            until.minute,
            until.second,
            until.microsecond,
            tzinfo=until.tzinfo,
            fold=until.fold,
        )
        shifted_until = _convert_until_to_target_tz(plain_until, target_tz)
        if shifted_until.fold and dateutil.tz.datetime_ambiguous(shifted_until):
            raise ValueError(
                "Cannot serialize EXRULE with an ambiguous repeated-hour "
                f"UNTIL bound in timezone {target_timezone!r}"
            )
        kwargs["until"] = shifted_until
        plain_until_for_gap = plain_until

    shifted_filters, clock_crosses_boundary = _shift_rrule_clock_filters(
        r, plain_dtstart, offset_seconds
    )
    has_implicit_calendar_selector = (
        getattr(r, "_freq", None)
        in (dateutil.rrule.MONTHLY, dateutil.rrule.WEEKLY, dateutil.rrule.YEARLY)
        and not has_calendar_selector
    )
    if clock_crosses_boundary and (
        has_calendar_selector or has_implicit_calendar_selector
    ):
        raise ValueError(
            "Cannot normalize non-IANA rrule with calendar selectors when shifted "
            "clock filters cross a date boundary"
        )
    if (
        getattr(r, "_freq", None) in (dateutil.rrule.WEEKLY, dateutil.rrule.YEARLY)
        and not has_calendar_selector
        and has_explicit_clock
        and shifted.date() != plain_dtstart.date()
    ):
        raise ValueError(
            "Cannot normalize non-IANA rrule with implicit calendar selectors "
            "when DTSTART crosses a date boundary"
        )
    kwargs.update(shifted_filters)

    if (
        getattr(r, "_freq", None) == dateutil.rrule.MONTHLY
        and not has_calendar_selector
        and shifted.date() != plain_dtstart.date()
    ):
        has_explicit_clock = any(
            orig.get(k) is not None for k in ("byhour", "byminute", "bysecond")
        )
        if (
            plain_dtstart.day == 1
            and shifted.date() < plain_dtstart.date()
            and not has_explicit_clock
        ):
            day_carry = (shifted.date() - plain_dtstart.date()).days
            if day_carry < -27:
                raise ValueError(
                    "Cannot normalize MONTHLY non-IANA rrule across a multi-day "
                    "boundary exceeding one month"
                )
            kwargs["bymonthday"] = day_carry
        elif has_explicit_clock:
            raise ValueError(
                "Cannot normalize MONTHLY non-IANA rrule across a date "
                "boundary when explicit clock filters are present"
            )
        elif (
            plain_dtstart.day > 28
            or shifted.day > 28
            or shifted.month != plain_dtstart.month
        ):
            raise ValueError(
                "Cannot normalize MONTHLY non-IANA rrule across a date boundary "
                "when implicit day-of-month > 28 changes skipped-month behavior"
            )

    is_feb_29 = (plain_dtstart.month, plain_dtstart.day) == (2, 29) or (
        shifted.month,
        shifted.day,
    ) == (2, 29)
    crosses_feb_mar = {plain_dtstart.month, shifted.month} == {2, 3}
    if (
        getattr(r, "_freq", None) == dateutil.rrule.YEARLY
        and not has_calendar_selector
        and shifted.date() != plain_dtstart.date()
        and (
            is_feb_29
            or crosses_feb_mar
            or (
                2 in (plain_dtstart.month, shifted.month)
                and abs((shifted.date() - plain_dtstart.date()).days) > 1
            )
        )
    ):
        raise ValueError(
            "Cannot normalize YEARLY non-IANA rrule across a February boundary "
            "where leap years change recurrence cadence"
        )

    shifted_rule = r.replace(**kwargs)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType] missing type hints
    if plain_until_for_gap is not None:
        _validate_dst_gap_until_shift(
            shifted_rule, shifted, plain_until_for_gap, target_tz, target_timezone
        )
    return shifted_rule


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


def is_valid_timezone(v: str) -> bool:
    """
    Validate that the provided timezone is a valid IANA timezone.
    """
    if v != "localtime" and v in get_timezones():
        return True

    from prefect._internal.pytz import HAS_PYTZ

    if HAS_PYTZ:
        import pytz
    else:
        from prefect._internal import pytz

    return v in pytz.all_timezones_set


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
        interval (datetime.timedelta): an interval to schedule on
        anchor_date (DateTime, optional): an anchor date to schedule increments against;
            if not provided, the current timestamp will be used
        timezone (str, optional): a valid timezone string
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    interval: datetime.timedelta = Field(gt=datetime.timedelta(0))
    anchor_date: Annotated[DateTime, AfterValidator(default_anchor_date)] = Field(  # pyright: ignore[reportAssignmentType] DateTime is split into two types depending on Python version
        default_factory=lambda: now("UTC"),
        examples=["2020-01-01T00:00:00Z"],
    )
    timezone: Optional[str] = Field(default=None, examples=["America/New_York"])

    @model_validator(mode="after")
    def validate_timezone(self):
        self.timezone = default_timezone(self.timezone, self.model_dump())
        return self

    if TYPE_CHECKING:
        # The model accepts str or datetime values for `anchor_date`
        def __init__(
            self,
            /,
            interval: datetime.timedelta,
            anchor_date: Optional[Union[DateTime, datetime.datetime, str]] = None,
            timezone: Optional[str] = None,
        ) -> None: ...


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

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, v: Optional[str]) -> Optional[str]:
        return default_timezone(v)

    @field_validator("cron")
    @classmethod
    def valid_cron_string(cls, v: str) -> str:
        return validate_cron_string(v)


DEFAULT_ANCHOR_DATE = Date(2020, 1, 1)


def _rrule_dt(
    rrule: dateutil.rrule.rrule, name: str = "_dtstart"
) -> Optional[datetime.datetime]:
    return getattr(rrule, name, None)


def _rrule(
    rruleset: dateutil.rrule.rruleset, name: str = "_rrule"
) -> list[dateutil.rrule.rrule]:
    return getattr(rruleset, name, [])


def _rdates(
    rrule: dateutil.rrule.rruleset, name: str = "_rdate"
) -> list[datetime.datetime]:
    return getattr(rrule, name, [])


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
    timezone: Optional[str] = Field(
        default="UTC", examples=["America/New_York"], validate_default=True
    )

    @field_validator("rrule")
    @classmethod
    def validate_rrule_str(cls, v: str) -> str:
        return validate_rrule_string(v)

    @classmethod
    def from_rrule(
        cls, rrule: Union[dateutil.rrule.rrule, dateutil.rrule.rruleset]
    ) -> "RRuleSchedule":
        if isinstance(rrule, dateutil.rrule.rrule):
            rrule = _normalize_rrule_dtstart(rrule)
            dtstart = _rrule_dt(rrule)
            if dtstart and dtstart.tzinfo is not None:
                timezone = _iana_timezone_name(dtstart.tzinfo, dtstart)
            else:
                timezone = "UTC"
            return RRuleSchedule(rrule=str(rrule), timezone=timezone)
        rrules = [_normalize_rrule_dtstart(rr) for rr in _rrule(rrule)]
        dtstarts = [dts for rr in rrules if (dts := _rrule_dt(rr)) is not None]
        unique_dstarts = set(d.astimezone(ZoneInfo("UTC")) for d in dtstarts)
        unique_tz_names = set(
            _iana_timezone_name(d.tzinfo, d) for d in dtstarts if d.tzinfo is not None
        )

        if (
            len(unique_tz_names) > 1
            and len(unique_dstarts) == 1
            and dtstarts
            and all(
                d.tzinfo is not None and _is_constant_offset_timezone(d.tzinfo, d)
                for d in dtstarts
            )
        ):
            rrules = [
                _normalize_rrule_dtstart(rr, target_timezone="UTC") for rr in rrules
            ]
            dtstarts = [dts for rr in rrules if (dts := _rrule_dt(rr)) is not None]
            unique_dstarts = set(d.astimezone(ZoneInfo("UTC")) for d in dtstarts)
            unique_tz_names = set(
                _iana_timezone_name(d.tzinfo, d)
                for d in dtstarts
                if d.tzinfo is not None
            )

        if len(unique_tz_names) > 1:
            raise ValueError(
                f"rruleset has too many dtstart timezones: {unique_tz_names}"
            )

        if len(unique_dstarts) > 1:
            raise ValueError(f"rruleset has too many dtstarts: {unique_dstarts}")

        if unique_dstarts and unique_tz_names:
            [timezone] = unique_tz_names
        else:
            timezone = "UTC"

        rruleset_string = ""
        if rrules:
            rruleset_string += "\n".join(str(r) for r in rrules)
        shared_dtstart = dtstarts[0] if dtstarts else None
        shared_wall_key = (
            (
                shared_dtstart.year,
                shared_dtstart.month,
                shared_dtstart.day,
                shared_dtstart.hour,
                shared_dtstart.minute,
                shared_dtstart.second,
                shared_dtstart.microsecond,
            )
            if shared_dtstart is not None
            else None
        )
        has_inclusion_rrules = bool(unique_dstarts or unique_tz_names)
        normalized_exrules: list[dateutil.rrule.rrule] = []
        for rr in _rrule(rrule, "_exrule"):
            if getattr(rr, "_count", None) == 0:
                continue
            ex_dt = _rrule_dt(rr)
            ex_until = _rrule_dt(rr, "_until")
            if ex_dt is not None and ex_dt.tzinfo is not None:
                ex_source_tz = _find_iana_timezone_name(ex_dt.tzinfo, ex_dt)
                ex_wall_key = (
                    ex_dt.year,
                    ex_dt.month,
                    ex_dt.day,
                    ex_dt.hour,
                    ex_dt.minute,
                    ex_dt.second,
                    ex_dt.microsecond,
                )
                if (
                    not has_inclusion_rrules
                    and shared_wall_key is None
                    and ex_source_tz is not None
                ):
                    plain_ex_dt = datetime.datetime(
                        ex_dt.year,
                        ex_dt.month,
                        ex_dt.day,
                        ex_dt.hour,
                        ex_dt.minute,
                        ex_dt.second,
                        ex_dt.microsecond,
                        tzinfo=ex_dt.tzinfo,
                        fold=ex_dt.fold,
                    )
                    if not dateutil.tz.datetime_exists(plain_ex_dt):
                        raise ValueError(
                            "Cannot serialize EXRULE with a nonexistent "
                            f"gap-time DTSTART in timezone {ex_source_tz!r}"
                        )
                    if dateutil.tz.datetime_ambiguous(plain_ex_dt):
                        raise ValueError(
                            "Cannot adopt timezone from an EXRULE with an "
                            f"ambiguous repeated-hour DTSTART: {ex_source_tz!r}"
                        )
                    adopted_tz = _get_tzinfo(ex_source_tz)
                    if ex_until is not None and ex_until.tzinfo is not None:
                        _u = _convert_until_to_target_tz(
                            datetime.datetime(
                                ex_until.year,
                                ex_until.month,
                                ex_until.day,
                                ex_until.hour,
                                ex_until.minute,
                                ex_until.second,
                                ex_until.microsecond,
                                tzinfo=ex_until.tzinfo,
                                fold=ex_until.fold,
                            ),
                            adopted_tz,
                        )
                        if _u.fold and dateutil.tz.datetime_ambiguous(_u):
                            raise ValueError(
                                "Cannot serialize EXRULE with an ambiguous "
                                f"repeated-hour UNTIL bound in timezone {ex_source_tz!r}"
                            )
                    ex_spans: list[
                        tuple[Optional[datetime.datetime], Optional[datetime.datetime]]
                    ] = []
                    for _er in _rrule(rrule, "_exrule"):
                        _er_dt = _rrule_dt(_er)
                        if _er_dt is None or _er_dt.tzinfo is None:
                            ex_spans.append((None, None))
                            continue
                        _er_start = datetime.datetime(
                            _er_dt.year,
                            _er_dt.month,
                            _er_dt.day,
                            _er_dt.hour,
                            _er_dt.minute,
                            _er_dt.second,
                            _er_dt.microsecond,
                            tzinfo=_er_dt.tzinfo,
                            fold=_er_dt.fold,
                        ).astimezone(datetime.timezone.utc)
                        _er_orig_start = _er_start
                        _er_ts = _find_nearby_spring_transition(
                            _er_start.timestamp(), _er_dt.tzinfo
                        )
                        if (
                            _er_ts is not None
                            and _er_start.timestamp()
                            < _er_ts
                            <= _er_start.timestamp() + 86400
                        ):
                            _gap = _spring_gap_delta(_er_ts, _er_dt.tzinfo)
                            if _gap is not None:
                                _er_start = _er_start - _gap
                        _er_until = _rrule_dt(_er, "_until")
                        _er_end: Optional[datetime.datetime] = None
                        if _er_until is not None:
                            _er_end = (
                                _er_until.astimezone(datetime.timezone.utc)
                                if _er_until.tzinfo is not None
                                else _er_until.replace(tzinfo=_er_dt.tzinfo).astimezone(
                                    datetime.timezone.utc
                                )
                            )
                        elif (
                            getattr(_er, "_count", None) == 1
                            and not any(
                                getattr(_er, "_original_rule", {}).get(k) is not None
                                for k in (
                                    "bymonthday",
                                    "byweekday",
                                    "byyearday",
                                    "byweekno",
                                    "bymonth",
                                    "byeaster",
                                    "byhour",
                                    "byminute",
                                    "bysecond",
                                )
                            )
                            and not getattr(_er, "_bynweekday", None)
                            and not getattr(_er, "_bysetpos", None)
                        ):
                            _er_end = _er_orig_start
                        ex_spans.append((_er_start, _er_end))
                    for rd in _rrule(rrule, "_rdate"):
                        if isinstance(rd, datetime.datetime) and rd.tzinfo is not None:
                            rd_utc = rd.astimezone(datetime.timezone.utc)
                            if not any(
                                (_s is None or rd_utc >= _s)
                                and (_e is None or rd_utc <= _e)
                                for _s, _e in ex_spans
                            ):
                                continue
                            rd_src = datetime.datetime(
                                rd.year,
                                rd.month,
                                rd.day,
                                rd.hour,
                                rd.minute,
                                rd.second,
                                rd.microsecond,
                                tzinfo=rd.tzinfo,
                                fold=rd.fold,
                            )
                            rd_plain = rd_src.astimezone(adopted_tz)
                            if (
                                not dateutil.tz.datetime_exists(rd_src)
                                or dateutil.tz.datetime_ambiguous(rd_src)
                                or not dateutil.tz.datetime_exists(rd_plain)
                                or dateutil.tz.datetime_ambiguous(rd_plain)
                            ):
                                raise ValueError(
                                    "Cannot adopt timezone from an EXRULE when an "
                                    "RDATE falls on an ambiguous repeated-hour "
                                    f"or DST gap in {ex_source_tz!r}"
                                )
                            if any(
                                _exrule_matches_rdate_via_dst_gap(_er, rd_src, rd_plain)
                                for _er in _rrule(rrule, "_exrule")
                            ):
                                raise ValueError(
                                    "Cannot adopt timezone from an EXRULE when a "
                                    "generated DST gap exclusion changes matching "
                                    f"for an RDATE in {ex_source_tz!r}"
                                )
                    rdate_utcs = {
                        datetime.datetime(
                            rd.year,
                            rd.month,
                            rd.day,
                            rd.hour,
                            rd.minute,
                            rd.second,
                            rd.microsecond,
                            tzinfo=rd.tzinfo,
                            fold=rd.fold,
                        ).astimezone(datetime.timezone.utc)
                        for rd in _rrule(rrule, "_rdate")
                        if isinstance(rd, datetime.datetime) and rd.tzinfo is not None
                    }
                    for exd in _rrule(rrule, "_exdate"):
                        if not isinstance(exd, datetime.datetime) or exd.tzinfo is None:
                            continue
                        exd_src = datetime.datetime(
                            exd.year,
                            exd.month,
                            exd.day,
                            exd.hour,
                            exd.minute,
                            exd.second,
                            exd.microsecond,
                            tzinfo=exd.tzinfo,
                            fold=exd.fold,
                        )
                        if exd_src.astimezone(datetime.timezone.utc) not in rdate_utcs:
                            continue
                        exd_plain = exd_src.astimezone(adopted_tz)
                        if (
                            not dateutil.tz.datetime_exists(exd_src)
                            or dateutil.tz.datetime_ambiguous(exd_src)
                            or not dateutil.tz.datetime_exists(exd_plain)
                            or dateutil.tz.datetime_ambiguous(exd_plain)
                        ):
                            raise ValueError(
                                "Cannot adopt timezone from an EXRULE when an "
                                "EXDATE falls on an ambiguous repeated-hour "
                                f"or DST gap in {ex_source_tz!r}"
                            )
                    timezone = ex_source_tz
                    shared_wall_key = ex_wall_key
                needs_normalization = ex_source_tz is None or (
                    _is_constant_offset_timezone(ex_dt.tzinfo, ex_dt)
                    and (
                        (ex_until is not None and ex_until.tzinfo is not None)
                        or ex_source_tz != timezone
                    )
                )
                if needs_normalization:
                    if not _rrule(rrule):
                        _ex_start_utc = ex_dt.astimezone(datetime.timezone.utc)
                        _ex_orig: dict[str, Any] = getattr(rr, "_original_rule", {})
                        _ex_is_bare = (
                            not any(
                                _ex_orig.get(k) is not None
                                for k in (
                                    "bymonthday",
                                    "byweekday",
                                    "byyearday",
                                    "byweekno",
                                    "bymonth",
                                    "byeaster",
                                    "byhour",
                                    "byminute",
                                    "bysecond",
                                )
                            )
                            and not getattr(rr, "_bynweekday", None)
                            and not getattr(rr, "_bysetpos", None)
                        )
                        _ex_end_utc = (
                            ex_until.astimezone(datetime.timezone.utc)
                            if ex_until is not None and ex_until.tzinfo is not None
                            else (
                                _ex_start_utc
                                if getattr(rr, "_count", None) == 1 and _ex_is_bare
                                else None
                            )
                        )
                        for rd in _rrule(rrule, "_rdate"):
                            if (
                                isinstance(rd, datetime.datetime)
                                and rd.tzinfo is not None
                            ):
                                rd_utc = rd.astimezone(datetime.timezone.utc)
                                if rd_utc < _ex_start_utc or (
                                    _ex_end_utc is not None and rd_utc > _ex_end_utc
                                ):
                                    continue
                                rd_src = datetime.datetime(
                                    rd.year,
                                    rd.month,
                                    rd.day,
                                    rd.hour,
                                    rd.minute,
                                    rd.second,
                                    rd.microsecond,
                                    tzinfo=rd.tzinfo,
                                    fold=rd.fold,
                                )
                                if not dateutil.tz.datetime_exists(
                                    rd_src
                                ) or dateutil.tz.datetime_ambiguous(rd_src):
                                    raise ValueError(
                                        "Cannot normalize EXRULE when an overlapping "
                                        "RDATE falls on an ambiguous repeated-hour "
                                        "or DST gap"
                                    )
                    norm_rr = _normalize_rrule_dtstart(rr, target_timezone=timezone)
                    norm_dt = _rrule_dt(norm_rr)
                    if norm_dt is not None:
                        norm_wall_key = (
                            norm_dt.year,
                            norm_dt.month,
                            norm_dt.day,
                            norm_dt.hour,
                            norm_dt.minute,
                            norm_dt.second,
                            norm_dt.microsecond,
                        )
                        if shared_wall_key is None:
                            shared_wall_key = norm_wall_key
                        elif norm_wall_key != shared_wall_key:
                            raise ValueError(
                                "Cannot normalize fixed-offset EXRULE when its "
                                "DTSTART differs from the rruleset DTSTART"
                            )
                    rr = norm_rr
                elif shared_wall_key is None:
                    if ex_source_tz is None or not _are_equivalent_iana_zones(
                        ex_source_tz, timezone, r=rr
                    ):
                        raise ValueError(
                            "Cannot serialize EXRULE when its timezone differs from "
                            "the rruleset timezone"
                        )
                    shared_wall_key = ex_wall_key
                elif ex_wall_key != shared_wall_key:
                    raise ValueError(
                        "Cannot serialize EXRULE when its DTSTART differs from "
                        "the rruleset DTSTART"
                    )
                elif ex_source_tz is None or not _are_equivalent_iana_zones(
                    ex_source_tz, timezone, r=rr
                ):
                    raise ValueError(
                        "Cannot serialize EXRULE when its timezone differs from "
                        "the rruleset timezone"
                    )
                if (
                    not needs_normalization
                    and ex_until is not None
                    and ex_until.tzinfo is not None
                ):
                    target_tz = _get_tzinfo(timezone)
                    plain_until = datetime.datetime(
                        ex_until.year,
                        ex_until.month,
                        ex_until.day,
                        ex_until.hour,
                        ex_until.minute,
                        ex_until.second,
                        ex_until.microsecond,
                        tzinfo=ex_until.tzinfo,
                        fold=ex_until.fold,
                    )
                    shifted_until = _convert_until_to_target_tz(plain_until, target_tz)
                    if shifted_until.replace(tzinfo=None) != plain_until.replace(
                        tzinfo=None
                    ):
                        if shifted_until.fold and dateutil.tz.datetime_ambiguous(
                            shifted_until
                        ):
                            raise ValueError(
                                "Cannot serialize EXRULE with an ambiguous "
                                f"repeated-hour UNTIL bound in timezone {timezone!r}"
                            )
                        plain_ex_dt = datetime.datetime(
                            ex_dt.year,
                            ex_dt.month,
                            ex_dt.day,
                            ex_dt.hour,
                            ex_dt.minute,
                            ex_dt.second,
                            ex_dt.microsecond,
                            tzinfo=ex_dt.tzinfo,
                            fold=ex_dt.fold,
                        )
                        if not dateutil.tz.datetime_exists(plain_ex_dt):
                            raise ValueError(
                                "Cannot serialize EXRULE with a nonexistent "
                                f"gap-time DTSTART in timezone {timezone!r}"
                            )
                        _validate_dst_gap_until_shift(
                            rr, plain_ex_dt, plain_until, target_tz, timezone
                        )
                        rr = rr.replace(  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType] missing type hints
                            dtstart=plain_ex_dt,
                            until=shifted_until,
                        )
            normalized_exrules.append(rr)
        if normalized_exrules:
            rruleset_string += "\n" if rruleset_string else ""
            rruleset_string += "\n".join(str(r) for r in normalized_exrules).replace(
                "RRULE", "EXRULE"
            )
        if rdates := _rdates(rrule):
            rruleset_string += "\n" if rruleset_string else ""
            rruleset_string += "RDATE:" + ",".join(
                _format_rdate(rd, timezone) for rd in rdates
            )
        if exdates := _rdates(rrule, "_exdate"):
            rruleset_string += "\n" if rruleset_string else ""
            rruleset_string += "EXDATE:" + ",".join(
                _format_rdate(exd, timezone) for exd in exdates
            )
        return RRuleSchedule(rrule=rruleset_string, timezone=timezone)

    def to_rrule(self) -> Union[dateutil.rrule.rrule, dateutil.rrule.rruleset]:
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
            dtstart = _rrule_dt(rrule)
            assert dtstart is not None
            kwargs: dict[str, Any] = dict(dtstart=dtstart.replace(tzinfo=timezone))
            if until := _rrule_dt(rrule, "_until"):
                kwargs.update(
                    until=until.replace(tzinfo=timezone),
                )
            return rrule.replace(**kwargs)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType] missing type hints

        # update rrules
        localized_rrules: list[dateutil.rrule.rrule] = []
        for rr in _rrule(rrule):
            dtstart = _rrule_dt(rr)
            assert dtstart is not None
            kwargs: dict[str, Any] = dict(dtstart=dtstart.replace(tzinfo=timezone))
            if until := _rrule_dt(rr, "_until"):
                kwargs.update(until=until.replace(tzinfo=timezone))
            localized_rrules.append(rr.replace(**kwargs))  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType] missing type hints
        setattr(rrule, "_rrule", localized_rrules)

        # update exrules
        localized_exrules: list[dateutil.rrule.rruleset] = []
        for exr in _rrule(rrule, "_exrule"):
            dtstart = _rrule_dt(exr)
            assert dtstart is not None
            kwargs = dict(dtstart=dtstart.replace(tzinfo=timezone))
            if until := _rrule_dt(exr, "_until"):
                kwargs.update(until=until.replace(tzinfo=timezone))
            localized_exrules.append(exr.replace(**kwargs))  # pyright: ignore[reportArgumentType, reportUnknownArgumentType, reportUnknownMemberType] missing type hints
        setattr(rrule, "_exrule", localized_exrules)

        # update rdates
        localized_rdates: list[datetime.datetime] = []
        for rd in _rdates(rrule):
            localized_rdates.append(_localize_rdate(rd, timezone))
        setattr(rrule, "_rdate", localized_rdates)

        # update exdates
        localized_exdates: list[datetime.datetime] = []
        for exd in _rdates(rrule, "_exdate"):
            localized_exdates.append(_localize_rdate(exd, timezone))
        setattr(rrule, "_exdate", localized_exdates)

        return rrule

    @field_validator("timezone")
    def valid_timezone(cls, v: Optional[str]) -> str:
        """
        Validate that the provided timezone is a valid IANA timezone.
        """
        if v is None:
            return "UTC"

        if is_valid_timezone(v):
            return v

        raise ValueError(f'Invalid timezone: "{v}"')


class NoSchedule(PrefectBaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")


SCHEDULE_TYPES: TypeAlias = Union[
    IntervalSchedule, CronSchedule, RRuleSchedule, NoSchedule
]


def is_schedule_type(obj: Any) -> TypeGuard[SCHEDULE_TYPES]:
    return isinstance(obj, (IntervalSchedule, CronSchedule, RRuleSchedule, NoSchedule))


def construct_schedule(
    interval: Optional[Union[int, float, datetime.timedelta]] = None,
    anchor_date: Optional[Union[datetime.datetime, str]] = None,
    cron: Optional[str] = None,
    rrule: Optional[str] = None,
    timezone: Optional[str] = None,
) -> SCHEDULE_TYPES:
    """
    Construct a schedule from the provided arguments.

    Args:
        interval: An interval on which to schedule runs. Accepts either a number
            or a timedelta object. If a number is given, it will be interpreted as seconds.
        anchor_date: The start date for an interval schedule.
        cron: A cron schedule for runs.
        rrule: An rrule schedule of when to execute runs of this flow.
        timezone: A timezone to use for the schedule. Defaults to UTC.
    """
    num_schedules = sum(1 for entry in (interval, cron, rrule) if entry is not None)
    if num_schedules > 1:
        raise ValueError("Only one of interval, cron, or rrule can be provided.")

    if anchor_date and not interval:
        raise ValueError(
            "An anchor date can only be provided with an interval schedule"
        )

    if timezone and not (interval or cron or rrule):
        raise ValueError(
            "A timezone can only be provided with interval, cron, or rrule"
        )

    schedule = None
    if interval:
        if isinstance(interval, (int, float)):
            interval = datetime.timedelta(seconds=interval)
        # A missing `anchor_date` defaults to now but stays unset, so it isn't
        # sent when a deployment is updated
        schedule = IntervalSchedule(
            interval=interval,
            timezone=timezone,
            **({"anchor_date": anchor_date} if anchor_date else {}),
        )
    elif cron:
        schedule = CronSchedule(cron=cron, timezone=timezone)
    elif rrule:
        schedule = RRuleSchedule(rrule=rrule, timezone=timezone)

    if schedule is None:
        raise ValueError("Either interval, cron, or rrule must be provided")

    return schedule
