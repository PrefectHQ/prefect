import asyncio
import datetime as datetime_module
from datetime import UTC, date, datetime, timedelta, tzinfo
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
    ],
)
def test_normalize_rrule_string_utc_until(rule: str, expected_dtstart: str):
    fixed_now = datetime(2026, 4, 6, 12, 34, 56, tzinfo=UTC)

    normalized = normalize_rrule_string(rule, now=fixed_now)

    assert normalized == expected_dtstart + rule
    assert validate_rrule_string(normalized) == normalized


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
def test_deployment_schedule_create_normalizes_utc_until_with_bounded_cache(
    create_class: type[ClientDeploymentScheduleCreate | ServerDeploymentScheduleCreate],
    schedule_class: type[ClientRRuleSchedule | ServerRRuleSchedule],
    monkeypatch: pytest.MonkeyPatch,
):
    fixed_now = datetime(2026, 7, 7, 13, 54, tzinfo=UTC)
    _freeze_now(monkeypatch, fixed_now)

    rule = "FREQ=MINUTELY;UNTIL=20300101T000000Z"
    created = create_class(schedule=schedule_class(rrule=rule))
    assert isinstance(created.schedule, schedule_class)

    first_line = created.schedule.rrule.splitlines()[0]
    assert first_line == "DTSTART:20260707T135400Z"

    rr = created.schedule.to_rrule()
    assert isinstance(rr, dateutil.rrule.rrule)
    upcoming = list(rr.xafter(fixed_now, count=20))
    assert len(upcoming) == 20
    assert len(rr._cache) < 200  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("timezone", ["UTC", "America/Chicago"])
def test_redeploy_preserves_paused_state_for_utc_until_schedule(
    timezone: str, monkeypatch: pytest.MonkeyPatch
):
    fixed_now = datetime(2026, 7, 7, 13, 54, tzinfo=UTC)
    _freeze_now(monkeypatch, fixed_now)

    rule = "FREQ=MINUTELY;UNTIL=20300101T000000Z"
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
def test_legacy_unanchored_secondly_utc_until_get_dates_is_bounded(
    rule: str,
    timezone: str,
    start: datetime,
    expected: list[datetime],
):
    """Pre-existing unanchored high-frequency UTC-UNTIL rows must not walk from 2020."""
    schedule = ServerRRuleSchedule(rrule=rule, timezone=timezone)

    dates = asyncio.run(schedule.get_dates(n=3, start=start))

    assert [dt.astimezone(ZoneInfo(timezone)) for dt in dates] == expected
