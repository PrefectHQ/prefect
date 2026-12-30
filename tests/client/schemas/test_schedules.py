import datetime
from itertools import combinations
from zoneinfo import ZoneInfo, available_timezones

import dateutil.rrule
import dateutil.tz
import pydantic
import pytest
import pytz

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
