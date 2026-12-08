import asyncio
import datetime as datetime_module
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, tzinfo
from itertools import takewhile
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import dateutil.rrule
import pytest

import prefect._internal.schemas.validators as validators_module
import prefect.server.models.deployments as deployments_module
from prefect._internal.schemas.validators import (
    normalize_rrule_string,
    validate_rrule_string,
)
from prefect.client.schemas.actions import (
    DeploymentScheduleCreate as ClientDeploymentScheduleCreate,
)
from prefect.client.schemas.schedules import RRuleSchedule as ClientRRuleSchedule
from prefect.server.models.deployments import (
    _active_states,  # pyright: ignore[reportPrivateUsage]
    _without_generated_dtstart,  # pyright: ignore[reportPrivateUsage]
)
from prefect.server.schemas.actions import (
    DeploymentScheduleCreate as ServerDeploymentScheduleCreate,
)
from prefect.server.schemas.core import DeploymentSchedule
from prefect.server.schemas.schedules import RRuleSchedule as ServerRRuleSchedule
from prefect.types._datetime import create_datetime_instance

SECONDLY_WITH_EXDATE = (
    "RRULE:FREQ=SECONDLY;UNTIL=20300101T000000Z\nEXDATE:20200102T000000Z"
)


@pytest.fixture
def bounded_rrule_iterations(monkeypatch: pytest.MonkeyPatch) -> None:
    original_iter = dateutil.rrule.rrule._iter  # pyright: ignore[reportPrivateUsage]
    iterations = 0

    def bounded_iter(rule: dateutil.rrule.rrule) -> Iterator[datetime]:
        nonlocal iterations
        for occurrence in original_iter(rule):
            iterations += 1
            assert iterations <= 10_000, "dateutil scanned 10,000 recurrence dates"
            yield occurrence

    monkeypatch.setattr(dateutil.rrule.rrule, "_iter", bounded_iter)


def _freeze_now(monkeypatch: pytest.MonkeyPatch, fixed_now: datetime) -> None:
    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            if tz is None:
                return fixed_now.replace(tzinfo=None)
            return fixed_now.astimezone(tz)

    frozen_datetime = SimpleNamespace(
        **{**vars(datetime_module), "datetime": _FrozenDateTime}
    )
    monkeypatch.setattr(deployments_module, "datetime", frozen_datetime)
    monkeypatch.setattr(validators_module, "datetime", frozen_datetime)


@pytest.mark.parametrize("schedule_class", [ClientRRuleSchedule, ServerRRuleSchedule])
@pytest.mark.parametrize("until", ["20200103T000000Z", "20200103T000000"])
def test_rrule_until_without_explicit_start(
    schedule_class: type[ClientRRuleSchedule | ServerRRuleSchedule], until: str
):
    schedule = schedule_class(rrule=f"FREQ=DAILY;UNTIL={until}")

    assert list(schedule.to_rrule()) == [
        datetime(2020, 1, day, tzinfo=UTC) for day in (1, 2, 3)
    ]


@pytest.mark.parametrize(
    "rule, expected_dtstart",
    [
        ("FREQ=MINUTELY;UNTIL=20300101T000000Z", "DTSTART:20260406T123400Z\n"),
        (
            "FREQ=MINUTELY;INTERVAL=5;UNTIL=20300101T000000Z",
            "DTSTART:20260406T123000Z\n",
        ),
        ("FREQ=DAILY;UNTIL=20200103T000000Z", "DTSTART:20200101T000000Z\n"),
        (
            "RRULE:FREQ=DAILY;UNTIL=20200103T000000Z\nEXDATE:20200102T000000Z",
            "DTSTART:20200101T000000Z\n",
        ),
        (SECONDLY_WITH_EXDATE, "DTSTART:20260406T123456Z\n"),
    ],
)
def test_normalize_rrule_string_utc_until(rule: str, expected_dtstart: str):
    fixed_now = datetime(2026, 4, 6, 12, 34, 56, tzinfo=UTC)

    normalized = normalize_rrule_string(rule, now=fixed_now)

    assert normalized == expected_dtstart + rule
    assert validate_rrule_string(normalized) == normalized


def test_normalize_rrule_string_uses_joint_rrule_and_exrule_period():
    rule = (
        "RRULE:FREQ=SECONDLY;INTERVAL=17;UNTIL=20300101T000000Z\n"
        "EXRULE:FREQ=MINUTELY;INTERVAL=5\n"
        "EXDATE:20200101T000000Z\n"
        "RDATE:20200101T025001Z"
    )
    now = datetime(2020, 1, 1, 3, tzinfo=UTC)

    normalized = normalize_rrule_string(rule, now=now)

    # 17 seconds and 5 minutes align every 85 minutes.
    assert normalized == "DTSTART:20200101T025000Z\n" + rule
    start = datetime(2020, 1, 1, 2, 50, tzinfo=UTC)
    schedule = ServerRRuleSchedule(rrule=normalized)

    dates = asyncio.run(schedule.get_dates(n=3, start=start))

    assert dates == [start + timedelta(seconds=i) for i in (1, 17, 34)]


@pytest.mark.parametrize("schedule_class", [ClientRRuleSchedule, ServerRRuleSchedule])
def test_normalize_rrule_string_utc_until_preserves_local_wall_clock(
    schedule_class: type[ClientRRuleSchedule | ServerRRuleSchedule],
):
    deploy_utc = datetime(2026, 7, 7, 13, 54, tzinfo=UTC)
    rule = "FREQ=MINUTELY;INTERVAL=60;UNTIL=20300101T000000Z"

    normalized = normalize_rrule_string(
        rule, now=deploy_utc, timezone="America/Chicago"
    )

    assert normalized == f"DTSTART:20260707T080000Z\n{rule}"
    schedule = schedule_class(rrule=normalized, timezone="America/Chicago")
    chi = ZoneInfo("America/Chicago")
    start = datetime(2026, 7, 7, 0, 0, tzinfo=chi)
    first_runs = [
        dt.astimezone(chi)
        for dt in schedule.to_rrule().xafter(start, count=3, inc=True)
    ]
    assert [dt.hour for dt in first_runs] == [8, 9, 10]
    assert all(dt.date() == date(2026, 7, 7) for dt in first_runs)


@pytest.mark.parametrize(
    "create_class, schedule_class",
    [
        (ClientDeploymentScheduleCreate, ClientRRuleSchedule),
        (ServerDeploymentScheduleCreate, ServerRRuleSchedule),
    ],
)
@pytest.mark.parametrize(
    "rule", ["FREQ=MINUTELY;UNTIL=20300101T000000Z", SECONDLY_WITH_EXDATE]
)
@pytest.mark.usefixtures("bounded_rrule_iterations")
def test_deployment_schedule_create_normalizes_utc_until_with_bounded_cache(
    create_class: type[ClientDeploymentScheduleCreate | ServerDeploymentScheduleCreate],
    schedule_class: type[ClientRRuleSchedule | ServerRRuleSchedule],
    rule: str,
    monkeypatch: pytest.MonkeyPatch,
):
    fixed_now = datetime(2026, 7, 7, 13, 54, tzinfo=UTC)
    _freeze_now(monkeypatch, fixed_now)

    created = create_class(schedule=schedule_class(rrule=rule))
    assert isinstance(created.schedule, schedule_class)

    first_line = created.schedule.rrule.splitlines()[0]
    assert first_line == "DTSTART:20260707T135400Z"

    rr = created.schedule.to_rrule()
    assert isinstance(rr, (dateutil.rrule.rrule, dateutil.rrule.rruleset))
    upcoming = list(rr.xafter(fixed_now, count=20))
    assert len(upcoming) == 20
    assert len(rr._cache) < 200  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "timezone, fixed_now",
    [
        ("UTC", datetime(2026, 7, 7, 13, 54, tzinfo=UTC)),
        ("America/Chicago", datetime(2026, 7, 7, 13, 54, tzinfo=UTC)),
        ("America/Chicago", datetime(2026, 11, 1, 7, 5, tzinfo=UTC)),
    ],
    ids=["utc", "chicago", "chicago-fall-back"],
)
@pytest.mark.parametrize(
    "rule", ["FREQ=MINUTELY;UNTIL=20300101T000000Z", SECONDLY_WITH_EXDATE]
)
def test_redeploy_preserves_paused_state_for_utc_until_schedule(
    timezone: str, fixed_now: datetime, rule: str, monkeypatch: pytest.MonkeyPatch
):
    _freeze_now(monkeypatch, fixed_now)

    existing_rrule = normalize_rrule_string(
        rule, now=fixed_now - timedelta(minutes=10), timezone=timezone
    )
    existing = DeploymentSchedule(
        schedule=ServerRRuleSchedule(rrule=existing_rrule, timezone=timezone),
        active=False,
    )
    redeployed = ServerDeploymentScheduleCreate(
        schedule=ServerRRuleSchedule(rrule=rule, timezone=timezone)
    )
    assert redeployed.schedule.rrule != existing_rrule

    assert _active_states([redeployed], [existing]) == [False]


def test_without_generated_dtstart_keeps_explicit_utc_dtstart_without_utc_until(
    monkeypatch: pytest.MonkeyPatch,
):
    _freeze_now(monkeypatch, datetime(2026, 7, 7, 13, 54, tzinfo=UTC))
    explicit = "DTSTART:20260406T123000Z\nFREQ=MINUTELY;INTERVAL=5"
    assert _without_generated_dtstart(explicit, "UTC") == explicit


@pytest.mark.parametrize(
    "rule, timezone, start, expected",
    [
        (
            "FREQ=SECONDLY;UNTIL=20300101T000000Z",
            "UTC",
            datetime(2026, 7, 7, 13, 54, 10, tzinfo=UTC),
            [
                datetime(2026, 7, 7, 13, 54, 10, tzinfo=UTC),
                datetime(2026, 7, 7, 13, 54, 11, tzinfo=UTC),
                datetime(2026, 7, 7, 13, 54, 12, tzinfo=UTC),
            ],
        ),
        (
            "FREQ=SECONDLY;INTERVAL=17;UNTIL=20300101T000000Z",
            "America/Chicago",
            datetime(2026, 7, 7, 8, 54, 10, tzinfo=ZoneInfo("America/Chicago")),
            [
                datetime(2026, 7, 7, 8, 54, 11, tzinfo=ZoneInfo("America/Chicago")),
                datetime(2026, 7, 7, 8, 54, 28, tzinfo=ZoneInfo("America/Chicago")),
                datetime(2026, 7, 7, 8, 54, 45, tzinfo=ZoneInfo("America/Chicago")),
            ],
        ),
        (
            "FREQ=SECONDLY;UNTIL=20250101T000000Z",
            "UTC",
            datetime(2026, 7, 7, 13, 54, 10, tzinfo=UTC),
            [],
        ),
    ],
)
@pytest.mark.usefixtures("bounded_rrule_iterations")
@pytest.mark.parametrize(
    "dtstart", ["", "DTSTART:20200101T000000Z\n"], ids=["implicit", "explicit-utc"]
)
def test_secondly_utc_until_get_dates_is_bounded(
    dtstart: str,
    rule: str,
    timezone: str,
    start: datetime,
    expected: list[datetime],
):
    schedule = ServerRRuleSchedule(rrule=dtstart + rule, timezone=timezone)

    dates = asyncio.run(schedule.get_dates(n=3, start=start))

    assert [dt.astimezone(ZoneInfo(timezone)) for dt in dates] == expected


@pytest.mark.usefixtures("bounded_rrule_iterations")
@pytest.mark.parametrize(
    "rule",
    [
        SECONDLY_WITH_EXDATE,
        "DTSTART:20200101T000000Z\n" + SECONDLY_WITH_EXDATE,
        "DTSTART:20200101T000000\n" + SECONDLY_WITH_EXDATE.replace("Z", ""),
    ],
    ids=["implicit", "explicit-utc", "explicit-naive"],
)
def test_secondly_rruleset_with_exdate_get_dates_is_bounded(rule: str):
    start = datetime(2026, 7, 7, 13, 54, tzinfo=UTC)
    schedule = ServerRRuleSchedule(rrule=rule)

    dates = asyncio.run(schedule.get_dates(n=3, start=start))

    assert dates == [start + timedelta(seconds=i) for i in range(3)]


@pytest.mark.usefixtures("bounded_rrule_iterations")
def test_secondly_rruleset_preserves_rdates_and_exdates_in_query_window():
    rule = (
        "RRULE:FREQ=SECONDLY;INTERVAL=3;UNTIL=20300101T000000Z\n"
        "EXDATE:20260706T235957Z,20260707T000000Z,20260707T000006Z\n"
        "RDATE:20260706T235959Z,20260707T000000Z,20260707T000001Z,20260707T000008Z"
    )
    start = datetime(2026, 7, 7, tzinfo=UTC)
    schedule = ServerRRuleSchedule(rrule=rule)

    dates = asyncio.run(schedule.get_dates(n=4, start=start))

    assert dates == [start + timedelta(seconds=i) for i in (1, 3, 8, 9)]


@pytest.mark.parametrize(
    "calendar_rule, expected",
    [
        ("EXRULE:FREQ=DAILY", [2, 4, 6]),
        ("EXRULE:FREQ=WEEKLY;BYDAY=MO", [2, 4, 6]),
        ("RRULE:FREQ=WEEKLY;BYDAY=MO;BYSECOND=1", [0, 1, 2]),
    ],
)
@pytest.mark.usefixtures("bounded_rrule_iterations")
def test_secondly_rruleset_with_calendar_rule_is_bounded(
    calendar_rule: str, expected: list[int]
):
    rule = f"RRULE:FREQ=SECONDLY;INTERVAL=2;UNTIL=20300101T000000Z\n{calendar_rule}"
    start = datetime(2026, 7, 6, tzinfo=UTC)  # Monday.
    assert (
        normalize_rrule_string(rule, now=start) == "DTSTART:20200101T000000Z\n" + rule
    )
    schedule = ServerRRuleSchedule(rrule=rule)

    dates = asyncio.run(schedule.get_dates(n=3, start=start))

    assert dates == [start + timedelta(seconds=i) for i in expected]


@pytest.mark.usefixtures("bounded_rrule_iterations")
def test_secondly_rruleset_with_large_joint_period_is_bounded():
    interval = timedelta(seconds=10007)
    anchor = datetime(2020, 1, 1, tzinfo=UTC)
    start = anchor + 6000 * interval
    rule = (
        "RRULE:FREQ=SECONDLY;INTERVAL=10007;UNTIL=20300101T000000Z\n"
        "EXRULE:FREQ=SECONDLY;INTERVAL=10009"
    )
    # The shared period is longer than the elapsed time since the anchor.
    assert (
        normalize_rrule_string(rule, now=start) == "DTSTART:20200101T000000Z\n" + rule
    )
    schedule = ServerRRuleSchedule(rrule=rule)

    dates = asyncio.run(schedule.get_dates(n=3, start=start))

    assert dates == [start + i * interval for i in range(3)]


@pytest.mark.parametrize(
    "rules, expected",
    [
        ("RRULE:FREQ=SECONDLY;INTERVAL=2;COUNT=4", [4, 6, 9]),
        ("RRULE:FREQ=SECONDLY\nEXRULE:FREQ=SECONDLY;COUNT=4", [4, 5, 6, 7, 8, 9]),
    ],
    ids=["count-on-rrule", "count-on-exrule"],
)
def test_secondly_rruleset_count_preserves_original_anchor(
    rules: str, expected: list[int]
):
    rule = rules + "\nRDATE:20200101T000009"
    anchor = datetime(2020, 1, 1, tzinfo=UTC)
    start = anchor + timedelta(seconds=4)
    end = anchor + timedelta(seconds=9)
    assert normalize_rrule_string(rule, now=start) == "DTSTART:20200101T000000\n" + rule
    schedule = ServerRRuleSchedule(rrule=rule)

    dates = asyncio.run(schedule.get_dates(start=start, end=end))

    assert dates == [anchor + timedelta(seconds=i) for i in expected]


@pytest.mark.parametrize(
    "rrule, start_text, end_text",
    [
        pytest.param(
            "DTSTART:20240310T005000\n"
            "RRULE:FREQ=MINUTELY;BYHOUR=2;BYMINUTE=22;UNTIL=20240310T030500\n"
            "EXRULE:FREQ=MINUTELY;BYHOUR=1;BYMINUTE=59;UNTIL=20240310T030500\n"
            "EXRULE:FREQ=MINUTELY;BYHOUR=0;BYMINUTE=51;UNTIL=20240310T030500\n"
            "EXRULE:FREQ=MINUTELY;BYHOUR=2;BYMINUTE=22;UNTIL=20240310T030500\n"
            "EXRULE:FREQ=MINUTELY;BYHOUR=1;BYMINUTE=22,42;UNTIL=20240310T030500\n"
            "EXDATE:20240310T082900+0100",
            "2024-03-10T00:55:00-06:00",
            "2024-03-10T03:05:00-05:00",
            id="before-pre-gap-exdates-and-exrules",
        ),
        pytest.param(
            "DTSTART:20240310T015000\n"
            "RRULE:FREQ=MINUTELY;BYHOUR=1;BYMINUTE=57;UNTIL=20240310T031500\n"
            "EXRULE:FREQ=MINUTELY;BYHOUR=1;BYMINUTE=51,57;UNTIL=20240310T031500\n"
            "EXRULE:FREQ=MINUTELY;BYHOUR=3;BYMINUTE=8;UNTIL=20240310T031500\n"
            "EXRULE:FREQ=MINUTELY;BYHOUR=2;BYMINUTE=29;UNTIL=20240310T031500\n"
            "EXDATE:20240310T025000-0500",
            "2024-03-10T01:55:00-06:00",
            "2024-03-10T03:15:00-05:00",
            id="pre-gap-exrules-and-fixed-offset-exdate",
        ),
        pytest.param(
            "DTSTART:20240310T015000Z\n"
            "RRULE:FREQ=MINUTELY;INTERVAL=5;UNTIL=20240310T042000Z\n"
            "EXDATE:20240310T033500-0500\n"
            "RDATE:20240310T015400-0600,20240310T015500-0600,20240310T033400-0500",
            "2024-03-10T01:55:00-06:00",
            "2024-03-10T04:20:00-05:00",
            id="across-spring-gap",
        ),
        pytest.param(
            "DTSTART:20240310T013000Z\n"
            "RRULE:FREQ=MINUTELY;INTERVAL=60;BYHOUR=2;UNTIL=20240310T043000Z\n"
            "RDATE:20240310T033500-0500",
            "2024-03-10T03:30:00-05:00",
            "2024-03-10T04:30:00-05:00",
            id="after-spring-gap",
        ),
        pytest.param(
            "DTSTART:20241103T005000Z\n"
            "RRULE:FREQ=MINUTELY;INTERVAL=5;UNTIL=20241103T022000Z\n"
            "EXDATE:20241103T012500-0500\n"
            "RDATE:20241103T012200-0500,20241103T012200-0600",
            "2024-11-03T01:20:00-05:00",
            "2024-11-03T02:20:00-06:00",
            id="fall-fold-0",
        ),
        pytest.param(
            "DTSTART:20241103T005000Z\n"
            "RRULE:FREQ=MINUTELY;INTERVAL=5;UNTIL=20241103T022000Z\n"
            "EXDATE:20241103T012500-0500\n"
            "RDATE:20241103T012200-0500,20241103T012200-0600",
            "2024-11-03T01:20:00-06:00",
            "2024-11-03T02:20:00-06:00",
            id="fall-fold-1",
        ),
        pytest.param(
            "DTSTART:20260707T120000Z\n"
            "RRULE:FREQ=SECONDLY;INTERVAL=17;BYHOUR=12;BYMINUTE=1,2;"
            "BYSECOND=1,8,18,25,35,42,52,59;UNTIL=20260707T120300Z\n"
            "EXDATE:20260707T120125-0500",
            "2026-07-07T12:01:00-05:00",
            "2026-07-07T12:03:00-05:00",
            id="secondly-byhour-byminute-bysecond",
        ),
        pytest.param(
            "DTSTART:20260707T120045Z\n"
            "RRULE:FREQ=MINUTELY;INTERVAL=7;BYMINUTE=7,14,21,28;"
            "BYSECOND=0,15,30;BYSETPOS=-1;UNTIL=20260707T123000Z\n"
            "EXDATE:20260707T121430-0500",
            "2026-07-07T12:07:20-05:00",
            "2026-07-07T12:30:00-05:00",
            id="minutely-bysetpos",
        ),
    ],
)
def test_rruleset_scheduling_matches_dateutil(
    rrule: str, start_text: str, end_text: str
):
    schedule = ServerRRuleSchedule(rrule=rrule, timezone="America/Chicago")
    start = datetime.fromisoformat(start_text).astimezone(UTC)
    end = datetime.fromisoformat(end_text).astimezone(UTC)
    unadvanced = schedule.to_rrule().xafter(start, inc=True)
    # Apply the same datetime conversion the scheduler uses for imaginary times.
    expected = sorted(
        {
            date.timestamp()
            for date in takewhile(
                lambda date: date.timestamp() <= end.timestamp(),
                map(create_datetime_instance, unadvanced),
            )
        }
    )

    dates = asyncio.run(schedule.get_dates(start=start, end=end))

    assert sorted(dt.timestamp() for dt in dates) == expected


@pytest.mark.parametrize(
    "start_second, expected",
    [(0, [4, 6, 8]), (6, [6, 8]), (8, [8]), (9, [])],
    ids=["future-dtstart", "before-until", "at-until", "after-until"],
)
def test_secondly_rruleset_respects_dtstart_and_until(
    start_second: int, expected: list[int]
):
    rule = (
        "DTSTART:20260707T000004Z\n"
        "RRULE:FREQ=SECONDLY;INTERVAL=2;UNTIL=20260707T000008Z\n"
        "EXDATE:20260707T000002Z"
    )
    schedule = ServerRRuleSchedule(rrule=rule)
    start = datetime(2026, 7, 7, 0, 0, start_second, tzinfo=UTC)

    dates = asyncio.run(schedule.get_dates(n=4, start=start))

    assert dates == [start.replace(second=i) for i in expected]
