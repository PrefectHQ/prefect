import datetime
import time
import warnings
from itertools import combinations
from unittest.mock import patch
from zoneinfo import ZoneInfo, available_timezones

import dateutil.rrule
import dateutil.tz
import pydantic
import pytest
import pytz
from pydantic import TypeAdapter

from prefect._internal import pytz as internal_pytz
from prefect._internal.schemas.validators import normalize_rrule_string
from prefect.client.schemas import schedules as client_schedules
from prefect.client.schemas.actions import (
    DeploymentFlowRunCreate,
    DeploymentScheduleCreate,
)
from prefect.client.schemas.schedules import (
    CronSchedule,
    IntervalSchedule,
    RRuleSchedule,
    _iana_timezone_name,
    construct_schedule,
    is_valid_timezone,
)
from prefect.types import DateTime
from prefect.types._datetime import now


class TestConstructSchedule:
    def test_construct_interval_schedule(self):
        interval = 300  # 5 minutes
        result = construct_schedule(interval=interval)
        assert isinstance(result, IntervalSchedule)
        assert result.interval == datetime.timedelta(seconds=interval)

    def test_construct_cron_schedule(self):
        cron_string = "0 0 * * *"
        result = construct_schedule(cron=cron_string)
        assert isinstance(result, CronSchedule)
        assert result.cron == cron_string

    def test_construct_rrule_schedule(self):
        rrule_string = "FREQ=DAILY;COUNT=2"
        result = construct_schedule(rrule=rrule_string)
        assert isinstance(result, RRuleSchedule)
        assert result.rrule == rrule_string

    @pytest.mark.parametrize(
        "kwargs",
        [
            {**d1, **d2}
            for d1, d2 in combinations(
                [
                    {"interval": 3600},
                    {"cron": "* * * * *"},
                    {"rrule": "FREQ=MINUTELY"},
                ],
                2,
            )
        ],
    )
    def test_multiple_schedules_error(self, kwargs):
        with pytest.raises(
            ValueError, match="Only one of interval, cron, or rrule can be provided."
        ):
            construct_schedule(**kwargs)

    def test_anchor_date_without_interval_error(self):
        with pytest.raises(
            ValueError,
            match="An anchor date can only be provided with an interval schedule",
        ):
            construct_schedule(anchor_date="2023-01-01")

    def test_timezone_without_schedule_error(self):
        with pytest.raises(
            ValueError,
            match="A timezone can only be provided with interval, cron, or rrule",
        ):
            construct_schedule(timezone="UTC")

    def test_no_schedule_error(self):
        with pytest.raises(
            ValueError, match="Either interval, cron, or rrule must be provided"
        ):
            construct_schedule()

    def test_timedelta_interval_schedule(self):
        interval = datetime.timedelta(minutes=5)
        result = construct_schedule(interval=interval)
        assert isinstance(result, IntervalSchedule)
        assert result.interval == interval

    def test_datetime_anchor_date(self):
        anchor = now()
        result = construct_schedule(interval=300, anchor_date=anchor)
        assert result == IntervalSchedule(
            interval=datetime.timedelta(seconds=300), anchor_date=anchor
        )

    def test_string_anchor_date(self):
        anchor = "2023-01-01T00:00:00+00:00"
        result = construct_schedule(interval=300, anchor_date=anchor)
        assert result == IntervalSchedule(
            interval=datetime.timedelta(seconds=300),
            anchor_date=DateTime.fromisoformat(anchor),
        )

    @pytest.mark.parametrize(
        "value",
        [
            "not even almost a boolean",
            "{{ to.be.templated }}",
        ],
    )
    def test_invalid_active_value(self, value: str):
        with pytest.raises(
            ValueError, match="active must be able to be parsed as a boolean"
        ):
            schedule = IntervalSchedule(interval=datetime.timedelta(seconds=300))
            DeploymentScheduleCreate(active=value, schedule=schedule)

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("True", True),
            ("False", False),
            ("true", True),
            ("false", False),
            ("TRUE", True),
            ("FALSE", False),
            ("1", True),
            ("0", False),
        ],
    )
    def test_parsable_active_value(self, value: str, expected: bool):
        schedule = IntervalSchedule(interval=datetime.timedelta(seconds=300))
        assert (
            DeploymentScheduleCreate(active=value, schedule=schedule).active == expected
        )


class TestRRuleNormalizationOnClientWrite:
    """Mirror of `tests/server/schemas/test_actions.py::TestRRuleNormalizationOnWrite`.

    The client SDK constructs `DeploymentScheduleCreate` /
    `DeploymentScheduleUpdate` before sending to the API, so it must
    apply the same `DTSTART` injection. Without this, prefect-client
    users would send bare RRules and the server would silently
    re-normalize them, hiding the contract from anyone reading the
    client code. Keeping client and server in lockstep is the standing
    rule (`src/prefect/client/CLAUDE.md`).
    """

    def test_create_normalizes_bare_minutely(self):
        action = DeploymentScheduleCreate(
            schedule=RRuleSchedule(rrule="FREQ=MINUTELY;INTERVAL=5")
        )
        assert action.schedule.rrule.startswith("DTSTART:")
        assert action.schedule.rrule.endswith("FREQ=MINUTELY;INTERVAL=5")
        # Recent anchor (not the legacy 2020 fallback).
        assert "DTSTART:2020" not in action.schedule.rrule

    def test_create_preserves_anchored_rule(self):
        original = "DTSTART:19970902T090000\nRRULE:FREQ=YEARLY;COUNT=2;BYDAY=TU"
        action = DeploymentScheduleCreate(schedule=RRuleSchedule(rrule=original))
        assert action.schedule.rrule == original

    def test_update_normalizes_bare_secondly(self):
        from prefect.client.schemas.actions import DeploymentScheduleUpdate

        action = DeploymentScheduleUpdate(schedule=RRuleSchedule(rrule="FREQ=SECONDLY"))
        assert action.schedule.rrule.startswith("DTSTART:")
        assert action.schedule.rrule.endswith("FREQ=SECONDLY")

    def test_rrule_schedule_constructed_directly_is_not_normalized(self):
        # The validator must NOT live on RRuleSchedule itself — only on
        # the action schemas. Otherwise every DB read would re-inject
        # DTSTART and cause phase drift on INTERVAL>1 schedules.
        bare = RRuleSchedule(rrule="FREQ=MINUTELY;INTERVAL=5")
        assert bare.rrule == "FREQ=MINUTELY;INTERVAL=5"


class TestDeploymentFlowRunCreate:
    """Test DeploymentFlowRunCreate schema serialization"""

    def test_datetime_parameter_serialization(self):
        """datetime.datetime should be serialized as ISO string"""
        dt = datetime.datetime(2025, 10, 24, 11, 5, 30, 123456)

        flow_run_create = DeploymentFlowRunCreate(parameters={"dt": dt})
        dumped = flow_run_create.model_dump(mode="json")

        # Should be ISO string, not timestamp float
        assert isinstance(dumped["parameters"]["dt"], str)
        assert dumped["parameters"]["dt"] == "2025-10-24T11:05:30.123456"

    def test_date_parameter_serialization(self):
        """datetime.date should be serialized as ISO string"""
        date = datetime.date(2025, 10, 24)

        flow_run_create = DeploymentFlowRunCreate(parameters={"date": date})
        dumped = flow_run_create.model_dump(mode="json")

        # Should be ISO string, not timestamp float
        assert isinstance(dumped["parameters"]["date"], str)
        assert dumped["parameters"]["date"] == "2025-10-24"

    def test_nested_datetime_parameter_serialization(self):
        """Nested datetime objects should also be serialized"""
        dt = datetime.datetime(2025, 10, 24, 11, 5, 30)
        date = datetime.date(2025, 10, 24)

        flow_run_create = DeploymentFlowRunCreate(
            parameters={"config": {"start_time": dt, "end_date": date, "count": 42}}
        )
        dumped = flow_run_create.model_dump(mode="json")

        # Nested datetime should be ISO string
        assert isinstance(dumped["parameters"]["config"]["start_time"], str)
        assert dumped["parameters"]["config"]["start_time"] == "2025-10-24T11:05:30"
        assert isinstance(dumped["parameters"]["config"]["end_date"], str)
        assert dumped["parameters"]["config"]["end_date"] == "2025-10-24"
        # Other values should be unchanged
        assert dumped["parameters"]["config"]["count"] == 42

    def test_list_datetime_parameter_serialization(self):
        """List of datetime objects should be serialized"""
        dates = [
            datetime.date(2025, 10, 24),
            datetime.date(2025, 10, 25),
        ]

        flow_run_create = DeploymentFlowRunCreate(parameters={"dates": dates})
        dumped = flow_run_create.model_dump(mode="json")

        # List items should be ISO strings
        assert isinstance(dumped["parameters"]["dates"], list)
        assert len(dumped["parameters"]["dates"]) == 2
        assert dumped["parameters"]["dates"][0] == "2025-10-24"
        assert dumped["parameters"]["dates"][1] == "2025-10-25"


class TestIanaTimezoneName:
    def test_bare_iana_filename(self):
        """`dateutil` stores a bare IANA name in `_filename` when resolving
        through the `tzdata` package (e.g. on Windows, where there is no
        system zoneinfo directory)."""

        class FakeTzFile(datetime.tzinfo):
            _filename = "America/New_York"

        assert _iana_timezone_name(FakeTzFile()) == "America/New_York"

    def test_zoneinfo_path_filename(self):
        class FakeTzFile(datetime.tzinfo):
            _filename = "/usr/share/zoneinfo/America/New_York"

        assert _iana_timezone_name(FakeTzFile()) == "America/New_York"

    def test_windows_zoneinfo_path_filename(self):
        class FakeTzFile(datetime.tzinfo):
            _filename = "C:\\zoneinfo\\America\\New_York"

        assert _iana_timezone_name(FakeTzFile()) == "America/New_York"

    def test_unknown_filename_falls_back_to_utc(self):
        class FakeTzFile(datetime.tzinfo):
            _filename = "not-a-timezone"

        assert _iana_timezone_name(FakeTzFile()) == "UTC"


class TestRRuleScheduleFromRRule:
    """Verify that from_rrule() preserves IANA timezone names across DST."""

    # dtstart before 2024 spring-forward (Mar 10 02:00 ET)
    _DTSTART_BEFORE_DST = datetime.datetime(2024, 3, 1, 9, 0, 0)

    def _assert_daily_9am_across_dst(
        self, schedule: RRuleSchedule, tz_name: str
    ) -> None:
        """Shared assertions for timezone preservation and DST correctness."""
        assert schedule.timezone == tz_name
        rrule_out = schedule.to_rrule()
        tz = ZoneInfo(tz_name)
        # Generate enough occurrences to span the DST transition
        occurrences = list(rrule_out[:20])
        assert len(occurrences) >= 15
        for dt in occurrences:
            local = dt.astimezone(tz)
            assert local.hour == 9, (
                f"Expected 9 AM {tz_name}, got {local.hour}:00 on {local.date()}"
            )

    @pytest.mark.parametrize(
        "tz_factory,tz_name",
        [
            pytest.param(
                lambda: ZoneInfo("America/New_York"),
                "America/New_York",
                id="zoneinfo",
            ),
            pytest.param(
                lambda: dateutil.tz.gettz("America/New_York"),
                "America/New_York",
                id="dateutil",
            ),
            pytest.param(
                lambda: pytz.timezone("America/New_York"),
                "America/New_York",
                id="pytz",
            ),
        ],
    )
    def test_single_rrule_preserves_iana_timezone(
        self, tz_factory: object, tz_name: str
    ) -> None:
        tz = tz_factory()  # type: ignore[operator]
        rule = dateutil.rrule.rrule(
            freq=dateutil.rrule.DAILY,
            dtstart=self._DTSTART_BEFORE_DST.replace(tzinfo=tz),
        )
        schedule = RRuleSchedule.from_rrule(rule)
        self._assert_daily_9am_across_dst(schedule, tz_name)

    @pytest.mark.parametrize(
        "tz_factory,tz_name",
        [
            pytest.param(
                lambda: ZoneInfo("America/New_York"),
                "America/New_York",
                id="zoneinfo",
            ),
            pytest.param(
                lambda: dateutil.tz.gettz("America/New_York"),
                "America/New_York",
                id="dateutil",
            ),
            pytest.param(
                lambda: pytz.timezone("America/New_York"),
                "America/New_York",
                id="pytz",
            ),
        ],
    )
    def test_rruleset_preserves_iana_timezone(
        self, tz_factory: object, tz_name: str
    ) -> None:
        tz = tz_factory()  # type: ignore[operator]
        rule = dateutil.rrule.rrule(
            freq=dateutil.rrule.DAILY,
            dtstart=self._DTSTART_BEFORE_DST.replace(tzinfo=tz),
        )
        rset = dateutil.rrule.rruleset()
        rset.rrule(rule)
        schedule = RRuleSchedule.from_rrule(rset)
        self._assert_daily_9am_across_dst(schedule, tz_name)

    def test_single_rrule_preserves_pytz_localized_timezone(self) -> None:
        tz = pytz.timezone("America/New_York")
        rule = dateutil.rrule.rrule(
            freq=dateutil.rrule.DAILY,
            dtstart=tz.localize(self._DTSTART_BEFORE_DST),
        )
        schedule = RRuleSchedule.from_rrule(rule)
        self._assert_daily_9am_across_dst(schedule, "America/New_York")

    def test_rruleset_preserves_pytz_localized_timezone(self) -> None:
        tz = pytz.timezone("America/New_York")
        rule = dateutil.rrule.rrule(
            freq=dateutil.rrule.DAILY,
            dtstart=tz.localize(self._DTSTART_BEFORE_DST),
        )
        rset = dateutil.rrule.rruleset()
        rset.rrule(rule)
        schedule = RRuleSchedule.from_rrule(rset)
        self._assert_daily_9am_across_dst(schedule, "America/New_York")

    @pytest.mark.parametrize(
        "tzinfo,expected",
        [
            pytest.param(pytz.timezone("Europe/London"), "Europe/London", id="named"),
            pytest.param(pytz.utc, "UTC", id="utc"),
            pytest.param(pytz.FixedOffset(-300), "UTC", id="fixed-offset"),
        ],
    )
    def test_iana_timezone_name_pytz(
        self, tzinfo: datetime.tzinfo, expected: str
    ) -> None:
        assert _iana_timezone_name(tzinfo) == expected

    def test_single_rrule_preserves_name_bearing_tzinfo(self) -> None:
        """Regression: tzinfo with a public .name attribute (e.g. pendulum)."""

        class _NameTZ(datetime.tzinfo):
            """Minimal tzinfo stub that exposes .name like pendulum zones."""

            name = "America/New_York"

            def utcoffset(self, dt: datetime.datetime | None) -> datetime.timedelta:
                return datetime.timedelta(hours=-5)

            def tzname(self, dt: datetime.datetime | None) -> str:
                return "EST"

            def dst(self, dt: datetime.datetime | None) -> datetime.timedelta:
                return datetime.timedelta(0)

        rule = dateutil.rrule.rrule(
            freq=dateutil.rrule.DAILY,
            dtstart=self._DTSTART_BEFORE_DST.replace(tzinfo=_NameTZ()),
        )
        schedule = RRuleSchedule.from_rrule(rule)
        assert schedule.timezone == "America/New_York"

    def test_rruleset_keeps_rdate_and_exdate_instants_in_another_timezone(
        self,
    ) -> None:
        """Regression: RDATE/EXDATE given in a different timezone than DTSTART."""
        utc = ZoneInfo("UTC")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                freq=dateutil.rrule.DAILY,
                count=3,
                dtstart=self._DTSTART_BEFORE_DST.replace(
                    tzinfo=ZoneInfo("America/New_York")
                ),
            )
        )
        # 9 AM New York on 2024-03-02 and 2024-03-20, given in UTC
        rset.exdate(datetime.datetime(2024, 3, 2, 14, 0, tzinfo=utc))
        rset.rdate(datetime.datetime(2024, 3, 20, 13, 0, tzinfo=utc))

        schedule = RRuleSchedule.from_rrule(rset)

        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(utc) for dt in rset
        ]

    def test_rruleset_with_only_rdates_keeps_their_instants(self) -> None:
        tz = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2024, 3, 20, 9, 0, tzinfo=tz))

        schedule = RRuleSchedule.from_rrule(rset)

        assert list(schedule.to_rrule()) == list(rset)

    @pytest.mark.parametrize("method", ["rdate", "exdate"])
    @pytest.mark.parametrize(
        "timezone, first, second",
        [
            # New York falls back from -04:00 to -05:00
            (
                "America/New_York",
                datetime.datetime(2024, 11, 3, 5, 30, tzinfo=ZoneInfo("UTC")),
                datetime.datetime(2024, 11, 3, 6, 30, tzinfo=ZoneInfo("UTC")),
            ),
            # London falls back from +01:00 to +00:00
            (
                "Europe/London",
                datetime.datetime(2024, 10, 27, 0, 30, tzinfo=ZoneInfo("UTC")),
                datetime.datetime(2024, 10, 27, 1, 30, tzinfo=ZoneInfo("UTC")),
            ),
        ],
    )
    def test_rruleset_keeps_second_occurrence_of_repeated_hour(
        self,
        method: str,
        timezone: str,
        first: datetime.datetime,
        second: datetime.datetime,
    ) -> None:
        """Regression: an RDATE or EXDATE in the second 01:30 of a fall-back day
        must not turn into the first 01:30."""
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                freq=dateutil.rrule.DAILY,
                count=1,
                dtstart=first.astimezone(ZoneInfo(timezone)),
            )
        )
        getattr(rset, method)(second)

        schedule = RRuleSchedule.from_rrule(rset)

        expected = [first, second] if method == "rdate" else [first]
        assert [dt.astimezone(ZoneInfo("UTC")) for dt in schedule.to_rrule()] == (
            expected
        )

    @pytest.mark.parametrize(
        ("tzinfo", "expected_timezone"),
        [
            (datetime.timezone(datetime.timedelta(hours=2)), "Etc/GMT-2"),
            (dateutil.tz.tzoffset(None, 7200), "Etc/GMT-2"),
        ],
        ids=["stdlib-offset", "dateutil-tzoffset"],
    )
    def test_single_rrule_normalizes_non_iana_timezone_to_utc(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tzinfo: datetime.tzinfo,
        expected_timezone: str,
    ):
        monkeypatch.setenv("TZ", "Europe/Berlin")
        if hasattr(time, "tzset"):
            time.tzset()
        try:
            start = datetime.datetime(2026, 1, 5, 9, 0, tzinfo=tzinfo)
            r = dateutil.rrule.rrule(dateutil.rrule.DAILY, dtstart=start, count=2)

            schedule = RRuleSchedule.from_rrule(r)

            assert schedule.timezone == expected_timezone
            assert [
                dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()
            ] == [dt.astimezone(datetime.timezone.utc) for dt in r]
        finally:
            monkeypatch.undo()
            if hasattr(time, "tzset"):
                time.tzset()

    def test_transition_aware_non_iana_timezone_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("TZ", "Europe/London")
        if hasattr(time, "tzset"):
            time.tzset()
        try:
            start = datetime.datetime(2026, 10, 24, 9, 0, tzinfo=dateutil.tz.tzlocal())
            until = datetime.datetime(2026, 10, 25, 8, 30, tzinfo=datetime.timezone.utc)
            r = dateutil.rrule.rrule(dateutil.rrule.DAILY, dtstart=start, until=until)

            if getattr(dateutil.tz.tzlocal(), "_hasdst", False):
                with pytest.raises(ValueError, match="non-IANA timezone"):
                    RRuleSchedule.from_rrule(r)
        finally:
            monkeypatch.undo()
            if hasattr(time, "tzset"):
                time.tzset()

        # Also cover custom transition-aware tzinfo regardless of host TZ.
        class _FakeTransitionTZ(datetime.tzinfo):
            def utcoffset(self, dt: datetime.datetime | None) -> datetime.timedelta:
                if dt is not None and (dt.month, dt.day) < (10, 25):
                    return datetime.timedelta(hours=1)
                return datetime.timedelta(0)

            def dst(self, dt: datetime.datetime | None) -> datetime.timedelta:
                if dt is not None and (dt.month, dt.day) < (10, 25):
                    return datetime.timedelta(hours=1)
                return datetime.timedelta(0)

            def tzname(self, dt: datetime.datetime | None) -> str:
                return "BST" if self.dst(dt) else "GMT"

        r_custom = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 10, 24, 9, 0, tzinfo=_FakeTransitionTZ()),
            until=datetime.datetime(2026, 10, 25, 8, 30, tzinfo=datetime.timezone.utc),
        )
        with pytest.raises(ValueError, match="non-IANA timezone"):
            RRuleSchedule.from_rrule(r_custom)

    def test_rruleset_equivalent_fixed_offset_implementations_canonicalize_consistently(
        self,
    ):
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026,
                    1,
                    5,
                    9,
                    0,
                    tzinfo=datetime.timezone(datetime.timedelta(hours=2)),
                ),
                count=2,
            )
        )
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026,
                    1,
                    5,
                    9,
                    0,
                    tzinfo=pytz.FixedOffset(120),
                ),
                count=2,
            )
        )

        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Etc/GMT-2"

    def test_monthly_implicit_day_over_28_crossing_date_boundary_fails_closed(
        self,
    ):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        r_back = dateutil.rrule.rrule(
            dateutil.rrule.MONTHLY,
            dtstart=datetime.datetime(2026, 1, 29, 0, 30, tzinfo=utc_plus_530),
            count=3,
        )
        with pytest.raises(ValueError, match="day-of-month > 28"):
            RRuleSchedule.from_rrule(r_back)

        minus_330 = datetime.timezone(datetime.timedelta(hours=-3, minutes=-30))
        r_fwd = dateutil.rrule.rrule(
            dateutil.rrule.MONTHLY,
            dtstart=datetime.datetime(2026, 1, 28, 23, 30, tzinfo=minus_330),
            count=3,
        )
        with pytest.raises(ValueError, match="day-of-month > 28"):
            RRuleSchedule.from_rrule(r_fwd)

    def test_monthly_implicit_selector_with_shifted_clock_filter_fails_closed(
        self,
    ):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        r = dateutil.rrule.rrule(
            dateutil.rrule.MONTHLY,
            dtstart=datetime.datetime(2026, 1, 1, 9, 0, tzinfo=utc_plus_530),
            byhour=2,
            count=2,
        )
        with pytest.raises(ValueError, match="calendar selectors"):
            RRuleSchedule.from_rrule(r)

    def test_hourly_implicit_clock_with_calendar_selector_fails_closed(
        self,
    ):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        r = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
            byweekday=dateutil.rrule.TU,
            until=datetime.datetime(2026, 1, 6, 2, 0, tzinfo=utc_plus_530),
        )
        with pytest.raises(ValueError, match="calendar selectors"):
            RRuleSchedule.from_rrule(r)

    def test_day1_monthly_with_explicit_clock_crossing_date_boundary_fails_closed(
        self,
    ):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        for day in (1, 2):
            r = dateutil.rrule.rrule(
                dateutil.rrule.MONTHLY,
                dtstart=datetime.datetime(2026, 1, day, 0, 30, tzinfo=utc_plus_530),
                byhour=9,
                byminute=0,
                until=datetime.datetime(2026, 1, day, 9, 0, tzinfo=utc_plus_530),
            )
            with pytest.raises(ValueError, match="explicit clock filters"):
                RRuleSchedule.from_rrule(r)

    def test_exrule_whole_hour_fixed_offset_preserves_inclusion_anchor(
        self,
    ):
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc
                ),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.SU,
                dtstart=datetime.datetime(
                    2026,
                    1,
                    5,
                    9,
                    0,
                    tzinfo=datetime.timezone(datetime.timedelta(hours=1)),
                ),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="DTSTART differs"):
            RRuleSchedule.from_rrule(rset)

    @pytest.mark.parametrize(
        ("iso_value", "expected_timezone"),
        [
            ("2026-01-05T09:00:00Z", "UTC"),
            ("2026-01-05T09:00:00+02:00", "Etc/GMT-2"),
        ],
        ids=["pydantic-utc", "pydantic-plus-2"],
    )
    def test_pydantic_fixed_offset_tzinfo_accepted(
        self, iso_value: str, expected_timezone: str
    ):
        dt = TypeAdapter(datetime.datetime).validate_python(iso_value)
        r = dateutil.rrule.rrule(dateutil.rrule.DAILY, dtstart=dt, count=2)
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == expected_timezone
        assert [
            occ.astimezone(datetime.timezone.utc) for occ in schedule.to_rrule()
        ] == [occ.astimezone(datetime.timezone.utc) for occ in r]

    def test_fixed_offset_whole_hour_normalizes_utc_until(self):
        minus_2 = datetime.timezone(datetime.timedelta(hours=-2))
        r = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_2),
            until=datetime.datetime(2026, 1, 5, 11, 0, tzinfo=datetime.timezone.utc),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "Etc/GMT+2"
        assert [
            occ.astimezone(datetime.timezone.utc).isoformat()
            for occ in schedule.to_rrule()
        ] == ["2026-01-05T11:00:00+00:00"]

    def test_calendar_selector_with_shifted_clock_filter_crossing_midnight_fails_closed(
        self,
    ):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
            byweekday=dateutil.rrule.TU,
            byhour=2,
            until=datetime.datetime(2026, 1, 6, 2, 0, tzinfo=utc_plus_530),
        )
        with pytest.raises(ValueError, match="calendar selectors"):
            RRuleSchedule.from_rrule(r)

    def test_hourly_interval_with_explicit_byhour_and_subhour_offset_fails_closed(
        self,
    ):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        r = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            interval=5,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
            byhour=9,
            byminute=45,
            until=datetime.datetime(2026, 1, 5, 9, 45, tzinfo=utc_plus_530),
        )
        with pytest.raises(ValueError, match="sub-hour component"):
            RRuleSchedule.from_rrule(r)

    def test_rruleset_normalizes_fixed_offset_to_utc(self):
        tzinfo = datetime.timezone(datetime.timedelta(hours=2))
        start = datetime.datetime(2026, 1, 5, 9, 0, tzinfo=tzinfo)
        rset = dateutil.rrule.rruleset()
        rset.rrule(dateutil.rrule.rrule(dateutil.rrule.DAILY, dtstart=start, count=2))

        schedule = RRuleSchedule.from_rrule(rset)

        assert schedule.timezone == "Etc/GMT-2"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    @pytest.mark.parametrize(
        "offset",
        [
            datetime.timedelta(hours=2),
            datetime.timedelta(hours=5, minutes=30),
        ],
        ids=["whole-hour-offset", "fractional-offset"],
    )
    def test_monthly_rrule_crossing_month_boundary_preserves_occurrences(
        self, offset: datetime.timedelta
    ):
        tzinfo = datetime.timezone(offset)
        start = datetime.datetime(2026, 1, 1, 0, 30, tzinfo=tzinfo)
        r = dateutil.rrule.rrule(dateutil.rrule.MONTHLY, dtstart=start, count=4)

        schedule = RRuleSchedule.from_rrule(r)

        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r
        ]

    def test_rruleset_exrule_fixed_offset_uses_schedule_timezone(self):
        ny_tz = ZoneInfo("America/New_York")
        fixed_est = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny_tz),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=fixed_est),
                count=1,
            )
        )

        schedule = RRuleSchedule.from_rrule(rset)

        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_monthly_ordinal_byweekday_not_rewritten_to_month_end(self):
        tzinfo = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        start = datetime.datetime(2026, 1, 1, 0, 30, tzinfo=tzinfo)
        r = dateutil.rrule.rrule(
            dateutil.rrule.MONTHLY,
            dtstart=start,
            byweekday=dateutil.rrule.MO(1),
            count=4,
        )

        with pytest.raises(ValueError, match="calendar selectors"):
            RRuleSchedule.from_rrule(r)

        whole_hour_start = datetime.datetime(
            2026, 1, 1, 0, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
        )
        r_whole = dateutil.rrule.rrule(
            dateutil.rrule.MONTHLY,
            dtstart=whole_hour_start,
            byweekday=dateutil.rrule.MO(1),
            count=4,
        )
        schedule_whole = RRuleSchedule.from_rrule(r_whole)
        assert [
            dt.astimezone(datetime.timezone.utc) for dt in schedule_whole.to_rrule()
        ] == [dt.astimezone(datetime.timezone.utc) for dt in r_whole]

    def test_rruleset_iana_exrule_preserves_inclusion_anchor(self):
        utc_tz = ZoneInfo("UTC")
        berlin_tz = ZoneInfo("Europe/Berlin")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_tz),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=berlin_tz),
                byweekday=dateutil.rrule.SU,
                count=1,
            )
        )

        with pytest.raises(ValueError, match="timezone differs"):
            RRuleSchedule.from_rrule(rset)

    def test_explicit_clock_filters_shifted_with_bounds(self):
        tzinfo = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        start = datetime.datetime(2026, 1, 5, 9, 0, tzinfo=tzinfo)

        # Single occurrence with UNTIL equal to start
        r_until = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=start,
            byhour=9,
            until=start,
        )
        s_until = RRuleSchedule.from_rrule(r_until)
        assert [dt.astimezone(datetime.timezone.utc) for dt in s_until.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r_until
        ]

        # Multiple BYHOUR values
        r_multi = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=start,
            byhour=(9, 17),
            count=4,
        )
        s_multi = RRuleSchedule.from_rrule(r_multi)
        assert [dt.astimezone(datetime.timezone.utc) for dt in s_multi.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r_multi
        ]

        # HOURLY with explicit BYMINUTE
        hourly_start = datetime.datetime(2026, 1, 5, 9, 15, tzinfo=tzinfo)
        r_hourly = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            dtstart=hourly_start,
            byminute=15,
            count=3,
        )
        s_hourly = RRuleSchedule.from_rrule(r_hourly)
        assert [dt.astimezone(datetime.timezone.utc) for dt in s_hourly.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r_hourly
        ]

    def test_monthly_byeaster_not_rewritten_to_month_end(self):
        tzinfo = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        start = datetime.datetime(2026, 1, 1, 0, 30, tzinfo=tzinfo)
        r = dateutil.rrule.rrule(
            dateutil.rrule.MONTHLY,
            dtstart=start,
            byeaster=0,
            count=2,
        )

        with pytest.raises(ValueError, match="calendar selectors"):
            RRuleSchedule.from_rrule(r)

        whole_hour_start = datetime.datetime(
            2026, 1, 1, 0, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
        )
        r_whole = dateutil.rrule.rrule(
            dateutil.rrule.MONTHLY,
            dtstart=whole_hour_start,
            byeaster=0,
            count=2,
        )
        schedule_whole = RRuleSchedule.from_rrule(r_whole)
        assert [
            dt.astimezone(datetime.timezone.utc) for dt in schedule_whole.to_rrule()
        ] == [dt.astimezone(datetime.timezone.utc) for dt in r_whole]

    def test_interval_rrule_split_carry_fails_closed(self):
        tzinfo = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        hourly_start = datetime.datetime(2026, 1, 5, 9, 0, tzinfo=tzinfo)
        r_hourly = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            interval=2,
            dtstart=hourly_start,
            byminute=(0, 45),
            count=4,
        )
        with pytest.raises(ValueError, match="period boundary"):
            RRuleSchedule.from_rrule(r_hourly)

        # DAILY interval=2 crossing midnight with split day carry
        daily_start = datetime.datetime(2026, 1, 5, 2, 0, tzinfo=tzinfo)
        r_daily = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            interval=2,
            dtstart=daily_start,
            byhour=(2, 10),
            count=4,
        )
        with pytest.raises(ValueError, match="period boundary"):
            RRuleSchedule.from_rrule(r_daily)

        # Non-carrying interval=2 preserves exact UTC instants
        r_same_period = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            interval=2,
            dtstart=hourly_start,
            byminute=(0, 15),
            count=4,
        )
        s_same_period = RRuleSchedule.from_rrule(r_same_period)
        assert [
            dt.astimezone(datetime.timezone.utc) for dt in s_same_period.to_rrule()
        ] == [dt.astimezone(datetime.timezone.utc) for dt in r_same_period]

        # Whole-hour offset uses Etc/GMT* so interval=2 split minutes stay exact
        whole_start = datetime.datetime(
            2026, 1, 5, 9, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
        )
        r_whole = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            interval=2,
            dtstart=whole_start,
            byminute=(0, 45),
            count=4,
        )
        s_whole = RRuleSchedule.from_rrule(r_whole)
        assert [dt.astimezone(datetime.timezone.utc) for dt in s_whole.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r_whole
        ]

    def test_pendulum_datetime_normalization_emits_no_schedules_warning(self):
        tzinfo = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        start = DateTime(2026, 1, 5, 9, 0, tzinfo=tzinfo)
        r = dateutil.rrule.rrule(dateutil.rrule.DAILY, dtstart=start, count=2)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            schedule = RRuleSchedule.from_rrule(r)

        assert not [
            w
            for w in caught
            if issubclass(w.category, DeprecationWarning)
            and w.filename.endswith("schedules.py")
        ]
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r
        ]

    def test_non_iana_unsupported_selector_and_phase_cases_fail_closed(self):
        tzinfo = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

        # WEEKLY BYDAY crossing backward over midnight
        weekly_start = datetime.datetime(2026, 1, 5, 0, 30, tzinfo=tzinfo)
        r_weekly = dateutil.rrule.rrule(
            dateutil.rrule.WEEKLY,
            dtstart=weekly_start,
            byweekday=dateutil.rrule.MO,
            until=weekly_start,
        )
        with pytest.raises(ValueError, match="calendar selectors"):
            RRuleSchedule.from_rrule(r_weekly)

        # Non-Cartesian shifted clock filters
        daily_start = datetime.datetime(2026, 1, 5, 9, 0, tzinfo=tzinfo)
        r_non_cart = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=daily_start,
            byhour=9,
            byminute=(15, 45),
            until=datetime.datetime(2026, 1, 5, 9, 45, tzinfo=tzinfo),
        )
        with pytest.raises(ValueError, match="RFC 5545"):
            RRuleSchedule.from_rrule(r_non_cart)

        # Single clock-filter carry mismatch against DTSTART phase
        phase_start = datetime.datetime(2026, 1, 5, 2, 0, tzinfo=tzinfo)
        r_phase = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            interval=2,
            dtstart=phase_start,
            byhour=10,
            until=datetime.datetime(2026, 1, 5, 10, 0, tzinfo=tzinfo),
        )
        with pytest.raises(ValueError, match="recurrence phase"):
            RRuleSchedule.from_rrule(r_phase)

        # BYSETPOS across shifted day boundary
        bysetpos_start = datetime.datetime(2026, 1, 5, 0, 0, tzinfo=tzinfo)
        r_bysetpos = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=bysetpos_start,
            byhour=(2, 10),
            bysetpos=1,
            count=2,
        )
        with pytest.raises(ValueError, match="BYSETPOS"):
            RRuleSchedule.from_rrule(r_bysetpos)

    def test_rruleset_different_fixed_offsets_same_instant_normalizes_to_utc(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=2,
            )
        )
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 7, 0, tzinfo=datetime.timezone.utc
                ),
                count=2,
            )
        )

        schedule = RRuleSchedule.from_rrule(rset)

        assert schedule.timezone == "UTC"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_rruleset_fractional_exrule_into_dst_zone_fails_closed(self):
        ny_tz = ZoneInfo("America/New_York")
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny_tz),
                bymonth=5,
                byhour=22,
                byminute=30,
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
            )
        )

        with pytest.raises(ValueError, match="UTC offset changes"):
            RRuleSchedule.from_rrule(rset)

    def test_rruleset_fixed_offset_and_zoneinfo_utc_normalize_to_utc(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=2,
            )
        )
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 7, 0, tzinfo=ZoneInfo("UTC")),
                count=2,
            )
        )

        schedule = RRuleSchedule.from_rrule(rset)

        assert schedule.timezone == "UTC"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_rruleset_unbounded_fractional_exrule_into_casablanca_fails_closed(self):
        casablanca_tz = ZoneInfo("Africa/Casablanca")
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=casablanca_tz),
                bymonth=3,
                byhour=4,
                byminute=30,
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
            )
        )

        with pytest.raises(ValueError, match="UTC offset changes"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_whole_hour_fixed_offset_normalizes_utc_until(self):
        minus_2 = datetime.timezone(datetime.timedelta(hours=-2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_2),
                count=5,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_2),
                until=datetime.datetime(
                    2026, 1, 5, 11, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )

        schedule = RRuleSchedule.from_rrule(rset)

        assert schedule.timezone == "Etc/GMT+2"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_monthly_exrule_multi_day_carry_sets_negative_bymonthday(self):
        plus_1345 = datetime.timezone(datetime.timedelta(hours=13, minutes=45))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2025, 12, 30, 22, 45, tzinfo=ZoneInfo("Etc/GMT+12")
                ),
                count=3,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.MONTHLY,
                dtstart=datetime.datetime(2026, 1, 1, 0, 30, tzinfo=plus_1345),
                count=2,
            )
        )

        schedule = RRuleSchedule.from_rrule(rset)

        assert "BYMONTHDAY=-2" in schedule.rrule
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_fractional_exrule_with_bysetpos_count_one_does_not_scan(self):
        ny_tz = ZoneInfo("America/New_York")
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny_tz),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.SECONDLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
                bysetpos=2,
                count=1,
            )
        )

        with pytest.raises(ValueError, match="UTC offset changes"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_whole_hour_until_uses_schedule_timezone(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc
                ),
                count=3,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                until=datetime.datetime(2026, 1, 5, 8, 0, tzinfo=datetime.timezone.utc),
            )
        )

        with pytest.raises(ValueError, match="EXRULE"):
            RRuleSchedule.from_rrule(rset)

    def test_monthly_feb_rollover_to_march_fails_closed(self):
        minus_330 = datetime.timezone(datetime.timedelta(hours=-3, minutes=-30))
        r = dateutil.rrule.rrule(
            dateutil.rrule.MONTHLY,
            dtstart=datetime.datetime(2026, 2, 28, 23, 30, tzinfo=minus_330),
            count=3,
        )

        with pytest.raises(ValueError, match="MONTHLY"):
            RRuleSchedule.from_rrule(r)

    def test_exrule_whole_hour_preserves_lower_bound_when_converting_until(self):
        minus_2 = datetime.timezone(datetime.timedelta(hours=-2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc
                ),
                byhour=10,
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_2),
                until=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_2),
            )
        )

        with pytest.raises(ValueError, match="EXRULE"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_fractional_offset_onto_ambiguous_dst_fold_fails_closed(self):
        ny_tz = ZoneInfo("America/New_York")
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 5, 30, tzinfo=datetime.timezone.utc))
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 11, 1, 9, 0, tzinfo=ny_tz),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 11, 1, 12, 0, tzinfo=utc_plus_530),
                count=1,
            )
        )

        with pytest.raises(ValueError, match="repeated-hour fold"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_fractional_offset_different_dtstart_fails_closed(self):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc
                ),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.SU,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
                count=1,
            )
        )

        with pytest.raises(ValueError, match="DTSTART differs"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_pendulum_anchor_comparison_emits_no_warning(self):
        tz_minus_2 = datetime.timezone(datetime.timedelta(hours=-2))
        start = DateTime(2026, 1, 5, 9, 0, tzinfo=tz_minus_2)
        until = DateTime(2026, 1, 5, 10, 0, tzinfo=tz_minus_2)
        rset = dateutil.rrule.rruleset()
        rset.rrule(dateutil.rrule.rrule(dateutil.rrule.HOURLY, dtstart=start, count=3))
        rset.exrule(
            dateutil.rrule.rrule(dateutil.rrule.HOURLY, dtstart=start, until=until)
        )

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            schedule = RRuleSchedule.from_rrule(rset)

        assert not [
            w
            for w in caught
            if issubclass(w.category, DeprecationWarning)
            and w.filename.endswith("schedules.py")
        ]
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_exrule_count_only_different_fixed_offset_normalizes_to_schedule_tz(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.SU,
                dtstart=datetime.datetime(
                    2026, 1, 5, 7, 0, tzinfo=datetime.timezone.utc
                ),
                count=1,
            )
        )

        schedule = RRuleSchedule.from_rrule(rset)

        assert schedule.timezone == "Etc/GMT-2"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_rdate_only_exrules_with_mismatched_anchors_fail_closed(self):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 5, 5, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 10, 0, tzinfo=utc_plus_530),
                count=1,
            )
        )

        with pytest.raises(ValueError, match="DTSTART differs"):
            RRuleSchedule.from_rrule(rset)

    def test_rruleset_implicit_weekly_cross_midnight_normalizes_to_utc(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                dtstart=datetime.datetime(2026, 1, 5, 0, 30, tzinfo=plus_2),
                count=2,
            )
        )
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                dtstart=datetime.datetime(
                    2026, 1, 4, 22, 30, tzinfo=datetime.timezone.utc
                ),
                count=2,
            )
        )

        schedule = RRuleSchedule.from_rrule(rset)

        assert schedule.timezone == "UTC"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_weekly_implicit_weekday_with_shifted_clock_filter_fails_closed(self):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        r = dateutil.rrule.rrule(
            dateutil.rrule.WEEKLY,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_plus_530),
            byhour=2,
            until=datetime.datetime(2026, 1, 6, 9, 0, tzinfo=utc_plus_530),
        )
        with pytest.raises(ValueError, match="calendar selectors"):
            RRuleSchedule.from_rrule(r)

    def test_exrule_zoneinfo_utc_with_plus_2_inclusion_normalizes(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.SU,
                dtstart=datetime.datetime(2026, 1, 5, 7, 0, tzinfo=ZoneInfo("UTC")),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Etc/GMT-2"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_rruleset_implicit_yearly_cross_midnight_normalizes_to_utc(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2026, 1, 5, 0, 30, tzinfo=plus_2),
                count=2,
            )
        )
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(
                    2026, 1, 4, 22, 30, tzinfo=datetime.timezone.utc
                ),
                count=2,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "UTC"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_exrule_zoneinfo_utc_into_dst_zone_fails_closed(self):
        ny_tz = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny_tz),
                bymonth=5,
                byhour=9,
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 14, 0, tzinfo=ZoneInfo("UTC")),
            )
        )
        with pytest.raises(ValueError, match="UTC offset changes"):
            RRuleSchedule.from_rrule(rset)

    def test_yearly_leap_day_crossing_date_boundary_fails_closed(self):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        r = dateutil.rrule.rrule(
            dateutil.rrule.YEARLY,
            dtstart=datetime.datetime(2028, 2, 29, 0, 30, tzinfo=utc_plus_530),
            count=2,
        )
        with pytest.raises(ValueError, match="February boundary"):
            RRuleSchedule.from_rrule(r)

    def test_exrule_named_zone_mismatched_anchor_fails_closed(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.SU,
                dtstart=datetime.datetime(
                    2026, 1, 5, 7, 0, tzinfo=ZoneInfo("Europe/London")
                ),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="DTSTART differs"):
            RRuleSchedule.from_rrule(rset)

    def test_yearly_march_1_rolling_into_february_fails_closed(self):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        r = dateutil.rrule.rrule(
            dateutil.rrule.YEARLY,
            dtstart=datetime.datetime(2026, 3, 1, 0, 30, tzinfo=utc_plus_530),
            count=3,
        )
        with pytest.raises(ValueError, match="February boundary"):
            RRuleSchedule.from_rrule(r)

    def test_exrule_implicit_weekly_dtstart_reverse_carry_fails_closed(self):
        utc_plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 11, 3, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                dtstart=datetime.datetime(2026, 1, 5, 0, 30, tzinfo=utc_plus_530),
                byhour=9,
                byminute=0,
                count=1,
            )
        )
        with pytest.raises(ValueError, match="DTSTART crosses a date boundary"):
            RRuleSchedule.from_rrule(rset)

    @pytest.mark.parametrize(
        "tz",
        [
            dateutil.tz.tzstr("UTC0"),
            dateutil.tz.tzrange("UTC", 0),
        ],
        ids=["tzstr_utc0", "tzrange_utc"],
    )
    def test_transition_free_dateutil_tzrange_round_trips(self, tz: datetime.tzinfo):
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=tz),
            count=2,
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "UTC"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r
        ]

    def test_yearly_within_february_shift_round_trips(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2026, 2, 15, 0, 30, tzinfo=plus_2),
                count=2,
            )
        )
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(
                    2026, 2, 14, 22, 30, tzinfo=datetime.timezone.utc
                ),
                count=2,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "UTC"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_exrule_matching_wall_clock_different_timezone_fails_closed(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc
                ),
                count=1,
            )
        )
        rset.rdate(datetime.datetime(2026, 1, 5, 7, 0, tzinfo=datetime.timezone.utc))
        with pytest.raises(ValueError, match="DTSTART differs"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_fixed_offset_into_stable_iana_zone_without_until_round_trips(self):
        kolkata = ZoneInfo("Asia/Kolkata")
        plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.SU,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_530),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Asia/Kolkata"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_exrule_finite_count_into_dst_zone_round_trips(self):
        ny_tz = ZoneInfo("America/New_York")
        minus_5 = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny_tz),
                count=3,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_5),
                count=2,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_exrule_constant_offset_zoneinfo_normalizes_until(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=ZoneInfo("Etc/GMT-2")
                ),
                until=datetime.datetime(2026, 1, 5, 8, 0, tzinfo=datetime.timezone.utc),
            )
        )
        rset.rdate(datetime.datetime(2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc))
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Etc/GMT-2"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_same_zone_until_rebuild_emits_no_dateutil_deprecation_warning(self):
        dtstart = DateTime(
            2026,
            1,
            5,
            9,
            0,
            tzinfo=datetime.timezone(datetime.timedelta(hours=2)),
        )
        until = datetime.datetime(2026, 1, 5, 11, 0, tzinfo=datetime.timezone.utc)
        r = dateutil.rrule.rrule(dateutil.rrule.HOURLY, dtstart=dtstart, until=until)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            schedule = RRuleSchedule.from_rrule(r)
        assert [w for w in caught if issubclass(w.category, DeprecationWarning)] == []
        assert schedule.timezone == "Etc/GMT-2"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r
        ]

    def test_exrule_named_zone_matching_wall_clock_different_tz_fails_closed(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=ZoneInfo("Europe/London")
                ),
                count=1,
            )
        )
        rset.rdate(datetime.datetime(2026, 1, 5, 7, 0, tzinfo=datetime.timezone.utc))
        with pytest.raises(ValueError, match="timezone differs"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_large_secondly_count_does_not_overflow_timedelta(self):
        kolkata = ZoneInfo("Asia/Kolkata")
        plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.SECONDLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_530),
                count=200_000_000,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Asia/Kolkata"

    def test_utc_tzfile_without_iana_filename_accepted(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        utc_tzfile = dateutil.tz.gettz("UTC")
        assert utc_tzfile is not None
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=utc_tzfile),
            count=2,
        )
        monkeypatch.setattr(
            "prefect.client.schemas.schedules._find_iana_timezone_name",
            lambda _tz, _dt=None: None,
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "UTC"

    def test_exrule_equivalent_iana_alias_round_trips(self):
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=ZoneInfo("Europe/London")
                ),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=ZoneInfo("Europe/Belfast")
                ),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Europe/London"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_exrule_count_exceeding_datetime_max_in_stable_iana_zone_round_trips(self):
        kolkata = ZoneInfo("Asia/Kolkata")
        plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_530),
                count=100_000_000,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Asia/Kolkata"

    def test_rdate_only_first_exrule_normalized_before_shared_anchor(self):
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 5, 10, 0, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 14, 30, tzinfo=plus_530),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="DTSTART differs"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_yearly_standard_time_only_into_dst_zone_round_trips(self):
        ny_tz = ZoneInfo("America/New_York")
        minus_5 = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny_tz),
                count=3,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_5),
                until=datetime.datetime(
                    2027, 1, 5, 14, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_rdate_only_named_zone_exrule_adopts_exrule_timezone(self):
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc))
        rset.rdate(datetime.datetime(2026, 1, 6, 9, 0, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=ZoneInfo("Europe/London")
                ),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Europe/London"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 6, 9, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_rdate_only_named_zone_exrule_normalizes_until(self):
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.MINUTELY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata")
                ),
                until=datetime.datetime(
                    2026, 1, 5, 10, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Asia/Kolkata"
        assert list(schedule.to_rrule()) == []

    def test_rdate_only_ambiguous_repeated_hour_until_fails_closed(self):
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 5, 45, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.MINUTELY,
                dtstart=datetime.datetime(
                    2026, 11, 1, 0, 0, tzinfo=ZoneInfo("America/New_York")
                ),
                until=datetime.datetime(
                    2026, 11, 1, 6, 30, tzinfo=datetime.timezone.utc
                ),
            )
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour UNTIL"):
            RRuleSchedule.from_rrule(rset)

    def test_rdate_only_subsequent_named_zone_exrule_normalizes_until(self):
        kolkata = ZoneInfo("Asia/Kolkata")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.SU,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.MINUTELY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
                until=datetime.datetime(
                    2026, 1, 5, 10, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Asia/Kolkata"
        assert list(schedule.to_rrule()) == []

    def test_exrule_unchanged_dtstart_normalizes_aware_until(self):
        kolkata = ZoneInfo("Asia/Kolkata")
        plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.SU,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.MINUTELY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_530),
                until=datetime.datetime(
                    2026, 1, 5, 10, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Asia/Kolkata"
        assert list(schedule.to_rrule()) == []

    def test_exrule_utc_and_etc_greenwich_equivalent_round_trips(self):
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=datetime.timezone.utc
                ),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 1, 5, 9, 0, tzinfo=ZoneInfo("Etc/Greenwich")
                ),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "UTC"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 6, 9, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_exrule_count_zero_into_dst_zone_round_trips(self):
        ny_tz = ZoneInfo("America/New_York")
        minus_5 = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny_tz),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_5),
                count=0,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in rset
        ]

    def test_exrule_offset_zero_ambiguous_repeated_hour_until_fails_closed(self):
        ny_tz = ZoneInfo("America/New_York")
        minus_4 = datetime.timezone(datetime.timedelta(hours=-4))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 11, 1, 1, 45, tzinfo=ny_tz),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2026, 11, 1, 1, 45, tzinfo=minus_4),
                until=datetime.datetime(
                    2026, 11, 1, 6, 30, tzinfo=datetime.timezone.utc
                ),
            )
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour UNTIL"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_yearly_count_in_dst_zone_checks_occurrences(self):
        ny_tz = ZoneInfo("America/New_York")
        minus_5 = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny_tz),
                count=3,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_5),
                count=2,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2028, 1, 5, 14, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_fractional_second_fixed_offset_fails_closed(self):
        plus_2_half = datetime.timezone(
            datetime.timedelta(hours=2, microseconds=500_000)
        )
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 5, 7, 0, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_2_half),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="fractional seconds"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_huge_count_timedelta_overflow_is_guarded(self):
        kolkata = ZoneInfo("Asia/Kolkata")
        plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=plus_530),
                count=2_000_000_000,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Asia/Kolkata"
        assert list(schedule.to_rrule()) == []

    def test_exrule_yearly_until_boundary_in_source_year_fails_closed(self):
        istanbul = ZoneInfo("Europe/Istanbul")
        plus_2 = datetime.timezone(datetime.timedelta(hours=2))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2016, 1, 1, 0, 30, tzinfo=istanbul),
                count=1,
            )
        )
        rset.rdate(
            datetime.datetime(2016, 12, 31, 21, 30, tzinfo=datetime.timezone.utc)
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2016, 1, 1, 0, 30, tzinfo=plus_2),
                until=datetime.datetime(
                    2016, 12, 31, 22, 30, tzinfo=datetime.timezone.utc
                ),
            )
        )
        with pytest.raises(ValueError, match="UTC offset changes"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_named_zone_equivalent_over_active_span_round_trips(self):
        berlin = ZoneInfo("Europe/Berlin")
        paris = ZoneInfo("Europe/Paris")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=berlin),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=paris),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Europe/Berlin"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 6, 8, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_exrule_named_gap_time_dtstart_fails_closed(self):
        berlin = ZoneInfo("Europe/Berlin")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 3, 29, 1, 0, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.MINUTELY,
                dtstart=datetime.datetime(2026, 3, 29, 2, 30, tzinfo=berlin),
                until=datetime.datetime(
                    2026, 3, 29, 1, 45, tzinfo=datetime.timezone.utc
                ),
            )
        )
        with pytest.raises(ValueError, match="nonexistent gap-time DTSTART"):
            RRuleSchedule.from_rrule(rset)

    def test_named_zone_inclusion_and_exrule_until_both_normalize(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                until=datetime.datetime(
                    2026, 1, 5, 15, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.HOURLY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                until=datetime.datetime(
                    2026, 1, 5, 15, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert list(schedule.to_rrule()) == []

    def test_named_zone_until_at_datetime_max_clamps_instead_of_overflow(self):
        kolkata = ZoneInfo("Asia/Kolkata")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
            until=datetime.datetime.max.replace(tzinfo=datetime.timezone.utc),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "Asia/Kolkata"
        assert schedule.to_rrule().after(
            datetime.datetime(9999, 12, 30, 9, 0, tzinfo=kolkata)
        ) == datetime.datetime(9999, 12, 31, 9, 0, tzinfo=kolkata)

    def test_named_zone_nonexistent_gap_time_until_fails_closed(self):
        ny = ZoneInfo("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 3, 7, 3, 0, tzinfo=ny),
            until=datetime.datetime(2026, 3, 8, 2, 15, tzinfo=ny),
        )
        with pytest.raises(ValueError, match="nonexistent gap-time UNTIL"):
            RRuleSchedule.from_rrule(r)

    def test_rdate_only_adopting_ambiguous_exrule_zone_fails_closed(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 5, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 11, 1, 1, 30, tzinfo=ny),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour"):
            RRuleSchedule.from_rrule(rset)

    def test_exrule_until_before_dtstart_skips_dst_transition_check(self):
        ny = ZoneInfo("America/New_York")
        minus_5 = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=minus_5),
                until=datetime.datetime(
                    2025, 6, 1, 13, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 5, 14, 0, tzinfo=datetime.timezone.utc),
            datetime.datetime(2026, 1, 6, 14, 0, tzinfo=datetime.timezone.utc),
        ]

    def test_named_zone_until_crossing_generated_dst_gap_fails_closed(self):
        berlin = ZoneInfo("Europe/Berlin")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 3, 28, 2, 30, tzinfo=berlin),
            until=datetime.datetime(2026, 3, 29, 1, 15, tzinfo=datetime.timezone.utc),
        )
        with pytest.raises(ValueError, match="DST gap"):
            RRuleSchedule.from_rrule(r)

    def test_rdate_only_adopting_exrule_zone_with_ambiguous_rdate_fails_closed(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 5, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 10, 31, 1, 30, tzinfo=ny),
                count=2,
            )
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour"):
            RRuleSchedule.from_rrule(rset)

    def test_yearly_until_spanning_unrelated_dst_gap_round_trips(self):
        berlin = ZoneInfo("Europe/Berlin")
        r = dateutil.rrule.rrule(
            dateutil.rrule.YEARLY,
            dtstart=datetime.datetime(2026, 1, 5, 2, 30, tzinfo=berlin),
            until=datetime.datetime(2027, 1, 5, 12, 0, tzinfo=datetime.timezone.utc),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "Europe/Berlin"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            dt.astimezone(datetime.timezone.utc) for dt in r
        ]

    def test_rdate_only_adopting_exrule_zone_ignores_non_overlapping_rdate(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 5, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 11, 1, 5, 30, tzinfo=datetime.timezone.utc)
        ]

    def test_rdate_only_adopting_exrule_zone_checks_all_exrules(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 5, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 1, 30, tzinfo=ny),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 1, 30, tzinfo=ny),
                count=400,
            )
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour"):
            RRuleSchedule.from_rrule(rset)

    def test_secondly_byhour_long_span_does_not_replay_full_history(self):
        ny = ZoneInfo("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.SECONDLY,
            byhour=9,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
            until=datetime.datetime(2028, 1, 5, 15, 0, tzinfo=datetime.timezone.utc),
        )
        with patch.object(
            dateutil.rrule.rrule, "between", wraps=dateutil.rrule.rrule.between
        ) as mock_between:
            schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "America/New_York"
        mock_between.assert_not_called()

    def test_daily_partial_hour_dst_gap_chatham_rejected(self):
        chatham = ZoneInfo("Pacific/Chatham")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 9, 26, 3, 15, tzinfo=chatham),
            until=datetime.datetime(2026, 9, 26, 14, 15, tzinfo=datetime.timezone.utc),
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(r)

    def test_hourly_interval_24_disjoint_from_dst_gap_allowed(self):
        ny = ZoneInfo("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            interval=24,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
            until=datetime.datetime(2026, 3, 10, 14, 0, tzinfo=datetime.timezone.utc),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "America/New_York"
        expected = [dt.astimezone(datetime.timezone.utc) for dt in r]
        actual = [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()]
        assert len(actual) == 65
        assert actual == expected

    def test_hourly_interval_24_hitting_dst_gap_rejected(self):
        ny = ZoneInfo("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            interval=24,
            dtstart=datetime.datetime(2026, 3, 7, 2, 30, tzinfo=ny),
            until=datetime.datetime(2026, 3, 8, 7, 15, tzinfo=datetime.timezone.utc),
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(r)

    def test_minutely_and_secondly_daily_interval_disjoint_from_dst_gap(self):
        ny = ZoneInfo("America/New_York")
        for freq, interval in (
            (dateutil.rrule.MINUTELY, 1440),
            (dateutil.rrule.SECONDLY, 86400),
        ):
            r = dateutil.rrule.rrule(
                freq,
                interval=interval,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                until=datetime.datetime(
                    2026, 3, 10, 14, 0, tzinfo=datetime.timezone.utc
                ),
            )
            schedule = RRuleSchedule.from_rrule(r)
            assert schedule.timezone == "America/New_York"
            assert len(list(schedule.to_rrule())) == 65

    def test_daily_until_datetime_max_negative_offset_clamped(self):
        tz = ZoneInfo("Etc/GMT+5")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(9999, 12, 30, 9, 0, tzinfo=tz),
            until=datetime.datetime.max.replace(tzinfo=tz),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "Etc/GMT+5"
        actual = [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()]
        assert actual == [
            datetime.datetime(9999, 12, 30, 14, 0, tzinfo=datetime.timezone.utc),
            datetime.datetime(9999, 12, 31, 14, 0, tzinfo=datetime.timezone.utc),
        ]

    def test_hourly_byhour_byday_weekday_disjoint_from_sunday_gap_allowed(self):
        ny = ZoneInfo("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            byhour=2,
            byweekday=(
                dateutil.rrule.MO,
                dateutil.rrule.TU,
                dateutil.rrule.WE,
                dateutil.rrule.TH,
                dateutil.rrule.FR,
            ),
            dtstart=datetime.datetime(2026, 1, 5, 2, 0, tzinfo=ny),
            until=datetime.datetime(2026, 3, 10, 23, 59, tzinfo=datetime.timezone.utc),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "America/New_York"
        expected = [dt.astimezone(datetime.timezone.utc) for dt in r]
        actual = [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()]
        assert len(actual) == 47
        assert actual == expected

    def test_daily_0230_with_december_until_preserves_roundtrip(self):
        ny = dateutil.tz.gettz("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 1, 5, 2, 30, tzinfo=ny),
            until=datetime.datetime(2026, 12, 31, 9, 0, tzinfo=datetime.timezone.utc),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "America/New_York"
        expected = [dt.astimezone(datetime.timezone.utc) for dt in r]
        actual = [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()]
        assert actual == expected

    def test_from_rrule_normalization_preserves_zoneinfo_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        kolkata = ZoneInfo("Asia/Kolkata")
        monkeypatch.setattr(dateutil.tz, "gettz", lambda name: None)
        r = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=kolkata),
            until=datetime.datetime(2026, 1, 5, 10, 0, tzinfo=kolkata),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "Asia/Kolkata"
        expected = [dt.astimezone(datetime.timezone.utc) for dt in r]
        actual = [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()]
        assert actual == expected

    def test_daily_dst_gap_cutoff_preceding_utc_transition_rejected(self):
        ny = dateutil.tz.gettz("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 3, 7, 2, 30, tzinfo=ny),
            until=datetime.datetime(2026, 3, 8, 6, 45, tzinfo=datetime.timezone.utc),
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(r)

    def test_filtered_count_exrule_bounded_before_future_dst_transition(self):
        ny = ZoneInfo("America/New_York")
        fixed_est = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.MO,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=fixed_est),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 6, 14, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_named_exrule_pre_transition_dst_gap_cutoff_rejected(self):
        ny = dateutil.tz.gettz("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 3, 7, 2, 30, tzinfo=ny),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 3, 7, 2, 30, tzinfo=ny),
                until=datetime.datetime(
                    2026, 3, 8, 6, 45, tzinfo=datetime.timezone.utc
                ),
            )
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_zoneinfo_fallback_generated_dst_gap_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        berlin = ZoneInfo("Europe/Berlin")
        monkeypatch.setattr(dateutil.tz, "gettz", lambda name: None)
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 3, 28, 2, 30, tzinfo=berlin),
            until=datetime.datetime(2026, 3, 29, 1, 15, tzinfo=datetime.timezone.utc),
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(r)

    def test_same_zone_repeated_hour_until_fold_1_preserved(self):
        ny = ZoneInfo("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.HOURLY,
            dtstart=datetime.datetime(2026, 11, 1, 0, 0, tzinfo=ny),
            until=datetime.datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "America/New_York"
        expected = [dt.astimezone(datetime.timezone.utc) for dt in r]
        actual = [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()]
        assert actual == expected

    def test_impossible_bymonth_bymonthday_count_exrule_does_not_scan_horizon(self):
        ny = ZoneInfo("America/New_York")
        fixed_est = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                bymonth=2,
                bymonthday=30,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=fixed_est),
                count=1,
            )
        )
        with patch.object(
            dateutil.rrule.rrule, "_iter", side_effect=AssertionError("should not scan")
        ):
            schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"

    def test_yearly_filtered_exrule_with_until_checks_actual_dates(self):
        ny = ZoneInfo("America/New_York")
        fixed_est = datetime.timezone(datetime.timedelta(hours=-5))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                until=datetime.datetime(
                    2026, 1, 6, 15, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                bymonth=1,
                bymonthday=5,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=fixed_est),
                until=datetime.datetime(
                    2027, 1, 5, 14, 0, tzinfo=datetime.timezone.utc
                ),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 6, 14, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_zoneinfo_fallback_etc_gmt_max_until_does_not_overflow(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        tz = ZoneInfo("Etc/GMT+5")
        monkeypatch.setattr(dateutil.tz, "gettz", lambda name: None)
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(9999, 12, 30, 9, 0, tzinfo=tz),
            until=datetime.datetime.max.replace(tzinfo=datetime.timezone.utc),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "Etc/GMT+5"
        actual = [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()]
        assert actual == [
            datetime.datetime(9999, 12, 30, 14, 0, tzinfo=datetime.timezone.utc),
            datetime.datetime(9999, 12, 31, 14, 0, tzinfo=datetime.timezone.utc),
        ]

    def test_rdate_only_source_zone_ambiguity_blocks_exrule_zone_adoption(self):
        ny = ZoneInfo("America/New_York")
        berlin = ZoneInfo("Europe/Berlin")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 11, 1, 6, 30, tzinfo=berlin),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour"):
            RRuleSchedule.from_rrule(rset)

    def test_ambiguous_occurrence_fixed_offset_exrule_rejected(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                byhour=1,
                dtstart=datetime.datetime(2026, 10, 31, 12, 30, tzinfo=ny),
                count=1,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                byhour=5,
                dtstart=datetime.datetime(
                    2026, 10, 31, 16, 30, tzinfo=datetime.timezone.utc
                ),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="UTC offset changes"):
            RRuleSchedule.from_rrule(rset)

    def test_finite_count_exrule_zoneinfo_fallback_allowed(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        ny = ZoneInfo("America/New_York")
        fixed_est = datetime.timezone(datetime.timedelta(hours=-5))
        monkeypatch.setattr(dateutil.tz, "gettz", lambda name: None)
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=ny),
                count=3,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=fixed_est),
                count=2,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 7, 14, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_fixed_offset_exrule_until_dst_gap_rejected(self):
        berlin = dateutil.tz.gettz("Europe/Berlin")
        plus_one = datetime.timezone(datetime.timedelta(hours=1))
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 3, 28, 2, 30, tzinfo=berlin),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 3, 28, 2, 30, tzinfo=plus_one),
                until=datetime.datetime(
                    2026, 3, 29, 1, 15, tzinfo=datetime.timezone.utc
                ),
            )
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_bare_yearly_exrule_ambiguous_occurrence_rejected(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                byhour=1,
                dtstart=datetime.datetime(2025, 11, 1, 1, 30, tzinfo=ny),
                until=datetime.datetime(2026, 11, 1, 1, 30, tzinfo=ny),
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(
                    2025, 11, 1, 5, 30, tzinfo=datetime.timezone.utc
                ),
                count=2,
            )
        )
        with pytest.raises(ValueError, match="UTC offset changes"):
            RRuleSchedule.from_rrule(rset)

    def test_filtered_count_named_zone_exrule_berlin_paris_allowed(self):
        berlin = ZoneInfo("Europe/Berlin")
        paris = ZoneInfo("Europe/Paris")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=berlin),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.WEEKLY,
                byweekday=dateutil.rrule.MO,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=paris),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Europe/Berlin"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 6, 8, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_zoneinfo_fallback_timezone_aliases_london_belfast_allowed(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        london = ZoneInfo("Europe/London")
        belfast = ZoneInfo("Europe/Belfast")
        monkeypatch.setattr(dateutil.tz, "gettz", lambda name: None)
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=london),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 1, 5, 9, 0, tzinfo=belfast),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Europe/London"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 1, 6, 9, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_nonzero_exrule_clock_shift_dst_gap_rejected(self):
        ny = dateutil.tz.gettz("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                byhour=2,
                byminute=30,
                dtstart=datetime.datetime(2026, 3, 7, 2, 30, tzinfo=ny),
                until=datetime.datetime(2026, 3, 8, 3, 0, tzinfo=ny),
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(
                    2026, 3, 7, 7, 30, tzinfo=datetime.timezone.utc
                ),
                until=datetime.datetime(
                    2026, 3, 8, 7, 15, tzinfo=datetime.timezone.utc
                ),
            )
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_rdate_only_source_ambiguity_blocks_unnamed_offset_exrule(self):
        ny = ZoneInfo("America/New_York")
        plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 11, 1, 11, 0, tzinfo=plus_530),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour"):
            RRuleSchedule.from_rrule(rset)

    def test_daily_0900_with_ambiguous_utc_until_allowed(self):
        ny = ZoneInfo("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 10, 31, 9, 0, tzinfo=ny),
            until=datetime.datetime(2026, 11, 1, 6, 30, tzinfo=datetime.timezone.utc),
        )
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 10, 31, 13, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_filtered_count_one_exrule_does_not_end_at_dtstart(self):
        ny = ZoneInfo("America/New_York")
        plus_530 = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                byhour=11,
                dtstart=datetime.datetime(2026, 10, 31, 12, 0, tzinfo=plus_530),
                count=1,
            )
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour"):
            RRuleSchedule.from_rrule(rset)

    def test_named_zone_exrule_checks_generated_dates_not_anchor(self):
        denver = ZoneInfo("America/Denver")
        phoenix = ZoneInfo("America/Phoenix")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                bymonth=12,
                bymonthday=(1, 2),
                dtstart=datetime.datetime(2026, 7, 1, 9, 0, tzinfo=denver),
                count=2,
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                bymonth=12,
                bymonthday=1,
                dtstart=datetime.datetime(2026, 7, 1, 9, 0, tzinfo=phoenix),
                count=1,
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/Denver"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            datetime.datetime(2026, 12, 2, 16, 0, tzinfo=datetime.timezone.utc)
        ]

    def test_rdate_only_adopting_exrule_zone_rejects_gap_exclusion_mismatch(self):
        az = dateutil.tz.gettz("Atlantic/Azores")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 3, 29, 0, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                count=2,
                dtstart=datetime.datetime(2026, 3, 28, 0, 30, tzinfo=az),
            )
        )
        assert list(rset) == []
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_rdate_only_adopting_exrule_zone_allows_non_gap_rdate_near_transition(self):
        az = dateutil.tz.gettz("Atlantic/Azores")
        target = datetime.datetime(2026, 3, 30, 0, 30, tzinfo=datetime.timezone.utc)
        rset = dateutil.rrule.rruleset()
        rset.rdate(target)
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                count=2,
                dtstart=datetime.datetime(2026, 3, 28, 0, 30, tzinfo=az),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Atlantic/Azores"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            target
        ]

    def test_rdate_only_gap_exclusion_before_dtstart_utc_instant_rejected(self):
        az = dateutil.tz.gettz("Atlantic/Azores")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 3, 29, 0, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                byhour=0,
                byminute=30,
                count=1,
                dtstart=datetime.datetime(2026, 3, 28, 23, 45, tzinfo=az),
            )
        )
        assert list(rset) == []
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_rdate_only_unbounded_secondly_exrule_gap_check_is_bounded(self):
        az = dateutil.tz.gettz("Atlantic/Azores")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 3, 29, 0, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.SECONDLY,
                dtstart=datetime.datetime(2000, 1, 1, 0, 0, tzinfo=az),
            )
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_rdate_only_unbounded_secondly_interval_phase_miss_allowed(self):
        az = dateutil.tz.gettz("Atlantic/Azores")
        target = datetime.datetime(2026, 3, 29, 0, 30, tzinfo=datetime.timezone.utc)
        rset = dateutil.rrule.rruleset()
        rset.rdate(target)
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.SECONDLY,
                interval=2,
                dtstart=datetime.datetime(2000, 1, 1, 0, 0, 1, tzinfo=az),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Atlantic/Azores"
        assert "RDATE:20260328T233000Z" in schedule.rrule

    def test_rdate_only_count_one_gap_span_keeps_original_upper_bound(self):
        ny = ZoneInfo("America/New_York")
        chi = ZoneInfo("America/Chicago")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 3, 8, 2, 30, tzinfo=ny, fold=1))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                dtstart=datetime.datetime(2026, 3, 8, 0, 30, tzinfo=chi),
                count=1,
            )
        )
        assert len(list(rset)) == 1
        with pytest.raises(ValueError, match="DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_rdate_only_finite_secondly_count_past_horizon_allowed(self):
        az = ZoneInfo("Atlantic/Azores")
        target = datetime.datetime(2026, 3, 29, 1, 30, tzinfo=datetime.timezone.utc)
        rset = dateutil.rrule.rruleset()
        rset.rdate(target)
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.SECONDLY,
                count=5000,
                dtstart=datetime.datetime(2000, 1, 1, 0, 0, tzinfo=az),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Atlantic/Azores"

    def test_rdate_only_prefect_datetime_exrule_anchor_emits_no_warning(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 1, 5, 14, 0, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                count=2,
                dtstart=DateTime(2026, 1, 5, 9, 0, tzinfo=ny),
            )
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]

    def test_rdate_only_adopting_exrule_zone_rejects_gap_exdate_mismatch(self):
        az = dateutil.tz.gettz("Atlantic/Azores")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 3, 29, 0, 30, tzinfo=datetime.timezone.utc))
        rset.exdate(datetime.datetime(2026, 3, 29, 0, 30, tzinfo=az))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                count=1,
                dtstart=datetime.datetime(2026, 1, 5, 0, 30, tzinfo=az),
            )
        )
        assert list(rset) == []
        with pytest.raises(ValueError, match="EXDATE.*DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_rdate_only_zoneinfo_non_equal_gap_occurrence_allowed(self):
        az = ZoneInfo("Atlantic/Azores")
        target = datetime.datetime(2026, 3, 29, 1, 30, tzinfo=datetime.timezone.utc)
        rset = dateutil.rrule.rruleset()
        rset.rdate(target)
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                count=2,
                dtstart=datetime.datetime(2026, 3, 28, 0, 30, tzinfo=az),
            )
        )
        assert [dt.astimezone(datetime.timezone.utc) for dt in rset] == [target]
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Atlantic/Azores"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            target
        ]

    def test_rdate_only_unbounded_yearly_exrule_non_matching_date_allowed(self):
        az = dateutil.tz.gettz("Atlantic/Azores")
        target = datetime.datetime(2026, 3, 29, 0, 30, tzinfo=datetime.timezone.utc)
        rset = dateutil.rrule.rruleset()
        rset.rdate(target)
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                dtstart=datetime.datetime(2015, 1, 5, 0, 30, tzinfo=az),
            )
        )
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "Atlantic/Azores"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == [
            target
        ]

    def test_rdate_only_yearly_bymonthday_suppresses_implicit_month_check(self):
        az = dateutil.tz.gettz("Atlantic/Azores")
        rset = dateutil.rrule.rruleset()
        rset.rdate(datetime.datetime(2026, 3, 29, 0, 30, tzinfo=datetime.timezone.utc))
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.YEARLY,
                bymonthday=29,
                dtstart=datetime.datetime(2015, 1, 5, 0, 30, tzinfo=az),
            )
        )
        with pytest.raises(ValueError, match="generated DST gap"):
            RRuleSchedule.from_rrule(rset)

    def test_daily_gap_occurrence_preserving_cutoff_membership_allowed(self):
        ny = dateutil.tz.gettz("America/New_York")
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 3, 7, 2, 30, tzinfo=ny),
            until=datetime.datetime(2026, 3, 8, 7, 45, tzinfo=datetime.timezone.utc),
        )
        orig_occs = [dt.astimezone(datetime.timezone.utc) for dt in r]
        schedule = RRuleSchedule.from_rrule(r)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == (
            orig_occs
        )

    def test_antarctica_troll_two_hour_fallback_until_rejected(self):
        troll = ZoneInfo("Antarctica/Troll")
        plus_3 = datetime.timezone(datetime.timedelta(hours=3))
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 10, 24, 2, 30, tzinfo=troll),
            until=datetime.datetime(2026, 10, 25, 4, 15, tzinfo=plus_3),
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour"):
            RRuleSchedule.from_rrule(r)

    def test_lord_howe_partial_hour_fallback_until_rejected(self):
        lh = ZoneInfo("Australia/Lord_Howe")
        plus_11 = datetime.timezone(datetime.timedelta(hours=11))
        r = dateutil.rrule.rrule(
            dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 4, 4, 1, 45, tzinfo=lh),
            until=datetime.datetime(2026, 4, 5, 2, 5, tzinfo=plus_11),
        )
        with pytest.raises(ValueError, match="ambiguous repeated-hour"):
            RRuleSchedule.from_rrule(r)

    def test_empty_count_zero_exrule_skips_shared_anchor_check(self):
        ny = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                byhour=9,
                byminute=0,
                bysecond=0,
                count=2,
                dtstart=datetime.datetime(2026, 1, 5, 8, 0, tzinfo=ny),
            )
        )
        rset.exrule(
            dateutil.rrule.rrule(
                dateutil.rrule.DAILY,
                count=0,
                dtstart=datetime.datetime(2026, 1, 5, 8, 30, tzinfo=ny),
            )
        )
        expected = [dt.astimezone(datetime.timezone.utc) for dt in rset]
        schedule = RRuleSchedule.from_rrule(rset)
        assert schedule.timezone == "America/New_York"
        assert [dt.astimezone(datetime.timezone.utc) for dt in schedule.to_rrule()] == (
            expected
        )


class TestIsValidTimezone:
    @pytest.mark.skipif(
        "America/Coyhaique" not in available_timezones(),
        reason="Platform tzdata does not include America/Coyhaique",
    )
    def test_accepts_iana_timezone_added_after_pytz_2023_3(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(internal_pytz, "HAS_PYTZ", False)

        assert "America/Coyhaique" not in internal_pytz.all_timezones_set
        assert is_valid_timezone("America/Coyhaique") is True

        schedule = RRuleSchedule(rrule="FREQ=DAILY", timezone="America/Coyhaique")
        assert schedule.timezone == "America/Coyhaique"

        tz = ZoneInfo("America/Coyhaique")
        rule = dateutil.rrule.rrule(
            freq=dateutil.rrule.DAILY,
            dtstart=datetime.datetime(2026, 1, 1, 9, 0, tzinfo=tz),
        )
        assert RRuleSchedule.from_rrule(rule).timezone == "America/Coyhaique"

    def test_accepts_zoneinfo_timezone_absent_from_pytz_snapshot(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(internal_pytz, "HAS_PYTZ", False)
        monkeypatch.setattr(
            client_schedules,
            "get_timezones",
            lambda: ("America/Coyhaique", "UTC"),
        )

        assert is_valid_timezone("America/Coyhaique") is True
        assert (
            RRuleSchedule(rrule="FREQ=DAILY", timezone="America/Coyhaique").timezone
            == "America/Coyhaique"
        )

    @pytest.mark.parametrize(
        "timezone",
        [
            "",
            "UTC+2",
            "Not/A_Zone",
            "localtime",
            "posix/America/New_York",
            "right/UTC",
            "/UTC",
            "../etc/passwd",
        ],
    )
    def test_rejects_invalid_and_non_canonical_timezones(self, timezone: str):
        assert is_valid_timezone(timezone) is False
        with pytest.raises(pydantic.ValidationError, match="Invalid timezone"):
            RRuleSchedule(rrule="FREQ=DAILY", timezone=timezone)

    @pytest.mark.parametrize("has_pytz", [True, False])
    def test_falls_back_to_pytz_when_zoneinfo_has_no_tzdata(
        self, monkeypatch: pytest.MonkeyPatch, has_pytz: bool
    ):
        monkeypatch.setattr(client_schedules, "get_timezones", lambda: ())
        monkeypatch.setattr(internal_pytz, "HAS_PYTZ", has_pytz)

        assert is_valid_timezone("America/New_York") is True
        assert is_valid_timezone("Not/A_Zone") is False
        assert is_valid_timezone("localtime") is False

    def test_accepts_pytz_timezone_when_local_zoneinfo_lacks_it(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(client_schedules, "get_timezones", lambda: ("UTC",))
        monkeypatch.setattr(internal_pytz, "HAS_PYTZ", True)

        assert is_valid_timezone("America/New_York") is True
        assert (
            RRuleSchedule(rrule="FREQ=DAILY", timezone="America/New_York").timezone
            == "America/New_York"
        )

    def test_rrule_falls_back_to_zoneinfo_when_dateutil_gettz_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(dateutil.tz, "gettz", lambda _: None)

        utc = ZoneInfo("UTC")
        tz = ZoneInfo("America/New_York")
        rset = dateutil.rrule.rruleset()
        rset.rrule(
            dateutil.rrule.rrule(
                freq=dateutil.rrule.DAILY,
                count=2,
                dtstart=datetime.datetime(2026, 1, 1, 9, 0, tzinfo=tz),
            )
        )
        rset.rdate(datetime.datetime(2026, 1, 5, 14, 0, tzinfo=utc))

        schedule = RRuleSchedule.from_rrule(rset)
        materialized = schedule.to_rrule()
        occurrences = list(materialized)

        assert all(dt.tzinfo == tz for dt in occurrences)
        assert [dt.astimezone(utc) for dt in occurrences] == [
            dt.astimezone(utc) for dt in rset
        ]

    def test_normalize_rrule_string_falls_back_to_zoneinfo_when_dateutil_gettz_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(dateutil.tz, "gettz", lambda _: None)

        now_utc = datetime.datetime(2026, 1, 1, 14, 0, tzinfo=ZoneInfo("UTC"))
        normalized = normalize_rrule_string(
            "FREQ=MINUTELY;INTERVAL=1",
            timezone="America/New_York",
            now=now_utc,
        )
        # 14:00 UTC is 09:00 EST in America/New_York, not 14:00 UTC
        assert normalized.startswith("DTSTART:20260101T090000\n")
