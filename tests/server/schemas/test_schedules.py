import asyncio
import sys
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import dateutil
import dateutil.tz
import jsonschema
import pytest
from dateutil import rrule
from pydantic import ValidationError
from whenever import Instant, ZonedDateTime

from prefect._internal.schemas.validators import MAX_RRULE_LENGTH
from prefect.server.schemas.schedules import (
    MAX_ITERATIONS,
    CronSchedule,
    IntervalSchedule,
    RRuleSchedule,
    _seek_calendar_interval,
)
from prefect.types._datetime import _whenever_to_stdlib, now, parse_datetime

dt = datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC"))
RRDaily = "FREQ=DAILY"


class TestCreateIntervalSchedule:
    @pytest.mark.parametrize("interval", [60, 0.5, "PT1M"])
    def test_interval_schema_accepts_supported_inputs(self, interval: float | str):
        schedule = IntervalSchedule.model_validate({"interval": interval})
        jsonschema.validate(
            {"interval": interval}, IntervalSchedule.model_json_schema()
        )
        jsonschema.validate(
            schedule.model_dump(mode="json"),
            IntervalSchedule.model_json_schema(mode="serialization"),
        )

    @pytest.mark.parametrize("interval", [0, -60])
    def test_interval_schema_rejects_nonpositive_seconds(self, interval: int):
        validator = jsonschema.Draft202012Validator(
            IntervalSchedule.model_json_schema()
        )
        assert not validator.is_valid({"interval": interval})

    def test_interval_is_required(self):
        with pytest.raises(ValidationError):
            IntervalSchedule()

    @pytest.mark.parametrize("minutes", [-1, 0])
    def test_interval_must_be_positive(self, minutes):
        with pytest.raises(
            ValidationError,
            match="(interval must be positive|should be greater than 0 seconds)",
        ):
            IntervalSchedule(interval=timedelta(minutes=minutes))

    def test_default_anchor(self, monkeypatch: pytest.MonkeyPatch):
        def mock_now(*args, **kwargs):
            return datetime(
                year=2022,
                month=1,
                day=1,
                hour=1,
                minute=1,
                tzinfo=ZoneInfo("UTC"),
            )

        monkeypatch.setattr("prefect.server.schemas.schedules.now", mock_now)
        clock = IntervalSchedule(interval=timedelta(days=1))
        assert clock.anchor_date == mock_now()
        assert clock.timezone == "UTC"

    def test_default_timezone_from_anchor_date(self):
        clock = IntervalSchedule(
            interval=timedelta(days=1), anchor_date=now("America/New_York")
        )
        assert clock.timezone == "America/New_York"

    def test_different_anchor_date_and_timezone(self):
        # this is totally fine because the anchordate is serialized as a UTC offset
        # but the timezone tells us how to localize it
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            timezone="America/Los_Angeles",
            anchor_date=now("America/New_York"),
        )
        assert clock.timezone == "America/Los_Angeles"
        assert clock.anchor_date.tzinfo.key == "America/New_York"

    def test_anchor(self):
        dt = now()
        clock = IntervalSchedule(interval=timedelta(days=1), anchor_date=dt)
        assert clock.anchor_date == dt

    def test_invalid_timezone(self):
        with pytest.raises(ValidationError):
            IntervalSchedule(interval=timedelta(days=1), timezone="fake")

    def test_infer_utc_offset_timezone(self):
        # when pendulum parses a datetime, it keeps the UTC offset as the "timezone"
        # and we need to make sure this doesn't get picked up as the schedule's timezone
        # since the schedule should infer that it has the same behavior as "UTC"
        offset_dt = parse_datetime(str(now("America/New_York")))
        clock = IntervalSchedule(interval=timedelta(days=1), anchor_date=offset_dt)
        assert clock.timezone == "UTC"

    def test_parse_utc_offset_timezone(self):
        offset_dt = parse_datetime(str(now("America/New_York")))
        clock = IntervalSchedule(interval=timedelta(days=1), anchor_date=offset_dt)
        clock_dict = clock.model_dump(mode="json")

        # remove the timezone
        clock_dict.pop("timezone")
        # the offset is part of the clock_dict (check for DST)
        assert clock_dict["anchor_date"].endswith("-04:00") or clock_dict[
            "anchor_date"
        ].endswith("-05:00")

        parsed = IntervalSchedule.model_validate(clock_dict)
        if sys.version_info >= (3, 13):
            assert str(parsed.anchor_date.tzinfo) in ("-04:00", "-05:00")
        else:
            assert parsed.anchor_date.tzinfo.name in ("-04:00", "-05:00")
        assert parsed.timezone == "UTC"

    def test_parse_utc_offset_timezone_with_specified_tz(self):
        offset_dt = parse_datetime(str(now("America/New_York")))
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=offset_dt,
            timezone="America/New_York",
        )
        clock_dict = clock.model_dump(mode="json")
        assert (
            IntervalSchedule.model_validate(clock_dict).timezone == "America/New_York"
        )


class TestIntervalSchedule:
    @pytest.mark.parametrize(
        "start_date",
        [
            datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2021, 2, 2, tzinfo=ZoneInfo("UTC")),
            datetime(2025, 3, 3, tzinfo=ZoneInfo("UTC")),
        ],
    )
    async def test_get_dates_from_start_date(self, start_date):
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC")),
        )
        dates = await clock.get_dates(n=5, start=start_date)
        assert dates == [start_date + timedelta(days=i) for i in range(5)]

    @pytest.mark.parametrize(
        "end_date",
        [
            datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2021, 2, 2, tzinfo=ZoneInfo("UTC")),
            datetime(2025, 3, 3, tzinfo=ZoneInfo("UTC")),
        ],
    )
    async def test_get_dates_until_end_date(self, end_date):
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC")),
        )

        dates = await clock.get_dates(
            start=datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC")), end=end_date
        )
        assert len(dates) == min(
            MAX_ITERATIONS,
            (end_date - datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC"))).days + 1,
        )

    async def test_default_n_is_one_without_end_date(self):
        clock = IntervalSchedule(
            interval=timedelta(days=1), anchor_date=datetime(2021, 1, 1)
        )

        dates = await clock.get_dates(start=datetime(2018, 1, 1, 6))
        assert dates == [datetime(2018, 1, 2, tzinfo=ZoneInfo("UTC"))]

    @pytest.mark.parametrize(
        "start_date",
        [
            datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2021, 2, 2, tzinfo=ZoneInfo("UTC")),
            datetime(2025, 3, 3, tzinfo=ZoneInfo("UTC")),
        ],
    )
    async def test_get_dates_from_start_date_with_timezone(self, start_date):
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=start_date,
            timezone="America/New_York",
        )
        dates = await clock.get_dates(n=5, start=start_date)

        assert dates == [start_date + timedelta(days=i) for i in range(5)]

    @pytest.mark.parametrize("n", [1, 2, 5])
    async def test_get_n_dates(self, n):
        clock = IntervalSchedule(interval=timedelta(days=1))
        assert len(await clock.get_dates(n=n)) == n

    async def test_get_dates_from_anchor(self):
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=datetime(2020, 2, 2, 23, 35, tzinfo=ZoneInfo("UTC")),
        )
        dates = await clock.get_dates(
            n=5, start=datetime(2021, 7, 1, tzinfo=ZoneInfo("UTC"))
        )
        assert dates == [
            datetime(2021, 7, 1, 23, 35, tzinfo=ZoneInfo("UTC")) + timedelta(days=i)
            for i in range(5)
        ]

    async def test_get_dates_from_future_anchor(self):
        clock = IntervalSchedule(
            interval=timedelta(hours=17),
            anchor_date=datetime(2030, 2, 2, 5, 24, tzinfo=ZoneInfo("UTC")),
        )
        dates = await clock.get_dates(
            n=5, start=datetime(2021, 7, 1, tzinfo=ZoneInfo("UTC"))
        )
        assert dates == [
            datetime(2021, 7, 1, 7, 24, tzinfo=ZoneInfo("UTC"))
            + timedelta(hours=i * 17)
            for i in range(5)
        ]

    async def test_get_dates_from_offset_naive_anchor(self):
        # Regression test for https://github.com/PrefectHQ/orion/issues/2466
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=datetime(2022, 1, 1),
        )
        dates = await clock.get_dates(
            start=datetime(2022, 1, 1, tzinfo=ZoneInfo("UTC")), n=3
        )
        assert dates == [
            datetime(2022, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2022, 1, 2, tzinfo=ZoneInfo("UTC")),
            datetime(2022, 1, 3, tzinfo=ZoneInfo("UTC")),
        ]

    async def test_get_dates_from_offset_naive_start(self):
        # Regression test for https://github.com/PrefectHQ/orion/issues/2466
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=datetime(2022, 1, 1, tzinfo=ZoneInfo("UTC")),
        )
        dates = await clock.get_dates(
            start=datetime(2022, 1, 1, tzinfo=ZoneInfo("UTC")),
            end=datetime(2022, 1, 3, tzinfo=ZoneInfo("UTC")),
        )
        assert dates == [
            datetime(2022, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2022, 1, 2, tzinfo=ZoneInfo("UTC")),
            datetime(2022, 1, 3, tzinfo=ZoneInfo("UTC")),
        ]

    @pytest.mark.skipif(
        sys.version_info < (3, 13),
        reason="Bug only affects Python 3.13+ with whenever library",
    )
    async def test_offset_anchor_preserves_local_hour(self):
        """
        Regression test for timezone bug from pendulum -> datetime/zoneinfo refactor.
        When an anchor_date has a fixed-offset tzinfo (e.g. timezone(timedelta(hours=9)))
        alongside a named timezone (e.g. "Asia/Tokyo"), the scheduler must preserve the
        instant rather than misinterpreting it as UTC.
        """
        from datetime import timezone

        anchor = datetime(
            2024,
            7,
            1,
            1,
            15,
            tzinfo=timezone(timedelta(hours=9)),  # Asia/Tokyo offset
        )
        clock = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=anchor,
            timezone="Asia/Tokyo",
        )

        start = datetime(2025, 10, 23, tzinfo=ZoneInfo("UTC"))
        dates = await clock.get_dates(n=3, start=start)
        expected_first = datetime(2025, 10, 24, 1, 15, tzinfo=ZoneInfo("Asia/Tokyo"))

        assert dates[0] == expected_first
        assert all(
            date.astimezone(ZoneInfo("Asia/Tokyo")).time() == expected_first.time()
            for date in dates
        )
        assert all(date.tzinfo.key == "Asia/Tokyo" for date in dates)


class TestCreateCronSchedule:
    def test_create_cron_schedule(self):
        clock = CronSchedule(cron="5 4 * * *")
        assert clock.cron == "5 4 * * *"

    @pytest.mark.parametrize(
        "cron_string",
        [
            "@yearly",
            "@weekly",
            "@daily",
            "@hourly",
            "* * * * MON",
            "30 8 * * sat-sun",
            "* * * * mon,wed,fri",
        ],
    )
    def test_create_cron_schedule_with_keywords(self, cron_string):
        clock = CronSchedule(cron=cron_string)
        assert clock.cron == cron_string

    def test_create_cron_schedule_with_timezone(self):
        clock = CronSchedule(cron="5 4 * * *", timezone="America/New_York")
        assert clock.timezone == "America/New_York"

    def test_invalid_timezone(self):
        with pytest.raises(ValidationError):
            CronSchedule(cron="5 4 * * *", timezone="fake")

    @pytest.mark.parametrize("cron_string", ["invalid cron"])
    def test_invalid_cron_string(self, cron_string):
        with pytest.raises(ValidationError):
            CronSchedule(cron=cron_string)

    @pytest.mark.parametrize("cron_string", ["5 4 R * *"])
    def test_unsupported_cron_string(self, cron_string):
        with pytest.raises(
            ValidationError, match="(Random and Hashed expressions are unsupported)"
        ):
            CronSchedule(cron=cron_string)


class TestCronSchedule:
    every_day = "0 0 * * *"
    every_hour = "0 * * * *"

    async def test_every_day(self):
        clock = CronSchedule(cron=self.every_day)
        dates = await clock.get_dates(
            n=5, start=datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC"))
        )
        assert dates == [
            datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC")) + timedelta(days=i)
            for i in range(5)
        ]
        assert all(d.tzname() == "UTC" for d in dates)

    async def test_every_hour(self):
        clock = CronSchedule(cron=self.every_hour)
        dates = await clock.get_dates(
            n=5, start=datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC"))
        )
        assert dates == [
            datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC")) + timedelta(hours=i)
            for i in range(5)
        ]
        assert all(d.tzname() == "UTC" for d in dates)

    async def test_every_day_with_timezone(self):
        clock = CronSchedule(cron=self.every_hour, timezone="America/New_York")
        dates = await clock.get_dates(
            n=5, start=datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC"))
        )
        assert dates == [
            datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC")) + timedelta(hours=i)
            for i in range(5)
        ]
        assert all(d.tzinfo.key == "America/New_York" for d in dates)

    async def test_every_day_with_timezone_start(self):
        clock = CronSchedule(cron=self.every_hour)
        dates = await clock.get_dates(
            n=5,
            start=ZonedDateTime(2021, 1, 1, tz="UTC")
            .to_tz("America/New_York")
            .to_stdlib(),
        )
        assert dates == [
            datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC")) + timedelta(hours=i)
            for i in range(5)
        ]
        assert all(d.tzname() == "UTC" for d in dates)

    async def test_n(self):
        clock = CronSchedule(cron=self.every_day)
        dates = await clock.get_dates(
            n=10, start=datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC"))
        )
        assert dates == [
            datetime(2021, 1, 1, tzinfo=ZoneInfo("UTC")) + timedelta(days=i)
            for i in range(10)
        ]

    async def test_start_date(self):
        start_date = datetime(2025, 5, 5, tzinfo=ZoneInfo("UTC"))
        clock = CronSchedule(cron=self.every_day)
        dates = await clock.get_dates(n=10, start=start_date)
        assert dates == [start_date + timedelta(days=i) for i in range(10)]

    @pytest.mark.parametrize(
        "end_date",
        [
            datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2021, 2, 2, tzinfo=ZoneInfo("UTC")),
            datetime(2022, 3, 3, tzinfo=ZoneInfo("UTC")),
        ],
    )
    async def test_get_dates_until_end_date(self, end_date):
        clock = CronSchedule(cron=self.every_day)
        dates = await clock.get_dates(
            start=datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC")), end=end_date
        )
        assert len(dates) == min(
            MAX_ITERATIONS,
            (end_date - datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC"))).days + 1,
        )

    async def test_default_n_is_one_without_end_date(self):
        clock = CronSchedule(cron=self.every_day)
        dates = await clock.get_dates(start=datetime(2018, 1, 1, 6))
        assert dates == [datetime(2018, 1, 2, tzinfo=ZoneInfo("UTC"))]


class TestIntervalScheduleDaylightSavingsTime:
    async def test_interval_schedule_always_has_the_right_offset(self):
        """
        Tests the situation where a long duration has passed since the start date that crosses a DST boundary;
        for very short intervals this occasionally could result in "next" scheduled times that are in the past by one hour.
        """
        # Use the canonical IANA ID; legacy aliases like `US/Pacific` are absent
        # from some system tz databases (e.g. Ubuntu without `tzdata-legacy`).
        anchor_date = (
            Instant.from_timestamp(1582002945.964696)
            .to_tz("America/Los_Angeles")
            .to_stdlib()
        )
        current_date = (
            Instant.from_timestamp(1593643144.233938).to_tz("UTC").to_stdlib()
        )
        # The anchor is in PST and the current date falls in PDT, so the
        # schedule must cross a DST boundary.
        assert anchor_date.utcoffset() == timedelta(hours=-8)
        assert current_date.astimezone(anchor_date.tzinfo).utcoffset() == timedelta(
            hours=-7
        )
        s = IntervalSchedule(
            interval=timedelta(minutes=1, seconds=15), anchor_date=anchor_date
        )
        dates = await s.get_dates(n=4, start=current_date)
        assert all(d > current_date for d in dates)

    async def test_interval_schedule_hourly_daylight_savings_time_forward_with_UTC(
        self,
    ):
        """
        On 3/11/2018, at 2am, America/New_York switched clocks forward an hour.
        """
        dt = datetime(2018, 3, 10, 23, tzinfo=ZoneInfo("America/New_York"))
        s = IntervalSchedule(interval=timedelta(hours=1))
        dates = await s.get_dates(n=5, start=dt)
        # skip 2am
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            23,
            0,
            1,
            3,
            4,
        ]
        # constant hourly clock in utc time
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [4, 5, 6, 7, 8]

    async def test_interval_schedule_hourly_daylight_savings_time_forward(self):
        """
        On 3/11/2018, at 2am, America/New_York switched clocks forward an hour.
        """
        dt = datetime(2018, 3, 10, 23, tzinfo=ZoneInfo("America/New_York"))
        s = IntervalSchedule(interval=timedelta(hours=1), timezone="America/New_York")
        dates = await s.get_dates(n=5, start=dt)
        # skip 2am
        assert [d.hour for d in dates] == [
            23,
            0,
            1,
            3,
            4,
        ]
        # constant hourly clock in utc time
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [4, 5, 6, 7, 8]

    async def test_interval_schedule_hourly_daylight_savings_time_backward(self):
        """
        11/4/2018, at 2am, America/New_York switched clocks back an hour.
        """
        dt = datetime(2018, 11, 3, 23, tzinfo=ZoneInfo("America/New_York"))
        s = IntervalSchedule(interval=timedelta(hours=1), timezone="America/New_York")
        dates = await s.get_dates(n=5, start=dt)

        if sys.version_info >= (3, 13):
            # Hour is repeated because the interval is 1 hour
            assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
                23,
                0,
                1,
                1,
                2,
            ]
            # Runs on every UTC hour
            assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [
                3,
                4,
                5,
                6,
                7,
            ]
        else:
            assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
                23,
                0,
                1,
                2,
                3,
            ]
            # skips an hour UTC - note interval clocks skip the "6"
            assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [
                3,
                4,
                5,
                7,
                8,
            ]

    async def test_interval_schedule_daily_start_daylight_savings_time_forward(self):
        """
        On 3/11/2018, at 2am, America/New_York switched clocks forward an hour.

        Confirm that a clock for 9am America/New_York stays 9am through the switch.
        """
        dt = datetime(2018, 3, 8, 9, tzinfo=ZoneInfo("America/New_York"))
        s = IntervalSchedule(interval=timedelta(days=1), anchor_date=dt)
        dates = await s.get_dates(n=5, start=dt)
        # constant 9am start
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            9,
            9,
            9,
            9,
            9,
        ]
        # utc time shifts
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [
            14,
            14,
            14,
            13,
            13,
        ]

    async def test_interval_schedule_daily_start_daylight_savings_time_backward(self):
        """
        On 11/4/2018, at 2am, America/New_York switched clocks back an hour.

        Confirm that a clock for 9am America/New_York stays 9am through the switch.
        """
        dt = datetime(2018, 11, 1, 9, tzinfo=ZoneInfo("America/New_York"))
        s = IntervalSchedule(interval=timedelta(days=1), anchor_date=dt)
        dates = await s.get_dates(n=5, start=dt)
        # constant 9am start
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            9,
            9,
            9,
            9,
            9,
        ]

        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [
            13,
            13,
            13,
            14,
            14,
        ]

    @pytest.mark.parametrize(
        "anchor, start, utc_hour",
        [
            # anchored in EDT, start after clocks fall back to EST
            (datetime(2026, 10, 1, 9), datetime(2026, 11, 5, 12), 14),
            # anchored in EST, start after clocks spring forward to EDT
            (datetime(2026, 1, 1, 9), datetime(2026, 3, 20, 12), 13),
            # anchored in EDT, start over a year later in EST
            (datetime(2025, 7, 1, 9), datetime(2026, 12, 1, 12), 14),
        ],
    )
    async def test_interval_schedule_daily_start_after_daylight_savings_change(
        self, anchor: datetime, start: datetime, utc_hour: int
    ):
        """
        A daily schedule anchored at 9am America/New_York must return 9am dates
        even when the start date is on the other side of a DST change from the
        anchor, so the jump from the anchor to the start must not be done in
        exact seconds.
        """
        ny = ZoneInfo("America/New_York")
        s = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=anchor.replace(tzinfo=ny),
            timezone="America/New_York",
        )
        dates = await s.get_dates(n=3, start=start.replace(tzinfo=ny))

        assert [d.astimezone(ny).hour for d in dates] == [9, 9, 9]
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [utc_hour] * 3

    async def test_interval_schedule_dates_are_consistent_across_start_dates(self):
        """
        The dates returned for a start date after a DST change must be the same
        dates returned when stepping through the change from an earlier start.
        """
        ny = ZoneInfo("America/New_York")
        s = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=datetime(2026, 10, 1, 9, tzinfo=ny),
            timezone="America/New_York",
        )
        before = await s.get_dates(n=10, start=datetime(2026, 10, 30, 12, tzinfo=ny))
        after = await s.get_dates(n=3, start=datetime(2026, 11, 5, 12, tzinfo=ny))

        assert after == before[6:9]

    async def test_daily_schedule_keeps_its_series_after_nonexistent_local_time(self):
        ny = ZoneInfo("America/New_York")
        schedule = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=datetime(2026, 3, 7, 2, 30, tzinfo=ny),
            timezone="America/New_York",
        )

        from_anchor = await schedule.get_dates(
            n=5, start=datetime(2026, 3, 7, 2, 30, tzinfo=ny)
        )
        from_after_gap = await schedule.get_dates(
            n=2, start=datetime(2026, 3, 9, 12, tzinfo=ny)
        )

        assert [date.astimezone(ny).hour for date in from_anchor] == [2, 3, 3, 3, 3]
        assert from_after_gap == from_anchor[3:5]

    async def test_future_daily_anchor_remains_in_series_across_dst_gap(self):
        ny = ZoneInfo("America/New_York")
        anchor = datetime(2026, 3, 10, 2, 30, tzinfo=ny)
        schedule = IntervalSchedule(
            interval=timedelta(days=1),
            anchor_date=anchor,
            timezone="America/New_York",
        )

        from_before_gap = await schedule.get_dates(
            n=4, start=datetime(2026, 3, 7, 12, tzinfo=ny)
        )
        from_after_gap = await schedule.get_dates(
            n=2, start=datetime(2026, 3, 9, 12, tzinfo=ny)
        )

        assert [d.astimezone(ny).strftime("%m-%d %H:%M") for d in from_before_gap] == [
            "03-08 03:30",
            "03-09 02:30",
            "03-10 02:30",
            "03-11 02:30",
        ]
        assert from_after_gap == from_before_gap[2:]

    async def test_interval_schedule_mixed_interval_advances_sequentially(self):
        """
        An interval mixing calendar days and exact hours is applied one step at a
        time, so each step across a DST change shifts the local time by the hours
        component (the pre-existing behavior for such intervals).
        """
        ny = ZoneInfo("America/New_York")
        s = IntervalSchedule(
            interval=timedelta(days=1, hours=2),
            anchor_date=datetime(2026, 3, 7, tzinfo=ny),
            timezone="America/New_York",
        )
        dates = await s.get_dates(n=3, start=datetime(2026, 3, 7, tzinfo=ny))

        assert [d.astimezone(ny).strftime("%m-%d %H:%M") for d in dates] == [
            "03-07 00:00",
            "03-08 03:00",
            "03-09 05:00",
        ]

    @pytest.mark.parametrize(
        "interval, anchor, timezone, start",
        [
            # refill after the fall-back transition (OSS-8405)
            (
                timedelta(hours=26),
                datetime(2026, 1, 1, 9, 30),
                "America/New_York",
                datetime(2026, 11, 2, 1, 1, tzinfo=ZoneInfo("UTC")),
            ),
            # next occurrence lands in the repeated hour after falling back
            (
                timedelta(days=2, minutes=30),
                datetime(2025, 1, 1, 9, 30),
                "Europe/London",
                datetime(2027, 10, 31, 0, 59, tzinfo=ZoneInfo("UTC")),
            ),
            # southern hemisphere, years after the anchor
            (
                timedelta(days=3, hours=23),
                datetime(2025, 1, 1, 9, 30),
                "Australia/Sydney",
                datetime(2027, 4, 5, 12, tzinfo=ZoneInfo("UTC")),
            ),
        ],
    )
    async def test_mixed_interval_dates_are_consistent_across_start_dates(
        self,
        interval: timedelta,
        anchor: datetime,
        timezone: str,
        start: datetime,
    ):
        """
        A mixed day-and-time interval must return the series that stepping from
        the anchor produces, even when DST changes lie between the anchor and
        the start date.
        """
        anchor = anchor.replace(tzinfo=ZoneInfo(timezone))
        s = IntervalSchedule(interval=interval, anchor_date=anchor, timezone=timezone)
        series = await s.get_dates(n=1000, start=anchor)
        expected = [d for d in series if d >= start][:3]

        assert await s.get_dates(n=3, start=start) == expected

    @pytest.mark.parametrize(
        "interval, start",
        [
            # each step adds a microsecond, so the start lands just before an
            # occurrence that the seek must keep
            (
                timedelta(days=1, microseconds=1),
                datetime(2025, 1, 31, 7, 30, 0, 29, tzinfo=ZoneInfo("UTC")),
            ),
            (
                timedelta(days=1, microseconds=1),
                datetime(2025, 3, 12, 6, 30, 0, 70, tzinfo=ZoneInfo("UTC")),
            ),
            (
                timedelta(days=2, seconds=1, microseconds=333_333),
                datetime(2025, 11, 4, 7, 30, tzinfo=ZoneInfo("UTC")),
            ),
        ],
    )
    async def test_fractional_mixed_interval_refill_matches_anchored_series(
        self, interval: timedelta, start: datetime
    ):
        anchor = datetime(2025, 1, 1, 2, 30, tzinfo=ZoneInfo("America/New_York"))
        s = IntervalSchedule(
            interval=interval, anchor_date=anchor, timezone="America/New_York"
        )
        series = await s.get_dates(n=1000, start=anchor)
        expected = [d for d in series if d >= start][:3]

        assert await s.get_dates(n=3, start=start) == expected


@pytest.mark.skipif(
    sys.version_info < (3, 13),
    reason="ItemizedDelta requires Python 3.13+ with whenever library",
)
class TestIntervalScheduleDateTimeDelta:
    """Tests that ItemizedDelta intervals correctly distinguish calendar days
    from exact hours across DST boundaries — the core issue from #17749."""

    async def test_hours_48_differs_from_days_2_across_spring_forward(self):
        """
        On 2023-03-26 at 2am, Europe/Amsterdam springs forward.

        ItemizedDelta(hours=48) should add exactly 48 wall-clock hours,
        landing at 11am (due to the lost hour), while timedelta(days=2)
        should land at 10am (preserving the calendar day).
        """
        from whenever import ItemizedDelta

        anchor = datetime(2023, 3, 24, 10, tzinfo=ZoneInfo("Europe/Amsterdam"))

        s_hours = IntervalSchedule(
            interval=ItemizedDelta(hours=48),
            anchor_date=anchor,
            timezone="Europe/Amsterdam",
        )
        s_days = IntervalSchedule(
            interval=timedelta(days=2),
            anchor_date=anchor,
            timezone="Europe/Amsterdam",
        )

        dates_hours = await s_hours.get_dates(n=2, start=anchor)
        dates_days = await s_days.get_dates(n=2, start=anchor)

        ams = ZoneInfo("Europe/Amsterdam")
        assert dates_hours[1].astimezone(ams).hour == 11
        assert dates_days[1].astimezone(ams).hour == 10

    async def test_hours_72_differs_from_days_3_across_fall_back(self):
        """
        On 2018-11-04 at 2am, America/New_York falls back.

        ItemizedDelta(hours=72) should add exactly 72 hours, landing at
        8am (due to the gained hour), while timedelta(days=3) preserves 9am.
        """
        from whenever import ItemizedDelta

        anchor = datetime(2018, 11, 1, 9, tzinfo=ZoneInfo("America/New_York"))

        s_hours = IntervalSchedule(
            interval=ItemizedDelta(hours=72),
            anchor_date=anchor,
            timezone="America/New_York",
        )
        s_days = IntervalSchedule(
            interval=timedelta(days=3),
            anchor_date=anchor,
            timezone="America/New_York",
        )

        dates_hours = await s_hours.get_dates(n=2, start=anchor)
        dates_days = await s_days.get_dates(n=2, start=anchor)

        ny = ZoneInfo("America/New_York")
        assert dates_hours[1].astimezone(ny).hour == 8
        assert dates_days[1].astimezone(ny).hour == 9

    async def test_datetimedelta_calendar_days_match_timedelta_days(self):
        """ItemizedDelta(days=2) should behave the same as timedelta(days=2)
        — both preserve calendar-day semantics."""
        from whenever import ItemizedDelta

        anchor = datetime(2023, 3, 24, 10, tzinfo=ZoneInfo("Europe/Amsterdam"))

        s_dtd = IntervalSchedule(
            interval=ItemizedDelta(days=2),
            anchor_date=anchor,
            timezone="Europe/Amsterdam",
        )
        s_td = IntervalSchedule(
            interval=timedelta(days=2),
            anchor_date=anchor,
            timezone="Europe/Amsterdam",
        )

        dates_dtd = await s_dtd.get_dates(n=3, start=anchor)
        dates_td = await s_td.get_dates(n=3, start=anchor)

        assert dates_dtd == dates_td

    async def test_datetimedelta_pydantic_roundtrip(self):
        """ItemizedDelta intervals should survive Pydantic serialization."""
        from whenever import ItemizedDelta

        schedule = IntervalSchedule(
            interval=ItemizedDelta(hours=48),
            anchor_date=datetime(2023, 1, 1, tzinfo=ZoneInfo("UTC")),
            timezone="UTC",
        )

        data = schedule.model_dump(mode="json")
        restored = IntervalSchedule.model_validate(data)
        assert isinstance(restored.interval, ItemizedDelta)
        assert restored.interval == ItemizedDelta(hours=48)

    async def test_datetimedelta_negative_rejected(self):
        """A negative ItemizedDelta should be rejected."""
        from whenever import ItemizedDelta

        with pytest.raises(ValidationError, match="interval must be positive"):
            IntervalSchedule(interval=ItemizedDelta(hours=-1))

    async def test_daily_itemized_delta_start_after_daylight_savings_change(self):
        """A daily ItemizedDelta anchored at 9am stays at 9am when the start
        date is after the clocks fall back."""
        from whenever import ItemizedDelta

        ny = ZoneInfo("America/New_York")
        s = IntervalSchedule(
            interval=ItemizedDelta(days=1),
            anchor_date=datetime(2026, 10, 1, 9, tzinfo=ny),
            timezone="America/New_York",
        )
        dates = await s.get_dates(n=3, start=datetime(2026, 11, 5, 12, tzinfo=ny))

        assert [d.astimezone(ny).hour for d in dates] == [9, 9, 9]

    async def test_daily_itemized_delta_keeps_its_series_after_nonexistent_time(self):
        from whenever import ItemizedDelta

        ny = ZoneInfo("America/New_York")
        schedule = IntervalSchedule(
            interval=ItemizedDelta(days=1),
            anchor_date=datetime(2026, 3, 7, 2, 30, tzinfo=ny),
            timezone="America/New_York",
        )

        dates = await schedule.get_dates(n=2, start=datetime(2026, 3, 9, 12, tzinfo=ny))

        assert [date.astimezone(ny).strftime("%m-%d %H:%M") for date in dates] == [
            "03-10 03:30",
            "03-11 03:30",
        ]

    async def test_future_daily_itemized_delta_anchor_across_dst_gap(self):
        from whenever import ItemizedDelta

        ny = ZoneInfo("America/New_York")
        schedule = IntervalSchedule(
            interval=ItemizedDelta(days=1),
            anchor_date=datetime(2026, 3, 10, 2, 30, tzinfo=ny),
            timezone="America/New_York",
        )

        dates = await schedule.get_dates(n=3, start=datetime(2026, 3, 7, 12, tzinfo=ny))

        assert [d.astimezone(ny).strftime("%m-%d %H:%M") for d in dates] == [
            "03-08 03:30",
            "03-09 02:30",
            "03-10 02:30",
        ]

    async def test_monthly_itemized_delta_clamps_to_month_end_sequentially(self):
        """A monthly ItemizedDelta advances one month at a time, so a
        January 31 anchor clamps to February 28 and stays on the 28th."""
        from whenever import ItemizedDelta

        ny = ZoneInfo("America/New_York")
        s = IntervalSchedule(
            interval=ItemizedDelta(months=1),
            anchor_date=datetime(2026, 1, 31, 9, tzinfo=ny),
            timezone="America/New_York",
        )
        dates = await s.get_dates(n=3, start=datetime(2026, 1, 31, 9, tzinfo=ny))

        assert [d.astimezone(ny).strftime("%m-%d") for d in dates] == [
            "01-31",
            "02-28",
            "03-28",
        ]

        later_dates = await s.get_dates(n=2, start=datetime(2026, 3, 15, 9, tzinfo=ny))
        assert [d.astimezone(ny).strftime("%m-%d") for d in later_dates] == [
            "03-28",
            "04-28",
        ]

    async def test_monthly_itemized_delta_start_after_dst_keeps_anchor_series(self):
        from whenever import ItemizedDelta

        ny = ZoneInfo("America/New_York")
        schedule = IntervalSchedule(
            interval=ItemizedDelta(months=1),
            anchor_date=datetime(2026, 1, 1, 9, tzinfo=ny),
            timezone="America/New_York",
        )

        dates = await schedule.get_dates(n=2, start=datetime(2026, 9, 15, tzinfo=ny))

        assert [date.astimezone(ny).strftime("%Y-%m-%d %H:%M") for date in dates] == [
            "2026-10-01 09:00",
            "2026-11-01 09:00",
        ]


class TestCalendarIntervalSeeking:
    @pytest.mark.parametrize("days", [1, 2, 7])
    @pytest.mark.parametrize(
        "timezone, anchor",
        [
            ("America/New_York", datetime(2026, 3, 6, 2, 30)),
            ("America/New_York", datetime(2026, 10, 28, 1, 30)),
            ("Australia/Lord_Howe", datetime(2026, 10, 2, 2, 15)),
            ("Pacific/Apia", datetime(2011, 12, 28, 9)),
            # Recurring rules beyond the explicit TZif transition table.
            ("America/New_York", datetime(2050, 3, 10, 2, 30)),
        ],
    )
    async def test_seek_matches_repeated_calendar_additions(
        self, timezone, anchor, days
    ):
        anchor = anchor.replace(tzinfo=ZoneInfo(timezone))
        schedule = IntervalSchedule(
            interval=timedelta(days=days), anchor_date=anchor, timezone=timezone
        )
        reference = await schedule.get_dates(n=400, start=anchor)
        later_start = reference[200] + timedelta(minutes=1)
        assert await schedule.get_dates(n=3, start=later_start) == reference[201:204]

    @pytest.mark.skipif(
        sys.version_info < (3, 13), reason="Calendar months require whenever"
    )
    @pytest.mark.parametrize("months", [1, 2, 12])
    @pytest.mark.parametrize("timezone", ["UTC", "America/New_York"])
    @pytest.mark.parametrize(
        "anchor", [datetime(2000, 2, 29, 9), datetime(2001, 1, 31, 2, 30)]
    )
    async def test_month_seek_preserves_cumulative_clamping(
        self, months, timezone, anchor
    ):
        from whenever import ItemizedDelta

        anchor = anchor.replace(tzinfo=ZoneInfo(timezone))
        schedule = IntervalSchedule(
            interval=ItemizedDelta(months=months), anchor_date=anchor, timezone=timezone
        )
        reference = await schedule.get_dates(n=180, start=anchor)
        later_start = reference[110] + timedelta(minutes=1)
        assert await schedule.get_dates(n=3, start=later_start) == reference[111:114]

    def test_old_daily_anchor_seeks_by_transitions_not_days(self):
        timezone = "America/New_York"
        anchor = datetime(1880, 1, 1, 9, tzinfo=ZoneInfo(timezone))
        start = datetime(2026, 10, 24, 9, tzinfo=ZoneInfo(timezone))
        steps = []

        def advance(dt, count, _clamped_day):
            steps.append(count)
            return _whenever_to_stdlib(
                Instant.from_timestamp(dt.timestamp()).to_tz(timezone).add(days=count)
            )

        result = _seek_calendar_interval(
            anchor, start, timezone, days=1, advance=advance
        )
        assert result == start
        # A deterministic work budget, independent of machine speed.
        assert sum(steps) > 50_000
        assert len(steps) < 2_000
        assert max(steps) > 1_000

    @pytest.mark.parametrize("months, expected_day", [(1, 28), (2, 30), (12, 31)])
    def test_old_monthly_anchor_seeks_without_replaying_months(
        self, months, expected_day
    ):
        anchor = datetime(1700, 1, 31, 9, tzinfo=ZoneInfo("UTC"))
        start = datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC"))
        steps = []

        def advance(dt, count, clamped_day):
            steps.append(count)
            result = (
                Instant.from_timestamp(dt.timestamp())
                .to_tz("UTC")
                .add(months=months * count)
            )
            if clamped_day is not None:
                result = result.replace(day=clamped_day)
            return _whenever_to_stdlib(result)

        result = _seek_calendar_interval(
            anchor, start, "UTC", months=months, advance=advance
        )
        assert result == datetime(2026, 1, expected_day, 9, tzinfo=ZoneInfo("UTC"))
        assert len(steps) <= 2


class TestCronScheduleDaylightSavingsTime:
    """
    Tests that DST boundaries are respected
    """

    async def test_berlin_spring_gap_resolution(self):
        zone = ZoneInfo("Europe/Berlin")
        schedule = CronSchedule(cron="30 2 * * *", timezone=zone.key)
        dates = await schedule.get_dates(n=3, start=datetime(2027, 3, 28, tzinfo=zone))
        assert [value.isoformat() for value in dates] == [
            "2027-03-28T03:30:00+02:00",
            "2027-03-29T02:30:00+02:00",
            "2027-03-30T02:30:00+02:00",
        ]

    @pytest.mark.parametrize(
        "timezone, day",
        [("Europe/Berlin", "2027-03-28"), ("America/New_York", "2024-03-10")],
    )
    @pytest.mark.parametrize(
        "start_time, end_time, expected_shift",
        [
            ("00:00:00", "04:00:00", True),
            ("01:45:00", "04:00:00", True),
            ("03:00:00", "03:20:00", False),
            ("03:00:00", "03:30:00", True),
            ("03:30:00", "04:00:00", True),
            ("03:30:00.000001", "04:00:00", False),
            ("04:00:00", "05:00:00", False),
        ],
    )
    async def test_cron_gap_shifted_start_and_end_bounds(
        self,
        timezone: str,
        day: str,
        start_time: str,
        end_time: str,
        expected_shift: bool,
    ):
        zone = ZoneInfo(timezone)
        schedule = CronSchedule(cron="30 2 * * *", timezone=timezone)
        start = datetime.fromisoformat(f"{day}T{start_time}").replace(tzinfo=zone)
        end = datetime.fromisoformat(f"{day}T{end_time}").replace(tzinfo=zone)
        shifted = datetime.fromisoformat(f"{day}T03:30:00").replace(tzinfo=zone)

        dates = await schedule.get_dates(start=start, end=end)

        assert dates == ([shifted] if expected_shift else [])
        next_dates = await schedule.get_dates(n=2, start=start)
        next_day = (shifted + timedelta(days=1)).replace(hour=2)
        assert next_dates[0] == (shifted if start <= shifted else next_day)
        assert all(value.timestamp() >= start.timestamp() for value in next_dates)

    @pytest.mark.parametrize(
        "cron, timezone, start, expected",
        [
            (
                "20,40 2 * * *",
                "Australia/Lord_Howe",
                "2024-10-06T02:30:00+11:00",
                [
                    "2024-10-06T02:40:00+11:00",
                    "2024-10-06T02:50:00+11:00",
                    "2024-10-07T02:20:00+11:00",
                ],
            ),
            (
                "0 12 * * 5",
                "Pacific/Apia",
                "2011-12-31T00:00:00+14:00",
                [
                    "2011-12-31T12:00:00+14:00",
                    "2012-01-06T12:00:00+14:00",
                    "2012-01-13T12:00:00+14:00",
                ],
            ),
        ],
    )
    async def test_cron_gap_lookback_preserves_order(
        self, cron: str, timezone: str, start: str, expected: list[str]
    ):
        schedule = CronSchedule(cron=cron, timezone=timezone)
        start_date = datetime.fromisoformat(start)

        dates = await schedule.get_dates(n=3, start=start_date)

        assert [value.astimezone(ZoneInfo("UTC")) for value in dates] == [
            datetime.fromisoformat(value).astimezone(ZoneInfo("UTC"))
            for value in expected
        ]
        assert await schedule.get_dates(n=1, start=start_date) == dates[:1]

    async def test_berlin_fall_runs_only_at_first_occurrence(self):
        zone = ZoneInfo("Europe/Berlin")
        schedule = CronSchedule(cron="30 2 * * *", timezone=zone.key)

        dates = await schedule.get_dates(n=3, start=datetime(2026, 10, 25, tzinfo=zone))

        assert [value.isoformat() for value in dates] == [
            "2026-10-25T02:30:00+02:00",
            "2026-10-26T02:30:00+01:00",
            "2026-10-27T02:30:00+01:00",
        ]

    @pytest.mark.parametrize("minute", [0, 1, 16, 31, 46])
    async def test_berlin_fall_query_partition_preserves_occurrences(self, minute: int):
        """Splitting a query during the second hour cannot introduce occurrences."""
        zone = ZoneInfo("Europe/Berlin")
        schedule = CronSchedule(cron="*/15 * * * *", timezone=zone.key)
        start = datetime(2026, 10, 25, tzinfo=zone)
        split = datetime(2026, 10, 25, 2, minute, tzinfo=zone, fold=1).astimezone(
            ZoneInfo("UTC")
        )
        end = datetime(2026, 10, 25, 4, tzinfo=zone)

        whole = await schedule.get_dates(start=start, end=end)
        before = await schedule.get_dates(start=start, end=split)
        after = await schedule.get_dates(start=split, end=end)

        assert {date.timestamp() for date in whole} == {
            date.timestamp() for date in before + after
        }
        assert all(date.timestamp() >= split.timestamp() for date in after)
        assert not any(date.fold for date in whole + after)

    @pytest.mark.parametrize(
        "timezone, transition, cron",
        [
            ("America/New_York", "2026-03-08T07:00:00+00:00", "* * * * *"),
            ("America/New_York", "2026-03-08T07:00:00+00:00", "*/7 * * * *"),
            ("America/New_York", "2026-03-08T07:00:00+00:00", "0 * * * *"),
            ("America/New_York", "2026-03-08T07:00:00+00:00", "30 2 * * *"),
            ("America/New_York", "2026-11-01T06:00:00+00:00", "* * * * *"),
            ("America/New_York", "2026-11-01T06:00:00+00:00", "*/7 * * * *"),
            ("America/New_York", "2026-11-01T06:00:00+00:00", "0 * * * *"),
            ("America/New_York", "2026-11-01T06:00:00+00:00", "30 1 * * *"),
            ("Europe/Berlin", "2026-03-29T01:00:00+00:00", "* * * * *"),
            ("Europe/Berlin", "2026-03-29T01:00:00+00:00", "*/7 * * * *"),
            ("Europe/Berlin", "2026-03-29T01:00:00+00:00", "0 * * * *"),
            ("Europe/Berlin", "2026-03-29T01:00:00+00:00", "30 2 * * *"),
            ("Europe/Berlin", "2026-10-25T01:00:00+00:00", "* * * * *"),
            ("Europe/Berlin", "2026-10-25T01:00:00+00:00", "*/7 * * * *"),
            ("Europe/Berlin", "2026-10-25T01:00:00+00:00", "0 * * * *"),
            ("Europe/Berlin", "2026-10-25T01:00:00+00:00", "30 2 * * *"),
            ("Australia/Lord_Howe", "2026-04-04T15:00:00+00:00", "* * * * *"),
            ("Australia/Lord_Howe", "2026-04-04T15:00:00+00:00", "*/7 * * * *"),
            ("Australia/Lord_Howe", "2026-04-04T15:00:00+00:00", "0 * * * *"),
            ("Australia/Lord_Howe", "2026-04-04T15:00:00+00:00", "30 1 * * *"),
            ("Australia/Lord_Howe", "2026-10-03T15:30:00+00:00", "* * * * *"),
            ("Australia/Lord_Howe", "2026-10-03T15:30:00+00:00", "*/7 * * * *"),
            ("Australia/Lord_Howe", "2026-10-03T15:30:00+00:00", "0 * * * *"),
            ("Australia/Lord_Howe", "2026-10-03T15:30:00+00:00", "30 2 * * *"),
            ("America/Santiago", "2026-04-05T03:00:00+00:00", "* * * * *"),
            ("America/Santiago", "2026-04-05T03:00:00+00:00", "*/7 * * * *"),
            ("America/Santiago", "2026-04-05T03:00:00+00:00", "0 * * * *"),
            ("America/Santiago", "2026-04-05T03:00:00+00:00", "45 23 * * *"),
            ("America/Santiago", "2026-09-06T04:00:00+00:00", "* * * * *"),
            ("America/Santiago", "2026-09-06T04:00:00+00:00", "*/7 * * * *"),
            ("America/Santiago", "2026-09-06T04:00:00+00:00", "0 * * * *"),
            ("America/Santiago", "2026-09-06T04:00:00+00:00", "0 0 * * *"),
        ],
    )
    async def test_refill_near_transition_matches_scheduled_series(
        self, timezone: str, transition: str, cron: str
    ):
        """A scheduler refill from any instant near a transition returns exactly
        the remaining dates of the series scheduled before it."""
        schedule = CronSchedule(cron=cron, timezone=timezone)
        transition_at = datetime.fromisoformat(transition)
        low = transition_at - timedelta(hours=3)
        high = transition_at + timedelta(hours=3)
        series = await schedule.get_dates(start=low - timedelta(hours=1), end=high)

        refill = low
        while refill <= high:
            dates = await schedule.get_dates(start=refill, end=high)
            assert [date.timestamp() for date in dates] == [
                date.timestamp()
                for date in series
                if date.timestamp() >= refill.timestamp()
            ], f"refill at {refill.isoformat()}"
            refill += timedelta(minutes=7)

    @pytest.mark.parametrize(
        "timezone, start, expected",
        [
            (
                "Europe/Berlin",
                "2026-10-25T02:00:00+01:00",
                "2026-10-25T03:00:00+01:00",
            ),
            (
                "Australia/Lord_Howe",
                "2026-04-05T01:30:00+10:30",
                "2026-04-05T02:00:00+10:30",
            ),
        ],
    )
    async def test_second_fold_seek_preserves_candidate_budget(
        self, timezone: str, start: str, expected: str
    ):
        """An every-second cron skips a fold without exhausting its candidate budget."""
        schedule = CronSchedule(cron="* * * * * *", timezone=timezone)
        dates = await schedule.get_dates(
            n=MAX_ITERATIONS, start=datetime.fromisoformat(start)
        )
        expected_start = datetime.fromisoformat(expected)

        assert len(dates) == MAX_ITERATIONS
        assert [date.timestamp() for date in dates] == [
            expected_start.timestamp() + second for second in range(MAX_ITERATIONS)
        ]

    @pytest.mark.parametrize(
        "cron, timezone, start_text, expected_first",
        [
            (
                "0 * * * *",
                "America/New_York",
                "2018-11-04T01:00:00",
                "2018-11-04T07:00:00+00:00",
            ),
            (
                "* * * * *",
                "America/New_York",
                "2018-11-04T01:30:00",
                "2018-11-04T07:00:00+00:00",
            ),
            (
                "* * * * *",
                "America/New_York",
                "2018-11-04T01:30:00.500000",
                "2018-11-04T07:00:00+00:00",
            ),
            (
                "30 2 * * *",
                "Europe/Berlin",
                "2026-10-25T02:15:00",
                "2026-10-26T01:30:00+00:00",
            ),
            (
                "30 2 * * *",
                "Europe/Berlin",
                "2026-10-25T02:30:00",
                "2026-10-26T01:30:00+00:00",
            ),
            (
                "30 2 * * *",
                "Europe/Berlin",
                "2026-10-25T02:30:00.000001",
                "2026-10-26T01:30:00+00:00",
            ),
            (
                "30 2 * * *",
                "Europe/Berlin",
                "2026-10-25T02:45:00",
                "2026-10-26T01:30:00+00:00",
            ),
        ],
    )
    async def test_cron_second_fold_start_bounds(
        self, cron: str, timezone: str, start_text: str, expected_first: str
    ):
        start = datetime.fromisoformat(start_text).replace(
            tzinfo=ZoneInfo(timezone), fold=1
        )
        schedule = CronSchedule(cron=cron, timezone=timezone)
        start_utc = start.astimezone(ZoneInfo("UTC"))
        expected = datetime.fromisoformat(expected_first)

        dates = await schedule.get_dates(n=3, start=start)

        assert dates[0].astimezone(ZoneInfo("UTC")) == expected
        assert all(value.timestamp() >= start.timestamp() for value in dates)
        assert len({value.timestamp() for value in dates}) == 3
        end = start_utc + timedelta(minutes=20)
        bounded = await schedule.get_dates(start=start, end=end)
        assert bool(bounded) == (expected <= end)
        assert all(
            start_utc <= value.astimezone(ZoneInfo("UTC")) <= end for value in bounded
        )

    async def test_cron_schedule_hourly_daylight_savings_time_forward(self):
        """
        On 3/11/2018, at 2am, America/New_York switched clocks forward an hour.
        """
        dt = datetime(2018, 3, 10, 23, tzinfo=ZoneInfo("America/New_York"))
        s = CronSchedule(cron="0 * * * *", timezone="America/New_York")
        dates = await s.get_dates(n=5, start=dt)

        # skip 2am
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            23,
            0,
            1,
            3,
            4,
        ]
        # constant hourly clock in utc time
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [4, 5, 6, 7, 8]

    async def test_cron_schedule_hourly_daylight_savings_time_backward(self):
        """
        11/4/2018, at 2am, America/New_York switched clocks back an hour.
        """
        dt = datetime(2018, 11, 3, 23, tzinfo=ZoneInfo("America/New_York"))
        s = CronSchedule(cron="0 * * * *", timezone="America/New_York")
        dates = await s.get_dates(n=5, start=dt)

        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            23,
            0,
            1,
            2,
            3,
        ]

        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [3, 4, 5, 7, 8]

    async def test_cron_schedule_daily_start_daylight_savings_time_forward(self):
        """
        On 3/11/2018, at 2am, America/New_York switched clocks forward an hour.

        Confirm that a clock for 9am America/New_York stays 9am through the switch.
        """
        dt = datetime(2018, 3, 8, 9, tzinfo=ZoneInfo("America/New_York"))
        s = CronSchedule(cron="0 9 * * *", timezone="America/New_York")
        dates = await s.get_dates(n=5, start=dt)

        # constant 9am start
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            9,
            9,
            9,
            9,
            9,
        ]
        # utc time shifts
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [
            14,
            14,
            14,
            13,
            13,
        ]

    async def test_cron_schedule_daily_start_daylight_savings_time_backward(self):
        """
        On 11/4/2018, at 2am, America/New_York switched clocks back an hour.

        Confirm that a clock for 9am America/New_York stays 9am through the switch.
        """
        dt = datetime(2018, 11, 1, 9, tzinfo=ZoneInfo("America/New_York"))
        s = CronSchedule(cron="0 9 * * *", timezone="America/New_York")
        dates = await s.get_dates(n=5, start=dt)

        # constant 9am start
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            9,
            9,
            9,
            9,
            9,
        ]
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [
            13,
            13,
            13,
            14,
            14,
        ]

    async def test_cron_schedule_handles_scheduling_near_dst_boundary(self):
        """
        Regression test for  https://github.com/PrefectHQ/nebula/issues/4048
        `croniter` does not generate expected schedules when given a start
        time on the day DST occurs but before the time shift actually happens.
        Daylight savings occurs at 2023-03-12T02:00:00-05:00 and clocks jump
        ahead to 2023-03-12T03:00:00-04:00. The timestamp below is in the 2-hour
        window where it is 2023-03-12, but the DST shift has not yet occurred.
        """
        dt = datetime(2023, 3, 12, 5, 10, 2, tzinfo=ZoneInfo("UTC"))
        s = CronSchedule(cron="10 0 * * *", timezone="America/Montreal")
        dates = await s.get_dates(n=5, start=dt)

        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            0,
            0,
            0,
            0,
            0,
        ]
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [4, 4, 4, 4, 4]


class TestRRuleScheduleDaylightSavingsTime:
    async def test_rrule_schedule_hourly_daylight_savings_time_forward_with_UTC(
        self,
    ):
        """
        On 3/11/2018, at 2am, America/New_York switched clocks forward an hour.
        """
        dt = datetime(2018, 3, 11, 4, tzinfo=ZoneInfo("UTC"))
        s = RRuleSchedule.from_rrule(rrule.rrule(rrule.HOURLY, dtstart=dt))
        dates = await s.get_dates(n=5, start=dt)
        assert dates[0].tzname() == "UTC"
        # skip 2am
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            23,
            0,
            1,
            3,
            4,
        ]
        # constant hourly clock in utc time
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [4, 5, 6, 7, 8]

    async def test_rrule_schedule_hourly_daylight_savings_time_forward(self):
        """
        On 3/11/2018, at 2am, America/New_York switched clocks forward an hour.
        """
        dt = datetime(2018, 3, 10, 23, tzinfo=ZoneInfo("America/New_York"))
        s = RRuleSchedule.from_rrule(rrule.rrule(rrule.HOURLY, dtstart=dt))
        dates = await s.get_dates(n=5, start=dt)
        # skip 2am
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            23,
            0,
            1,
            3,
            4,
        ]
        # constant hourly clock in utc time
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [4, 5, 6, 7, 8]

    async def test_rrule_schedule_hourly_daylight_savings_time_backward(self):
        """
        11/4/2018, at 2am, America/New_York switched clocks back an hour.
        """
        dt = datetime(2018, 11, 3, 23, tzinfo=ZoneInfo("America/New_York"))
        s = RRuleSchedule.from_rrule(rrule.rrule(rrule.HOURLY, dtstart=dt))
        dates = await s.get_dates(n=5, start=dt)
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            23,
            0,
            1,
            2,
            3,
        ]
        # skips an hour UTC - note rrule clocks skip the "6"
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [3, 4, 5, 7, 8]

    async def test_rrule_schedule_daily_start_daylight_savings_time_forward(self):
        """
        On 3/11/2018, at 2am, America/New_York switched clocks forward an hour.

        Confirm that a clock for 9am America/New_York stays 9am through the switch.
        """
        dt = datetime(2018, 3, 8, 9, tzinfo=ZoneInfo("America/New_York"))
        s = RRuleSchedule.from_rrule(rrule.rrule(rrule.DAILY, dtstart=dt))

        dates = await s.get_dates(n=5, start=dt)
        # constant 9am start
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            9,
            9,
            9,
            9,
            9,
        ]
        # utc time shifts
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [
            14,
            14,
            14,
            13,
            13,
        ]

    async def test_rrule_schedule_daily_start_daylight_savings_time_backward(self):
        """
        On 11/4/2018, at 2am, America/New_York switched clocks back an hour.

        Confirm that a clock for 9am America/New_York stays 9am through the switch.
        """
        dt = datetime(2018, 11, 1, 9, tzinfo=ZoneInfo("America/New_York"))
        s = RRuleSchedule.from_rrule(rrule.rrule(rrule.DAILY, dtstart=dt))
        dates = await s.get_dates(n=5, start=dt)
        # constant 9am start
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            9,
            9,
            9,
            9,
            9,
        ]
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [
            13,
            13,
            13,
            14,
            14,
        ]

    async def test_rrule_schedule_daily_start_daylight_savings_time_backward_utc(self):
        """
        On 11/4/2018, at 2am, America/New_York switched clocks back an hour.

        Confirm that a clock for 9am UTC stays 9am through the switch.
        """
        dt = datetime(2018, 11, 1, 9, tzinfo=ZoneInfo("UTC"))
        s = RRuleSchedule.from_rrule(rrule.rrule(rrule.DAILY, dtstart=dt))
        dates = await s.get_dates(n=5, start=dt)
        # constant 9am start
        assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [
            5,
            5,
            5,
            4,
            4,
        ]
        assert [d.astimezone(ZoneInfo("UTC")).hour for d in dates] == [9, 9, 9, 9, 9]

    @pytest.mark.parametrize(
        "rrule_str, timezone, start, expected",
        [
            (
                "DTSTART:20240308T023000\nRRULE:FREQ=DAILY",
                "America/New_York",
                "2024-03-08T00:00:00-05:00",
                [
                    "2024-03-08T02:30:00-05:00",
                    "2024-03-09T02:30:00-05:00",
                    "2024-03-10T03:30:00-04:00",
                ],
            ),
            (
                "DTSTART:20270327T023000\nRRULE:FREQ=DAILY",
                "Europe/Berlin",
                "2027-03-27T00:00:00+01:00",
                [
                    "2027-03-27T02:30:00+01:00",
                    "2027-03-28T03:30:00+02:00",
                    "2027-03-29T02:30:00+02:00",
                ],
            ),
            (
                "DTSTART:20241005T023000\nRRULE:FREQ=DAILY",
                "Australia/Sydney",
                "2024-10-05T00:00:00+10:00",
                [
                    "2024-10-05T02:30:00+10:00",
                    "2024-10-06T03:30:00+11:00",
                    "2024-10-07T02:30:00+11:00",
                ],
            ),
            (
                "DTSTART:20241005T021500\nRRULE:FREQ=DAILY",
                "Australia/Lord_Howe",
                "2024-10-05T00:00:00+10:30",
                [
                    "2024-10-05T02:15:00+10:30",
                    "2024-10-06T02:45:00+11:00",
                    "2024-10-07T02:15:00+11:00",
                ],
            ),
            (
                "DTSTART:20240907T003000\nRRULE:FREQ=DAILY",
                "America/Santiago",
                "2024-09-07T00:00:00-04:00",
                [
                    "2024-09-07T00:30:00-04:00",
                    "2024-09-08T01:30:00-03:00",
                    "2024-09-09T00:30:00-03:00",
                ],
            ),
            (
                "DTSTART:20240309T003000\nRRULE:FREQ=DAILY",
                "America/Havana",
                "2024-03-09T00:00:00-05:00",
                [
                    "2024-03-09T00:30:00-05:00",
                    "2024-03-10T01:30:00-04:00",
                    "2024-03-11T00:30:00-04:00",
                ],
            ),
            (
                "DTSTART:20111223T120000\nRRULE:FREQ=WEEKLY;BYDAY=FR",
                "Pacific/Apia",
                "2011-12-31T00:00:00+14:00",
                [
                    "2011-12-31T12:00:00+14:00",
                    "2012-01-06T12:00:00+14:00",
                    "2012-01-13T12:00:00+14:00",
                ],
            ),
        ],
    )
    async def test_rrule_spring_forward_gap_resolution(
        self, rrule_str: str, timezone: str, start: str, expected: list[str]
    ):
        schedule = RRuleSchedule(rrule=rrule_str, timezone=timezone)
        start_dt = datetime.fromisoformat(start)

        dates = await schedule.get_dates(n=3, start=start_dt)
        gen_dates = list(schedule._get_dates_generator(n=3, start=start_dt))

        assert [d.isoformat() for d in dates] == expected
        assert [d.isoformat() for d in gen_dates] == expected

    @pytest.mark.parametrize(
        "timezone, day",
        [("Europe/Berlin", "2027-03-28"), ("America/New_York", "2024-03-10")],
    )
    @pytest.mark.parametrize(
        "start_time, end_time, expected_shift",
        [
            ("00:00:00", "04:00:00", True),
            ("01:45:00", "04:00:00", True),
            ("03:00:00", "03:20:00", False),
            ("03:00:00", "03:30:00", True),
            ("03:30:00", "04:00:00", True),
            ("03:30:00.000001", "04:00:00", False),
            ("04:00:00", "05:00:00", False),
        ],
    )
    async def test_rrule_gap_shifted_start_and_end_bounds(
        self,
        timezone: str,
        day: str,
        start_time: str,
        end_time: str,
        expected_shift: bool,
    ):
        zone = ZoneInfo(timezone)
        dtstart_day = (datetime.fromisoformat(day) - timedelta(days=2)).strftime(
            "%Y%m%d"
        )
        schedule = RRuleSchedule(
            rrule=f"DTSTART:{dtstart_day}T023000\nRRULE:FREQ=DAILY",
            timezone=timezone,
        )
        cron_schedule = CronSchedule(cron="30 2 * * *", timezone=timezone)
        start = datetime.fromisoformat(f"{day}T{start_time}").replace(tzinfo=zone)
        end = datetime.fromisoformat(f"{day}T{end_time}").replace(tzinfo=zone)
        shifted = datetime.fromisoformat(f"{day}T03:30:00").replace(tzinfo=zone)

        dates = await schedule.get_dates(start=start, end=end)
        gen_dates = list(schedule._get_dates_generator(start=start, end=end))
        cron_dates = await cron_schedule.get_dates(start=start, end=end)

        assert dates == ([shifted] if expected_shift else [])
        assert gen_dates == dates
        assert dates == cron_dates

        next_dates = await schedule.get_dates(n=2, start=start)
        next_day = (shifted + timedelta(days=1)).replace(hour=2)
        assert next_dates[0] == (shifted if start <= shifted else next_day)
        assert all(value.timestamp() >= start.timestamp() for value in next_dates)

    @pytest.mark.parametrize(
        "start_iso",
        [
            "2024-10-06T00:00:00+10:30",
            "2024-10-06T02:30:00+11:00",
        ],
    )
    async def test_rrule_gap_preserves_utc_order(self, start_iso: str):
        schedule = RRuleSchedule(
            rrule="DTSTART:20241005T022000\nRRULE:FREQ=DAILY;BYHOUR=2;BYMINUTE=20,40",
            timezone="Australia/Lord_Howe",
        )
        start = datetime.fromisoformat(start_iso)
        expected = [
            "2024-10-06T02:40:00+11:00",
            "2024-10-06T02:50:00+11:00",
            "2024-10-07T02:20:00+11:00",
        ]

        gen_dates = list(schedule._get_dates_generator(n=3, start=start))
        assert [d.isoformat() for d in gen_dates] == expected
        assert [d.isoformat() for d in await schedule.get_dates(n=1, start=start)] == [
            expected[0]
        ]
        assert [
            d.isoformat()
            for d in await schedule.get_dates(
                start=start, end=datetime.fromisoformat("2024-10-06T02:45:00+11:00")
            )
        ] == [expected[0]]

    async def test_rrule_dtstart_rdate_exdate_spring_forward_and_fallback(self):
        ny = ZoneInfo("America/New_York")

        # DTSTART itself inside a spring-forward gap with finite COUNT=1
        dtstart_gap = RRuleSchedule(
            rrule="DTSTART:20240310T023000\nRRULE:FREQ=DAILY;COUNT=1",
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await dtstart_gap.get_dates(
                n=3, start=datetime(2024, 3, 10, 3, 0, tzinfo=ny)
            )
        ] == ["2024-03-10T03:30:00-04:00"]

        # RDATE inside a spring-forward gap shifts forward
        rdate_gap = RRuleSchedule(
            rrule="DTSTART:20240309T090000\nRRULE:FREQ=DAILY;COUNT=1\nRDATE:20240310T023000",
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await rdate_gap.get_dates(
                n=3, start=datetime(2024, 3, 9, 0, 0, tzinfo=ny)
            )
        ] == [
            "2024-03-09T09:00:00-05:00",
            "2024-03-10T03:30:00-04:00",
        ]

        # EXDATE matching a spring-forward gap occurrence excludes it
        exdate_gap = RRuleSchedule(
            rrule="DTSTART:20240309T023000\nRRULE:FREQ=DAILY;COUNT=3\nEXDATE:20240310T023000",
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await exdate_gap.get_dates(
                n=3, start=datetime(2024, 3, 9, 0, 0, tzinfo=ny)
            )
        ] == [
            "2024-03-09T02:30:00-05:00",
            "2024-03-11T02:30:00-04:00",
        ]

        # Explicit-offset EXDATE matching the resolved post-gap instant also excludes it
        exdate_resolved = RRuleSchedule(
            rrule=(
                "DTSTART:20240309T023000\n"
                "RRULE:FREQ=DAILY;COUNT=3\n"
                "EXDATE:20240310T033000-0400"
            ),
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await exdate_resolved.get_dates(
                n=3, start=datetime(2024, 3, 9, 0, 0, tzinfo=ny)
            )
        ] == [
            "2024-03-09T02:30:00-05:00",
            "2024-03-11T02:30:00-04:00",
        ]

        # Hourly rule excluding 03:00-04:00 must not emit 03:00 from shifted 02:00
        hourly_exdate = RRuleSchedule(
            rrule=(
                "DTSTART:20240310T010000\n"
                "RRULE:FREQ=HOURLY;COUNT=4\n"
                "EXDATE:20240310T030000-0400"
            ),
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await hourly_exdate.get_dates(
                n=4, start=datetime(2024, 3, 10, 1, 0, tzinfo=ny)
            )
        ] == [
            "2024-03-10T01:00:00-05:00",
            "2024-03-10T04:00:00-04:00",
        ]

        # Explicit-offset RDATEs on fall-back repeated hour remain distinct exact instants
        fallback_rdates = RRuleSchedule(
            rrule=(
                "DTSTART:20241103T010000\n"
                "RRULE:FREQ=DAILY;COUNT=1\n"
                "RDATE:20241103T013000-0400,20241103T013000-0500"
            ),
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await fallback_rdates.get_dates(
                n=5, start=datetime(2024, 11, 3, 0, 0, tzinfo=ny)
            )
        ] == [
            "2024-11-03T01:00:00-04:00",
            "2024-11-03T01:30:00-04:00",
            "2024-11-03T01:30:00-05:00",
        ]

    @pytest.mark.parametrize(
        "freq, start_iso, expected_first",
        [
            (
                "MINUTELY",
                "2024-03-10T03:00:00-04:00",
                "2024-03-10T03:00:00-04:00",
            ),
            (
                "SECONDLY",
                "2024-03-10T03:00:00-04:00",
                "2024-03-10T03:00:00-04:00",
            ),
            (
                "SECONDLY",
                "2024-03-10T03:30:00-04:00",
                "2024-03-10T03:30:00-04:00",
            ),
        ],
    )
    async def test_rrule_high_frequency_lookback_does_not_exhaust_max_iterations(
        self, freq: str, start_iso: str, expected_first: str
    ):
        schedule = RRuleSchedule(
            rrule=f"DTSTART:20240310T000000\nRRULE:FREQ={freq}",
            timezone="America/New_York",
        )
        start = datetime.fromisoformat(start_iso)

        dates = await schedule.get_dates(n=3, start=start)
        assert len(dates) == 3
        assert dates[0].isoformat() == expected_first

    async def test_rrule_secondly_backfill_at_spring_forward_not_truncated(self):
        schedule = RRuleSchedule(
            rrule="DTSTART:20240310T000000\nRRULE:FREQ=SECONDLY",
            timezone="America/New_York",
        )
        start = datetime.fromisoformat("2024-03-10T03:00:00-04:00")

        dates = await schedule.get_dates(n=1000, start=start)
        assert len(dates) == 1000
        assert dates[0].isoformat() == "2024-03-10T03:00:00-04:00"
        assert dates[-1].isoformat() == "2024-03-10T03:16:39-04:00"

    async def test_rrule_gap_does_not_collide_with_explicit_pre_gap_rdate_or_exdate(
        self,
    ):
        ny = ZoneInfo("America/New_York")

        # An unresolved 02:30 gap occurrence has the same dateutil instant as
        # 01:30-05:00; resolving before rruleset deduplication preserves both.
        with_rdate = RRuleSchedule(
            rrule=(
                "DTSTART:20240310T023000\n"
                "RRULE:FREQ=DAILY;COUNT=1\n"
                "RDATE:20240310T013000-0500"
            ),
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await with_rdate.get_dates(
                n=3, start=datetime(2024, 3, 10, 0, 0, tzinfo=ny)
            )
        ] == [
            "2024-03-10T01:30:00-05:00",
            "2024-03-10T03:30:00-04:00",
        ]

        # Explicit pre-gap EXDATE at 01:30-05:00 must not exclude the shifted 03:30-04:00.
        with_pre_gap_exdate = RRuleSchedule(
            rrule=(
                "DTSTART:20240309T023000\n"
                "RRULE:FREQ=DAILY;COUNT=3\n"
                "EXDATE:20240310T013000-0500"
            ),
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await with_pre_gap_exdate.get_dates(
                n=3, start=datetime(2024, 3, 9, 0, 0, tzinfo=ny)
            )
        ] == [
            "2024-03-09T02:30:00-05:00",
            "2024-03-10T03:30:00-04:00",
            "2024-03-11T02:30:00-04:00",
        ]

        # Nominal gap EXDATE on an hourly schedule excludes only the gap occurrence,
        # not the distinct 03:30-04:00 occurrence.
        hourly_nominal_exdate = RRuleSchedule(
            rrule=(
                "DTSTART:20240310T013000\n"
                "RRULE:FREQ=HOURLY;COUNT=4\n"
                "EXDATE:20240310T023000"
            ),
            timezone="America/New_York",
        )
        assert [
            d.isoformat()
            for d in await hourly_nominal_exdate.get_dates(
                n=4, start=datetime(2024, 3, 10, 0, 0, tzinfo=ny)
            )
        ] == [
            "2024-03-10T01:30:00-05:00",
            "2024-03-10T03:30:00-04:00",
            "2024-03-10T04:30:00-04:00",
        ]


class TestCreateRRuleSchedule:
    async def test_rrule_is_required(self):
        with pytest.raises(ValidationError):
            RRuleSchedule()

    async def test_create_from_rrule_str(self):
        assert RRuleSchedule(rrule=RRDaily)

    async def test_create_from_rrule_obj(self):
        s = RRuleSchedule.from_rrule(rrule.rrulestr("FREQ=DAILY"))
        assert "RRULE:FREQ=DAILY" in s.rrule
        s = RRuleSchedule.from_rrule(rrule.rrule(freq=rrule.MONTHLY))
        assert "RRULE:FREQ=MONTHLY" in s.rrule

    async def test_create_from_rrule_obj_reads_timezone(self):
        s = RRuleSchedule.from_rrule(
            rrule.rrule(
                rrule.DAILY,
                dtstart=datetime(2020, 1, 1, tzinfo=ZoneInfo("America/New_York")),
            )
        )
        assert s.timezone == "America/New_York"

    async def test_default_timezone_is_utc(self):
        s = RRuleSchedule(rrule=RRDaily)
        assert s.timezone == "UTC"

    async def test_null_timezone_is_utc(self):
        s = RRuleSchedule(rrule=RRDaily, timezone=None)
        assert s.timezone == "UTC"

        start = datetime(2025, 1, 15, tzinfo=ZoneInfo("UTC"))
        dates = await s.get_dates(2, start=start)
        assert dates == [start, start + timedelta(days=1)]

    async def test_create_with_dtstart(self):
        s = RRuleSchedule(rrule="DTSTART:20210905T000000\nFREQ=DAILY")
        assert "DTSTART:20210905T000000" in str(s.rrule)
        assert s.timezone == "UTC"

    async def test_create_with_timezone(self):
        s = RRuleSchedule(
            rrule="DTSTART:20210101T000000\nFREQ=DAILY", timezone="America/New_York"
        )
        assert s.timezone == "America/New_York"

        # Use a fixed start date to avoid DST-related flakiness
        start = datetime(2025, 1, 15, tzinfo=ZoneInfo("UTC"))
        dates = await s.get_dates(5, start=start)
        assert dates[0].tzinfo.key == "America/New_York"

        expected = [
            datetime(2025, 1, 15, 0, 0, 0, tzinfo=ZoneInfo("America/New_York"))
            + timedelta(days=i)
            for i in range(5)
        ]
        assert dates == expected


class TestRRuleSchedule:
    @pytest.mark.parametrize(
        "start_date",
        [
            datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2021, 2, 2, tzinfo=ZoneInfo("UTC")),
            datetime(2025, 3, 3, tzinfo=ZoneInfo("UTC")),
        ],
    )
    async def test_daily_with_start_date(self, start_date):
        s = RRuleSchedule.from_rrule(rrule.rrule(freq=rrule.DAILY, dtstart=start_date))
        dates = await s.get_dates(5, start=start_date)
        assert dates == [start_date + timedelta(days=i) for i in range(5)]

    @pytest.mark.parametrize(
        "start_date",
        [
            datetime(2018, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime(2021, 2, 2, tzinfo=ZoneInfo("UTC")),
            datetime(2025, 3, 3, tzinfo=ZoneInfo("UTC")),
        ],
    )
    async def test_daily_with_end_date(self, start_date):
        s = RRuleSchedule.from_rrule(rrule.rrule(freq=rrule.DAILY, dtstart=start_date))
        dates = await s.get_dates(
            5, start=start_date, end=start_date + timedelta(days=2, hours=-1)
        )
        assert dates == [start_date + timedelta(days=i) for i in range(2)]

    async def test_rrule_returns_nothing_before_dtstart(self):
        s = RRuleSchedule.from_rrule(
            rrule.rrule(
                freq=rrule.DAILY, dtstart=datetime(2030, 1, 1, tzinfo=ZoneInfo("UTC"))
            )
        )
        dates = await s.get_dates(5, start=datetime(2030, 1, 1, tzinfo=ZoneInfo("UTC")))
        assert dates == [
            datetime(2030, 1, 1, tzinfo=ZoneInfo("UTC")) + timedelta(days=i)
            for i in range(5)
        ]

    async def test_rrule_validates_rrule_str(self):
        # generic validation error
        with pytest.raises(ValidationError):
            RRuleSchedule(rrule="bad rrule string")

        # generic validation error
        with pytest.raises(ValidationError):
            RRuleSchedule(rrule="FREQ=DAILYBAD")

        # informative error when possible
        with pytest.raises(ValidationError):
            RRuleSchedule(rrule="FREQ=DAILYBAD")

    async def test_rrule_max_rrule_len(self):
        start = datetime(2000, 1, 1, tzinfo=ZoneInfo("UTC"))
        s = "RDATE:" + ",".join(
            [
                (start + timedelta(days=i)).strftime("%Y%m%d") + "T000000Z"
                for i in range(365 * 3)
            ]
        )
        assert len(s) > MAX_RRULE_LENGTH
        with pytest.raises(ValidationError):
            RRuleSchedule(rrule=s)

    async def test_rrule_schedule_handles_complex_rrulesets(self):
        s = RRuleSchedule(
            rrule=(
                "DTSTART:19970902T090000\n"
                "RRULE:FREQ=YEARLY;COUNT=2;BYDAY=TU\n"
                "RRULE:FREQ=YEARLY;COUNT=1;BYDAY=TH\n"
            )
        )
        dates_from_1900 = await s.get_dates(
            5, start=datetime(1900, 1, 1, tzinfo=ZoneInfo("UTC"))
        )
        dates_from_2000 = await s.get_dates(
            5, start=datetime(2000, 1, 1, tzinfo=ZoneInfo("UTC"))
        )
        assert len(dates_from_1900) == 3
        assert len(dates_from_2000) == 0

    async def test_rrule_schedule_preserves_and_localizes_rrules(self):
        timezone = "America/New_York"
        s = RRuleSchedule(
            rrule=(
                "DTSTART:19970902T090000\n"
                "rrule:FREQ=YEARLY;COUNT=2;BYDAY=TU\n"
                "RRULE:FREQ=YEARLY;COUNT=1;BYDAY=TH\n"
            ),
            timezone=timezone,
        )
        expected_tzinfo = dateutil.tz.gettz(timezone)
        converted_rruleset = s.to_rrule()
        assert len(converted_rruleset._rrule) == 2
        assert converted_rruleset._rrule[0]._dtstart.tzinfo == expected_tzinfo

    async def test_rrule_schedule_preserves_and_localizes_exrules(self):
        timezone = "America/New_York"
        s = RRuleSchedule(
            rrule=(
                "DTSTART:19970902T090000\n"
                "EXRULE:FREQ=YEARLY;COUNT=2;BYDAY=TU\n"
                "RRULE:FREQ=YEARLY;COUNT=1;BYDAY=TH\n"
            ),
            timezone=timezone,
        )
        expected_tzinfo = dateutil.tz.gettz(timezone)
        converted_rruleset = s.to_rrule()
        assert len(converted_rruleset._rrule) == 1
        assert len(converted_rruleset._exrule) == 1
        assert converted_rruleset._exrule[0]._dtstart.tzinfo == expected_tzinfo

    async def test_rrule_schedule_preserves_and_localizes_rdates(self):
        timezone = "America/New_York"
        s = RRuleSchedule(
            rrule="RDATE:20221012T134000Z,20221012T230000Z,20221013T120000Z,20221014T120000Z,20221015T120000Z",
            timezone=timezone,
        )
        expected_tzinfo = dateutil.tz.gettz(timezone)
        converted_rruleset = s.to_rrule()
        assert len(converted_rruleset._rdate) == 5
        assert len(converted_rruleset._exdate) == 0
        assert all(rd.tzinfo == expected_tzinfo for rd in converted_rruleset._rdate)

    async def test_rrule_schedule_preserves_and_localizes_exdates(self):
        timezone = "America/New_York"
        s = RRuleSchedule(
            rrule="EXDATE:20221012T134000Z,20221012T230000Z,20221013T120000Z,20221014T120000Z,20221015T120000Z",
            timezone=timezone,
        )
        expected_tzinfo = dateutil.tz.gettz(timezone)
        converted_rruleset = s.to_rrule()
        assert len(converted_rruleset._rdate) == 0
        assert len(converted_rruleset._exdate) == 5
        assert all(rd.tzinfo == expected_tzinfo for rd in converted_rruleset._exdate)

    async def test_serialization_preserves_rrules_rdates_exrules_exdates(self):
        dt_nyc = datetime(2018, 1, 11, 4, tzinfo=ZoneInfo("America/New_York"))
        last_leap_year = datetime(2020, 2, 29, tzinfo=ZoneInfo("America/New_York"))
        next_leap_year = datetime(2024, 2, 29, tzinfo=ZoneInfo("America/New_York"))
        rrset = rrule.rruleset(cache=True)
        rrset.rrule(rrule.rrule(rrule.HOURLY, count=10, dtstart=dt_nyc))
        rrset.exrule(rrule.rrule(rrule.DAILY, count=10, dtstart=dt_nyc))
        rrset.rdate(last_leap_year)
        rrset.exdate(next_leap_year)

        expected_tzinfo = dateutil.tz.gettz("America/New_York")
        serialized_schedule = RRuleSchedule.from_rrule(rrset)
        roundtrip_rruleset = serialized_schedule.to_rrule()

        # assert string serialization preserves all rruleset components
        assert len(roundtrip_rruleset._rrule) == 1
        assert len(roundtrip_rruleset._exrule) == 1
        assert len(roundtrip_rruleset._rdate) == 1
        assert len(roundtrip_rruleset._exdate) == 1

        # assert rruleset localizes all rruleset components
        assert roundtrip_rruleset._rrule[0]._dtstart.tzinfo == expected_tzinfo
        assert roundtrip_rruleset._exrule[0]._dtstart.tzinfo == expected_tzinfo
        assert roundtrip_rruleset._rdate[0].tzinfo == expected_tzinfo
        assert roundtrip_rruleset._exdate[0].tzinfo == expected_tzinfo

    async def test_serialization_preserves_rdate_and_exdate_in_another_timezone(
        self,
    ):
        dt_nyc = datetime(2024, 3, 1, 9, tzinfo=ZoneInfo("America/New_York"))
        rrset = rrule.rruleset(cache=True)
        rrset.rrule(rrule.rrule(rrule.DAILY, count=3, dtstart=dt_nyc))
        # 9 AM New York on 2024-03-02 and 2024-03-20, given in UTC
        rrset.exdate(datetime(2024, 3, 2, 14, tzinfo=ZoneInfo("UTC")))
        rrset.rdate(datetime(2024, 3, 20, 13, tzinfo=ZoneInfo("UTC")))

        roundtrip_rruleset = RRuleSchedule.from_rrule(rrset).to_rrule()

        assert list(roundtrip_rruleset) == list(rrset)

    @pytest.mark.parametrize("method", ["rdate", "exdate"])
    async def test_serialization_keeps_second_occurrence_of_repeated_hour(self, method):
        utc = ZoneInfo("UTC")
        # the first 01:30 in New York on 2024-11-03
        first = datetime(2024, 11, 3, 5, 30, tzinfo=utc)
        # the second 01:30, after falling back from EDT to EST
        second = datetime(2024, 11, 3, 6, 30, tzinfo=utc)
        rrset = rrule.rruleset(cache=True)
        rrset.rrule(
            rrule.rrule(
                rrule.DAILY,
                count=1,
                dtstart=first.astimezone(ZoneInfo("America/New_York")),
            )
        )
        getattr(rrset, method)(second)

        schedule = RRuleSchedule.from_rrule(rrset)
        dates = await schedule.get_dates(n=5, start=datetime(2024, 11, 1, tzinfo=utc))

        expected = [first, second] if method == "rdate" else [first]
        assert [dt.astimezone(utc) for dt in schedule.to_rrule()] == expected
        assert [dt.astimezone(utc) for dt in dates] == expected

    async def test_rrule_schedule_rejects_rrulesets_with_many_dtstart_timezones(self):
        dt_nyc = datetime(2018, 1, 11, 4, tzinfo=ZoneInfo("America/New_York"))
        dt_chicago = datetime(2018, 1, 11, 3, tzinfo=ZoneInfo("America/Chicago"))
        rrset = rrule.rruleset(cache=True)
        rrset.rrule(rrule.rrule(rrule.HOURLY, count=10, dtstart=dt_nyc))
        rrset.rrule(rrule.rrule(rrule.HOURLY, count=10, dtstart=dt_chicago))

        with pytest.raises(ValueError, match="too many dtstart timezones"):
            RRuleSchedule.from_rrule(rrset)

    async def test_rrule_schedule_rejects_rrulesets_with_many_dtstarts(self):
        dt_1 = datetime(2018, 1, 11, 4, tzinfo=ZoneInfo("America/New_York"))
        dt_2 = datetime(2018, 2, 11, 4, tzinfo=ZoneInfo("America/New_York"))
        rrset = rrule.rruleset(cache=True)
        rrset.rrule(rrule.rrule(rrule.HOURLY, count=10, dtstart=dt_1))
        rrset.rrule(rrule.rrule(rrule.HOURLY, count=10, dtstart=dt_2))

        with pytest.raises(ValueError, match="too many dtstarts"):
            RRuleSchedule.from_rrule(rrset)

    async def test_rrule_from_str(self):
        # create a schedule from an RRule object
        s1 = RRuleSchedule.from_rrule(
            rrule.rrule(
                freq=rrule.DAILY,
                count=5,
                dtstart=datetime.now(ZoneInfo("UTC")) + timedelta(hours=1),
            )
        )
        assert isinstance(s1.rrule, str)
        assert s1.rrule.endswith("RRULE:FREQ=DAILY;COUNT=5")

        # create a schedule from the equivalent RRule string
        s2 = RRuleSchedule(rrule=s1.rrule)

        dts1 = await s1.get_dates(n=10)
        dts2 = await s2.get_dates(n=10)
        assert dts1 == dts2
        assert len(dts1) == 5

    async def test_rrule_validates_rrule_obj(self):
        with pytest.raises(ValueError, match="(Invalid RRule object)"):
            RRuleSchedule.from_rrule("bad rrule")

    @pytest.mark.parametrize(
        "rrule_obj,rrule_str,expected_dts",
        [
            # Every third year (INTERVAL) on the first Tuesday (BYDAY) after a Monday (BYMONTHDAY) in October.
            (
                rrule.rrule(
                    rrule.YEARLY,
                    dt,
                    interval=3,
                    bymonth=10,
                    byweekday=rrule.TU,
                    bymonthday=(2, 3, 4, 5, 6, 7, 8),
                ),
                "DTSTART:20200101T000000\nRRULE:FREQ=YEARLY;INTERVAL=3;BYMONTH=10;BYMONTHDAY=2,3,4,5,6,7,8;BYDAY=TU",
                [
                    datetime(2020, 10, 6, 0, 0, tzinfo=ZoneInfo("UTC")),
                    datetime(2023, 10, 3, 0, 0, tzinfo=ZoneInfo("UTC")),
                    datetime(2026, 10, 6, 0, 0, tzinfo=ZoneInfo("UTC")),
                ],
            ),
            # every minute
            (
                rrule.rrule(rrule.MINUTELY, dt),
                "DTSTART:20200101T000000\nRRULE:FREQ=MINUTELY",
                [
                    dt + timedelta(minutes=0),
                    dt + timedelta(minutes=1),
                    dt + timedelta(minutes=2),
                ],
            ),
            # last weekday of every other month
            (
                rrule.rrule(
                    rrule.MONTHLY,
                    dt,
                    interval=2,
                    byweekday=(rrule.MO, rrule.TU, rrule.WE, rrule.TH, rrule.FR),
                    bysetpos=-1,
                ),
                "DTSTART:20200101T000000\nRRULE:FREQ=MONTHLY;INTERVAL=2;BYSETPOS=-1;BYDAY=MO,TU,WE,TH,FR",
                [
                    datetime(2020, 1, 31, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 3, 31, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 5, 29, tzinfo=ZoneInfo("UTC")),
                ],
            ),
            # Every weekday (BYDAY) for the next 8 weekdays (COUNT).
            (
                rrule.rrule(
                    rrule.DAILY,
                    dt,
                    byweekday=(rrule.MO, rrule.TU, rrule.WE, rrule.TH, rrule.FR),
                    count=8,
                ),
                "DTSTART:20200101T000000\nRRULE:FREQ=DAILY;COUNT=8;BYDAY=MO,TU,WE,TH,FR",
                [
                    datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 1, 2, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 1, 3, tzinfo=ZoneInfo("UTC")),
                ],
            ),
            # Every three weeks on Sunday until 9/23/2021
            (
                rrule.rrule(
                    rrule.WEEKLY,
                    dt,
                    byweekday=rrule.SU,
                    interval=3,
                    until=datetime(2021, 9, 23, tzinfo=ZoneInfo("UTC")),
                ),
                "DTSTART:20200101T000000\nRRULE:FREQ=WEEKLY;INTERVAL=3;UNTIL=20210923T000000;BYDAY=SU",
                [
                    datetime(2020, 1, 5, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 1, 26, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 2, 16, tzinfo=ZoneInfo("UTC")),
                ],
            ),
            # every week at 9:13:54
            (
                rrule.rrule(rrule.WEEKLY, dt, byhour=9, byminute=13, bysecond=54),
                "DTSTART:20200101T000000\nRRULE:FREQ=WEEKLY;BYHOUR=9;BYMINUTE=13;BYSECOND=54",
                [
                    datetime(2020, 1, 1, 9, 13, 54, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 1, 8, 9, 13, 54, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 1, 15, 9, 13, 54, tzinfo=ZoneInfo("UTC")),
                ],
            ),
            # every year on the 7th and 16th week, on the first weekday
            (
                rrule.rrule(rrule.YEARLY, dt, byweekno=(7, 16), byweekday=rrule.WE),
                "DTSTART:20200101T000000\nRRULE:FREQ=YEARLY;BYWEEKNO=7,16;BYDAY=WE",
                [
                    datetime(2020, 2, 12, tzinfo=ZoneInfo("UTC")),
                    datetime(2020, 4, 15, tzinfo=ZoneInfo("UTC")),
                    datetime(2021, 2, 17, tzinfo=ZoneInfo("UTC")),
                ],
            ),
        ],
    )
    async def test_rrule(self, rrule_obj, rrule_str, expected_dts):
        s = RRuleSchedule.from_rrule(rrule_obj)
        assert s.model_dump()["rrule"] == rrule_str
        dates = await s.get_dates(n=3, start=dt)
        assert dates == expected_dts

    async def test_rrule_with_count(self):
        # Every weekday (BYDAY) for the next 8 weekdays (COUNT).
        s = RRuleSchedule.from_rrule(
            rrule.rrule(
                rrule.DAILY,
                dt,
                byweekday=(rrule.MO, rrule.TU, rrule.WE, rrule.TH, rrule.FR),
                count=8,
            )
        )
        assert (
            s.model_dump()["rrule"]
            == "DTSTART:20200101T000000\nRRULE:FREQ=DAILY;COUNT=8;BYDAY=MO,TU,WE,TH,FR"
        )
        dates = await s.get_dates(n=100, start=dt)
        assert dates == [
            dt + timedelta(days=0),
            dt + timedelta(days=1),
            dt + timedelta(days=2),
            dt + timedelta(days=5),
            dt + timedelta(days=6),
            dt + timedelta(days=7),
            dt + timedelta(days=8),
            dt + timedelta(days=9),
        ]


@pytest.fixture
async def weekly_on_friday() -> RRuleSchedule:
    return RRuleSchedule(rrule="FREQ=WEEKLY;INTERVAL=1;BYDAY=FR", timezone="UTC")


async def test_unanchored_rrule_schedules_are_idempotent(
    weekly_on_friday: RRuleSchedule,
):
    """Regression test for an issue discovered in Prefect Cloud, where a schedule with
    an RRULE that didn't anchor to a specific time was being rescheduled every time the
    scheduler loop picked it up.  This is because when a user does not provide a DTSTART
    in their rule, then the current time is assumed to be the DTSTART.

    This test confirms the behavior when a user does _not_ provide a DTSTART.
    """
    start = datetime(2023, 6, 8, tzinfo=ZoneInfo("UTC"))
    end = start + timedelta(days=21)

    assert start.weekday() == 3

    first_set = await weekly_on_friday.get_dates(
        n=3,
        start=start,
        end=end,
    )

    # Sleep long enough that a full second definitely ticks over, because the RRULE
    # precision is only to the second.
    await asyncio.sleep(1.1)

    second_set = await weekly_on_friday.get_dates(
        n=3,
        start=start,
        end=end,
    )

    assert first_set == second_set

    assert [dt.date() for dt in first_set] == [
        date(2023, 6, 9),
        date(2023, 6, 16),
        date(2023, 6, 23),
    ]
    for date_obj in first_set:
        assert date_obj.weekday() == 4


@pytest.fixture
async def weekly_at_1pm_fridays() -> RRuleSchedule:
    return RRuleSchedule(
        rrule="DTSTART:20230608T130000\nFREQ=WEEKLY;INTERVAL=1;BYDAY=FR",
        timezone="UTC",
    )


async def test_rrule_schedules_can_have_embedded_anchors(
    weekly_at_1pm_fridays: RRuleSchedule,
):
    """Regression test for an issue discovered in Prefect Cloud, where a schedule with
    an RRULE that didn't anchor to a specific time was being rescheduled every time the
    scheduler loop picked it up.  This is because when a user does not provide a DTSTART
    in their rule, then the current time is assumed to be the DTSTART.

    This case confirms that if a user provides an alternative DTSTART it will be
    respected.
    """
    start = datetime(2023, 6, 8, tzinfo=ZoneInfo("UTC"))
    end = start + timedelta(days=21)

    assert start.weekday() == 3

    first_set = await weekly_at_1pm_fridays.get_dates(
        n=3,
        start=start,
        end=end,
    )

    # Sleep long enough that a full second definitely ticks over, because the RRULE
    # precision is only to the second.
    await asyncio.sleep(1.1)

    second_set = await weekly_at_1pm_fridays.get_dates(
        n=3,
        start=start,
        end=end,
    )

    assert first_set == second_set

    assert first_set == [
        datetime(2023, 6, 9, 13, tzinfo=ZoneInfo("UTC")),
        datetime(2023, 6, 16, 13, tzinfo=ZoneInfo("UTC")),
        datetime(2023, 6, 23, 13, tzinfo=ZoneInfo("UTC")),
    ]
    for date_obj in first_set:
        assert date_obj.weekday() == 4


async def test_rrule_get_dates_falls_back_to_zoneinfo_when_dateutil_gettz_returns_none(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(dateutil.tz, "gettz", lambda _: None)

    schedule = RRuleSchedule(
        rrule="DTSTART:20260101T090000\nRRULE:FREQ=DAILY;COUNT=3",
        timezone="America/New_York",
    )
    start = datetime(2026, 1, 1, 0, 0, tzinfo=ZoneInfo("America/New_York"))
    dates = await schedule.get_dates(n=3, start=start)

    assert len(dates) == 3
    assert [d.astimezone(ZoneInfo("America/New_York")).hour for d in dates] == [9, 9, 9]
