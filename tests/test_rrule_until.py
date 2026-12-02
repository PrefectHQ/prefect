from datetime import UTC, datetime

import pytest

from prefect.client.schemas.schedules import RRuleSchedule as ClientRRuleSchedule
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
