from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import dateutil.rrule
import pytest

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
):
    until_year = datetime.now(UTC).year + 5
    rule = f"FREQ=MINUTELY;UNTIL={until_year}0101T000000Z"
    created = create_class(schedule=schedule_class(rrule=rule))
    assert isinstance(created.schedule, schedule_class)

    first_line = created.schedule.rrule.splitlines()[0]
    assert first_line.startswith("DTSTART:")
    assert first_line.endswith("Z")

    rr = created.schedule.to_rrule()
    assert isinstance(rr, dateutil.rrule.rrule)
    upcoming = list(rr.xafter(datetime.now(UTC), count=20))
    assert len(upcoming) == 20
    assert len(rr._cache) < 200  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("timezone", ["UTC", "America/Chicago"])
def test_redeploy_preserves_paused_state_for_utc_until_schedule(timezone: str):
    now = datetime.now(UTC)
    until_year = now.year + 5
    rule = f"FREQ=MINUTELY;UNTIL={until_year}0101T000000Z"

    existing_rrule = normalize_rrule_string(
        rule, now=now - timedelta(minutes=10), timezone=timezone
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


def test_without_generated_dtstart_keeps_explicit_utc_dtstart_without_utc_until():
    explicit = "DTSTART:20260406T123000Z\nFREQ=MINUTELY;INTERVAL=5"
    assert _without_generated_dtstart(explicit, "UTC") == explicit
