import asyncio
import random
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any, Callable, List, Union
from unittest import mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from prefect.server.database import PrefectDBInterface
from prefect.server.events import actions, triggers
from prefect.server.events.models import automations
from prefect.server.events.schemas.automations import (
    Automation,
    CompoundTrigger,
    EventTrigger,
    Firing,
    Posture,
    TriggeredAction,
    TriggerState,
)
from prefect.server.events.schemas.events import Event, ReceivedEvent
from prefect.server.models import deployments, flow_runs, flows, work_queues
from prefect.server.schemas.actions import WorkQueueCreate
from prefect.server.schemas.core import Deployment, Flow, WorkQueue
from prefect.server.schemas.filters import DeploymentFilter, DeploymentFilterId
from prefect.server.utilities.messaging.memory import MemoryMessage
from prefect.settings import (
    PREFECT_EVENTS_EXPIRED_BUCKET_BUFFER,
    PREFECT_SERVER_EVENTS_CAUSAL_ORDERING,
    temporary_settings,
)
from prefect.settings.context import get_current_settings
from prefect.types._datetime import DateTime

pytestmark = pytest.mark.clear_db


@pytest.fixture
def act(monkeypatch: pytest.MonkeyPatch) -> mock.AsyncMock:
    mock_act = mock.AsyncMock()
    monkeypatch.setattr("prefect.server.events.triggers.act", mock_act)
    return mock_act


@pytest.fixture
async def work_queue(
    session: AsyncSession,
) -> WorkQueue:
    work_queue = await work_queues.create_work_queue(
        session=session,
        work_queue=WorkQueueCreate(name="my-work-queue"),
    )
    await session.commit()
    return work_queue


@pytest.fixture
async def unhealthy_work_queue_automation(
    work_queue: WorkQueue,
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    # Automation for issue 8871: https://github.com/PrefectHQ/prefect/issues/8871
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Alert about unhealthy work queues",
            description="Any work queues that are unhealthy for more than 2 hours",
            trigger=EventTrigger(
                match={
                    "prefect.resource.id": f"prefect.work-queue.{work_queue.id}",
                },
                for_each={"prefect.resource.id"},
                after={"prefect.work-queue.unhealthy"},
                expect={"prefect.work-queue.healthy"},
                posture=Posture.Proactive,
                threshold=1,
                within=timedelta(minutes=119),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


@pytest.fixture
def work_queue_health_unhealthy(
    work_queue: WorkQueue,
    frozen_time: DateTime,
) -> List[ReceivedEvent]:
    events = [
        Event(
            occurred=frozen_time,
            event="prefect.work-queue.unhealthy",
            resource={"prefect.resource.id": f"prefect.work-queue.{work_queue.id}"},
            related=[],
            payload={},
            id=uuid4(),
        )
    ]

    return [event.receive() for event in events]


@pytest.fixture
def work_queue_health_healthy(
    work_queue: WorkQueue,
    frozen_time: DateTime,
) -> List[ReceivedEvent]:
    events = (
        Event(
            occurred=frozen_time,
            event="prefect.work-queue.unhealthy",
            resource={"prefect.resource.id": f"prefect.work-queue.{work_queue.id}"},
            related=[],
            payload={},
            id=uuid4(),
        ),
        Event(
            occurred=frozen_time + timedelta(minutes=20),
            event="prefect.work-queue.healthy",
            resource={"prefect.resource.id": f"prefect.work-queue.{work_queue.id}"},
            related=[],
            payload={},
            id=uuid4(),
        ),
    )

    return [event.receive() for event in events]


async def test_alerts_work_queue_unhealthy(
    unhealthy_work_queue_automation: Automation,
    work_queue,
    work_queue_health_unhealthy: List[ReceivedEvent],
    act: mock.AsyncMock,
    assert_acted_with: Callable[[Union[Firing, List[Firing]]], None],
    frozen_time: DateTime,
):
    assert isinstance(unhealthy_work_queue_automation.trigger, EventTrigger)

    for event in work_queue_health_unhealthy:
        await triggers.reactive_evaluation(event)

    await triggers.proactive_evaluation(
        unhealthy_work_queue_automation.trigger,
        frozen_time + timedelta(minutes=21),
    )

    act.assert_not_awaited()

    await triggers.proactive_evaluation(
        unhealthy_work_queue_automation.trigger,
        frozen_time + timedelta(hours=2),
    )

    assert_acted_with(
        Firing(
            trigger=unhealthy_work_queue_automation.trigger,
            trigger_states={TriggerState.Triggered},
            triggered=frozen_time,  # type: ignore
            triggering_labels={
                "prefect.resource.id": f"prefect.work-queue.{work_queue.id}"
            },
            triggering_event=work_queue_health_unhealthy[-1],
        ),
    )


async def test_does_not_alert_work_queue_went_healthy(
    unhealthy_work_queue_automation: Automation,
    work_queue_health_healthy: List[ReceivedEvent],
    act: mock.AsyncMock,
    frozen_time: DateTime,
):
    assert isinstance(unhealthy_work_queue_automation.trigger, EventTrigger)

    for event in work_queue_health_healthy:
        await triggers.reactive_evaluation(event)

    await triggers.proactive_evaluation(
        unhealthy_work_queue_automation.trigger,
        frozen_time + timedelta(minutes=21),
    )

    act.assert_not_awaited()

    await triggers.proactive_evaluation(
        unhealthy_work_queue_automation.trigger,
        frozen_time + timedelta(hours=2),
    )

    act.assert_not_awaited()


@pytest.fixture
async def reactive_immediate_expect_and_after(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    # Automation for https://github.com/PrefectHQ/nebula/issues/4201
    # If we set `within` to 0, we can never react, because we'll never be "after" an
    # event that we're also expecting
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Both expect and after",
            trigger=EventTrigger(
                after={"some-event"},
                expect={"some-event"},
                posture=Posture.Reactive,
                threshold=1,
                within=timedelta(seconds=0),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_same_event_in_expect_and_after_never_reacts_immediately(
    act: mock.AsyncMock,
    frozen_time: DateTime,
    reactive_immediate_expect_and_after: Automation,
):
    """Regression test for https://github.com/PrefectHQ/nebula/issues/4201, where
    having the same event in after and expect causes weird behavior

    Case one: Reactive, within = 0 (immediately fires on all events) -> this will never
    fire because there's no time for an event to come after itself like this
    """
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time,
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_not_awaited()

    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=1),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_not_awaited()

    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=2),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_not_awaited()

    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=3),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_not_awaited()


@pytest.fixture
async def reactive_extended_expect_and_after(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    # Automation for https://github.com/PrefectHQ/nebula/issues/4201
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Both expect and after",
            trigger=EventTrigger(
                after={"some-event"},
                expect={"some-event"},
                posture=Posture.Reactive,
                threshold=1,
                within=timedelta(seconds=5),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_same_event_in_expect_and_after_reacts_after_threshold_is_met(
    act: mock.AsyncMock,
    frozen_time: DateTime,
    reactive_extended_expect_and_after: Automation,
):
    """Regression test for https://github.com/PrefectHQ/nebula/issues/4201, where
    having the same event in after and expect causes weird behavior.

    Case two: Reactive, within > 0 -> this will fire on the second (or `threshold + 1`)
    occurrence of the event in the window
    """
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=1),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_not_awaited()

    act.reset_mock()
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=2),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_awaited_once()  # we've reached the threshold, fire

    # now the window should have been cleared, so we can fire again

    act.reset_mock()
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=3),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_not_awaited()  # another hit for the `after`, may fire on the next one

    act.reset_mock()
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=4),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_awaited_once()  # we've reached the threshold, fire

    # now advance far past the previous windows

    act.reset_mock()
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=61),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_not_awaited()

    act.reset_mock()
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=62),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    act.assert_awaited_once()  # we've reached the threshold, fire


@pytest.fixture
async def proactive_extended_expect_and_after(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    # Automation for https://github.com/PrefectHQ/nebula/issues/4201
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Both expect and after",
            trigger=EventTrigger(
                after={"some-event"},
                expect={"some-event"},
                posture=Posture.Proactive,
                threshold=2,
                within=timedelta(seconds=10),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_same_event_in_expect_and_after_proactively_does_not_fire(
    act: mock.AsyncMock,
    frozen_time: DateTime,
    proactive_extended_expect_and_after: Automation,
):
    """Regression test for https://github.com/PrefectHQ/nebula/issues/4201, where
    having the same event in after and expect causes weird behavior

    Case three (negative): Proactive -> this will not fire if get `threshold - 1`
    events during the window
    """
    assert isinstance(proactive_extended_expect_and_after.trigger, EventTrigger)

    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=1),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )

    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=1),
    )
    act.assert_not_awaited()  # won't act here, but this should have "armed" the trigger

    act.reset_mock()
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=2),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=2),
    )
    act.assert_not_awaited()  # won't act here, we're within the window

    act.reset_mock()
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=3),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=3),
    )
    act.assert_not_awaited()  # won't act here, we've reached the threshold

    act.reset_mock()
    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=10),
    )
    act.assert_not_awaited()  # won't act here, we've reached the threshold

    act.reset_mock()
    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=11),
    )
    act.assert_not_awaited()  # won't act here, we've reached the threshold


async def test_same_event_in_expect_and_after_proactively_fires(
    act: mock.AsyncMock,
    frozen_time: DateTime,
    proactive_extended_expect_and_after: Automation,
):
    """Regression test for https://github.com/PrefectHQ/nebula/issues/4201, where
    having the same event in after and expect causes weird behavior

    Case three (positive): Proactive -> this will fire if we don't get `threshold - 1`
    events during the window
    """
    assert isinstance(proactive_extended_expect_and_after.trigger, EventTrigger)

    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=1),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )

    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=2),
    )
    act.assert_not_awaited()  # won't act here, this should have "armed" the trigger

    act.reset_mock()
    await triggers.reactive_evaluation(
        Event(
            occurred=frozen_time + timedelta(seconds=3),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )
    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=4),
    )
    act.assert_not_awaited()  # won't act here, we're within the window

    act.reset_mock()
    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=11),
    )
    act.assert_awaited_once()  # act here, we haven't reached the threshold of 2

    act.reset_mock()
    await triggers.proactive_evaluation(
        proactive_extended_expect_and_after.trigger,
        frozen_time + timedelta(seconds=30),
    )
    act.assert_not_awaited()  # won't act here, we haven't "armed" the trigger again


@pytest.fixture
async def rapid_fire_automation(
    work_queue: WorkQueue,
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    # Automation for https://github.com/PrefectHQ/nebula/issues/4201
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Reacts instantly to each event",
            trigger=EventTrigger(
                expect={"some-event"},
                posture=Posture.Reactive,
                threshold=1,
                within=timedelta(seconds=0),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_rapid_fire_events(
    act: mock.AsyncMock,
    assert_acted_with: Callable[[Union[Firing, List[Firing]]], None],
    start_of_test: DateTime,
    rapid_fire_automation: Automation,
    automations_session: AsyncSession,
    frozen_time: DateTime,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/11199, where very
    rapidly arriving events wouldn't all trigger an action.

    Note: there's a small false negative rate in this test when we're trying to detect
    the timing bug, where one out of several dozen runs may accidentally show that we
    got N out of N actions fired (i.e. like the bug isn't present).  When the bug is
    fixed, this has 100% accuracy and should not introduce any test flakes.
    """
    events = [
        Event(
            occurred=start_of_test + timedelta(microseconds=i),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=UUID(int=i),
        ).receive()
        for i in range(50)
    ]

    random.shuffle(events)

    await asyncio.gather(*[triggers.reactive_evaluation(event) for event in events])

    assert act.await_count == len(events)
    assert_acted_with(
        [
            Firing(
                trigger=rapid_fire_automation.trigger,
                trigger_states={TriggerState.Triggered},
                triggered=frozen_time,  # type: ignore
                triggering_labels={},
                triggering_event=event,
            )
            for event in events
        ],
    )


@pytest.fixture
async def rapid_fire_automation_with_a_threshold(
    work_queue: WorkQueue,
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    # Automation for https://github.com/PrefectHQ/nebula/issues/4201
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Excepts 10 events within in sixty seconds",
            trigger=EventTrigger(
                expect={"some-event"},
                posture=Posture.Reactive,
                threshold=10,
                within=timedelta(seconds=60),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_rapid_fire_events_with_a_threshold(
    act: mock.AsyncMock,
    start_of_test: DateTime,
    rapid_fire_automation_with_a_threshold: Automation,
    automations_session: AsyncSession,
    frozen_time: DateTime,
):
    """Regression test for https://github.com/PrefectHQ/nebula/issues/7230, where very
    rapidly arriving events wouldn't cause a trigger to fire if it had a `threshold` >1
    and a non-zero `within`.
    """
    events = [
        Event(
            occurred=start_of_test + timedelta(microseconds=i),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=UUID(int=i),
        ).receive()
        for i in range(10)
    ]

    # the worst case of this situation is when the events are handled in reverse order,
    # because the bucket's start time will be the last event's time, and so all of the
    # subsequent events

    events.reverse()
    for event in events:
        await triggers.reactive_evaluation(event)

    act.assert_awaited_once()

    firing: Firing = act.await_args[0][0]  # type: ignore
    assert isinstance(firing, Firing)
    assert firing.trigger == rapid_fire_automation_with_a_threshold.trigger
    assert firing.trigger_states == {TriggerState.Triggered}
    assert firing.triggered == frozen_time
    assert firing.triggering_labels == {}
    assert firing.triggering_event == events[-1]


@pytest.fixture
async def simple_recurring_automation(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Expects 1 event every 10 seconds",
            trigger=EventTrigger(
                expect={"some-event"},
                posture=Posture.Reactive,
                threshold=1,
                within=timedelta(seconds=10),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_reactive_automation_can_trigger_on_events_arriving_in_the_future(
    act: mock.AsyncMock,
    simple_recurring_automation: Automation,
    start_of_test: DateTime,
    frozen_time: DateTime,
):
    """Regression test for an issue where a simple reactive recurring automation would
    not trigger when the event arrived slightly in the future."""

    await triggers.reactive_evaluation(
        Event(
            occurred=start_of_test,
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )

    act.assert_awaited_once()
    act.reset_mock()

    await triggers.reactive_evaluation(
        Event(
            occurred=start_of_test + timedelta(seconds=999),
            event="some-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )

    act.assert_awaited_once()


@pytest.fixture
async def proactive_flow_run_automation(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    """Automation that mirrors real-world flow run monitoring with multiple after states."""
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Monitor stuck flow runs",
            trigger=EventTrigger(
                match={"prefect.resource.id": "prefect.flow-run.*"},
                match_related={},
                after=[
                    "prefect.flow-run.Retrying",
                    "prefect.flow-run.AwaitingRetry",
                    "prefect.flow-run.Resuming",
                    "prefect.flow-run.Cancelling",
                    "prefect.flow-run.Pending",
                    "prefect.flow-run.AwaitingConcurrencySlot",
                    "prefect.flow-run.Running",
                ],
                expect=["prefect.flow-run.*"],
                for_each=["prefect.resource.id"],
                posture=Posture.Proactive,
                threshold=1,
                within=timedelta(hours=2),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


@pytest.mark.parametrize("evaluator", ["on_time", "delayed", "stopped"])
async def test_idle_restart_protects_recent_buckets_until_proactive_evaluation(
    proactive_flow_run_automation: Automation,
    automations_session: AsyncSession,
    advance_time: Callable[[timedelta], DateTime],
    act: mock.AsyncMock,
    evaluator: str,
):
    """Cleanup can run before the first proactive evaluation after a restart."""
    trigger = proactive_flow_run_automation.trigger
    assert isinstance(trigger, EventTrigger)
    now = advance_time(timedelta())
    buffer = PREFECT_EVENTS_EXPIRED_BUCKET_BUFFER.value()
    cutoff = now - buffer
    recent = f"prefect.flow-run.{uuid4()}"
    stale = f"prefect.flow-run.{uuid4()}"
    for resource_id, end in [
        (stale, cutoff - timedelta(seconds=1)),
        (recent, cutoff + triggers.EVENTS_CLOCK_IDLE_THRESHOLD / 2),
    ]:
        await triggers.reactive_evaluation(
            Event(
                occurred=end - trigger.within,
                event="prefect.flow-run.Running",
                resource={"prefect.resource.id": resource_id},
                id=uuid4(),
            ).receive()
        )
        assert await triggers.read_bucket(automations_session, trigger, (resource_id,))
        await automations_session.commit()

    await triggers.reset_events_clock()
    await triggers.evaluate_proactive_triggers()
    act.assert_not_awaited()
    await triggers.periodic_evaluation(
        advance_time(triggers.EVENTS_CLOCK_IDLE_THRESHOLD)
    )
    assert await triggers.read_bucket(automations_session, trigger, (stale,)) is None
    assert await triggers.read_bucket(automations_session, trigger, (recent,))
    await automations_session.commit()

    if evaluator == "delayed":
        # The next cleanup can beat a slightly late proactive tick.
        interval = get_current_settings().server.events.proactive_granularity
        await triggers.periodic_evaluation(
            advance_time(interval + timedelta(milliseconds=100))
        )

    if evaluator != "stopped":
        await triggers.evaluate_proactive_triggers()
        act.assert_awaited_once()
        assert act.await_args.args[0].triggering_labels == {
            "prefect.resource.id": recent
        }
    else:
        # A stopped evaluator must not prevent eventual cleanup.
        await triggers.periodic_evaluation(advance_time(buffer + timedelta(seconds=1)))

    assert await triggers.read_bucket(automations_session, trigger, (recent,)) is None


async def test_proactive_flow_run_automation_includes_triggering_event(
    act: mock.AsyncMock,
    assert_acted_with: Callable[[Union[Firing, List[Firing]]], None],
    frozen_time: DateTime,
    proactive_flow_run_automation: Automation,
):
    """Test that proactive automations with same event in after and expect
    correctly populate the triggering_event field when fired.

    This ensures that when a proactive automation fires, it includes reference
    to the event that started the trigger (the 'after' event), not just null.

    This tests the special case where:
    1. The same event (Running) is in both 'after' and 'expect' arrays
    2. A Running event starts the trigger
    3. Another Running event arrives within the window (triggering the special case)
    4. When the window expires without completion, it fires with the triggering_event set
    """
    assert isinstance(proactive_flow_run_automation.trigger, EventTrigger)

    flow_run_id = uuid4()

    # Create the first Running event that should start the trigger
    first_running_event = Event(
        occurred=frozen_time,
        event="prefect.flow-run.Running",
        resource={"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"},
        related=[],
        payload={},
        id=uuid4(),
    ).receive()

    # Process the first Running event - this starts the trigger
    await triggers.reactive_evaluation(first_running_event)

    # Verify not fired yet
    act.assert_not_awaited()

    # Send another Running event within the window (e.g., a heartbeat)
    # This should trigger the special case condition in event.py lines 189-195
    second_running_event = Event(
        occurred=frozen_time + timedelta(minutes=30),
        event="prefect.flow-run.Running",
        resource={"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"},
        related=[],
        payload={},
        id=uuid4(),
    ).receive()

    # Process the second Running event - this hits the special case
    await triggers.reactive_evaluation(second_running_event)

    # Still shouldn't fire yet (within window)
    act.assert_not_awaited()

    # After the 2-hour window from the SECOND event, should fire
    await triggers.proactive_evaluation(
        proactive_flow_run_automation.trigger,
        frozen_time + timedelta(minutes=30) + timedelta(hours=2, minutes=1),
    )

    # Verify the automation fired with the correct triggering_event
    # The triggering_event should be the second Running event (the one that restarted the bucket)
    assert_acted_with(
        Firing(
            trigger=proactive_flow_run_automation.trigger,
            trigger_states={TriggerState.Triggered},
            triggered=frozen_time,  # type: ignore
            triggering_labels={
                "prefect.resource.id": f"prefect.flow-run.{flow_run_id}"
            },
            triggering_event=second_running_event,  # Should be the second Running event
        )
    )


@pytest.fixture
async def zombie_flow_detection_automation(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Crash zombie flows",
            trigger=EventTrigger(
                match={"prefect.resource.id": "prefect.flow-run.*"},
                after={"prefect.flow-run.heartbeat"},
                expect={"prefect.flow-run.*"},
                for_each={"prefect.resource.id"},
                posture=Posture.Proactive,
                threshold=1,
                within=timedelta(seconds=90),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_zombie_flow_detection_fires_when_heartbeats_stop(
    act: mock.AsyncMock,
    assert_acted_with: Callable[[Union[Firing, List[Firing]]], None],
    frozen_time: DateTime,
    zombie_flow_detection_automation: Automation,
):
    assert isinstance(zombie_flow_detection_automation.trigger, EventTrigger)
    flow_run_id = uuid4()
    first_heartbeat = Event(
        occurred=frozen_time,
        event="prefect.flow-run.heartbeat",
        resource={"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"},
        id=uuid4(),
    ).receive()
    second_heartbeat = Event(
        occurred=frozen_time + timedelta(seconds=30),
        event="prefect.flow-run.heartbeat",
        resource={"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"},
        id=uuid4(),
    ).receive()

    await triggers.reactive_evaluation(first_heartbeat)
    await triggers.reactive_evaluation(second_heartbeat)
    act.assert_not_awaited()

    await triggers.proactive_evaluation(
        zombie_flow_detection_automation.trigger,
        frozen_time + timedelta(seconds=31),
    )
    act.assert_not_awaited()

    await triggers.proactive_evaluation(
        zombie_flow_detection_automation.trigger,
        frozen_time + timedelta(seconds=121),
    )

    assert_acted_with(
        Firing(
            trigger=zombie_flow_detection_automation.trigger,
            trigger_states={TriggerState.Triggered},
            triggered=frozen_time,  # type: ignore
            triggering_labels={
                "prefect.resource.id": f"prefect.flow-run.{flow_run_id}"
            },
            triggering_event=second_heartbeat,
        )
    )


@pytest.fixture
async def proactive_extended_expect_and_after_with_threshold_1(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Both expect and after",
            trigger=EventTrigger(
                for_each=["prefect.resource.id"],
                after=["some-event"],
                expect=["some-event"],
                posture=Posture.Proactive,
                threshold=1,
                within=timedelta(minutes=5),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_same_event_in_expect_and_after_proactively_fires_with_for_each_threshold_1(
    act: mock.AsyncMock,
    frozen_time: DateTime,
    proactive_extended_expect_and_after_with_threshold_1: Automation,
):
    """
    During the test, an event is emitted every minute starting at t=1.
    Proactive automations are run every 5 minutes, starting at t=0
    """
    assert isinstance(
        proactive_extended_expect_and_after_with_threshold_1.trigger, EventTrigger
    )

    evaluate_proactive_times = range(0, 15, 5)
    heartbeat_times = range(1, 3)

    for minute in range(0, 11):
        if minute in evaluate_proactive_times:
            act.reset_mock()
            await triggers.proactive_evaluation(
                proactive_extended_expect_and_after_with_threshold_1.trigger,
                frozen_time + timedelta(minutes=minute),
            )

            if minute != 10:
                act.assert_not_awaited()
            else:
                act.assert_awaited_once()

        if minute in heartbeat_times:
            await triggers.reactive_evaluation(
                Event(
                    occurred=frozen_time + timedelta(minutes=minute),
                    event="some-event",
                    resource={"prefect.resource.id": "some.resource"},
                    id=uuid4(),
                ).receive()
            )


@pytest.fixture
async def counting_after_automation(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Counts expected events after a starting event",
            trigger=EventTrigger(
                after={"start-event"},
                expect={"counted-event"},
                posture=Posture.Reactive,
                threshold=1000,
                within=timedelta(hours=1),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_concurrent_bucket_updates_count_each_event_once(
    act: mock.AsyncMock,
    start_of_test: DateTime,
    counting_after_automation: Automation,
    automations_session: AsyncSession,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/23470, where
    concurrent events reading and then updating the same bucket failed on SQLite with
    "database is locked"."""
    await triggers.reactive_evaluation(
        Event(
            occurred=start_of_test,
            event="start-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
    )

    events = [
        Event(
            occurred=start_of_test + timedelta(milliseconds=i + 1),
            event="counted-event",
            resource={"prefect.resource.id": "some.resource"},
            id=uuid4(),
        ).receive()
        for i in range(25)
    ]

    await asyncio.gather(*[triggers.reactive_evaluation(event) for event in events])

    bucket = await triggers.read_bucket(
        automations_session, counting_after_automation.trigger, ()
    )
    assert bucket
    assert bucket.count == len(events)
    act.assert_not_awaited()


@pytest.fixture
async def bucketed_automation(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="Counts events into a bucket",
            trigger=EventTrigger(
                expect={"counted-event"},
                posture=Posture.Reactive,
                threshold=1000,
                within=timedelta(hours=1),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


async def test_read_bucket_tolerates_bucket_deleted_after_select(
    db: PrefectDBInterface,
    start_of_test: DateTime,
    bucketed_automation: Automation,
    automations_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/23603, where a
    bucket deleted by a concurrent evaluation between reading it and refreshing it
    raised `InvalidRequestError: Could not refresh instance`."""
    trigger = bucketed_automation.trigger
    assert isinstance(trigger, EventTrigger)

    await triggers.start_new_bucket(
        automations_session,
        trigger,
        bucketing_key=(),
        start=start_of_test,
        end=start_of_test + timedelta(hours=1),
        count=0,
    )
    await automations_session.commit()

    original_execute = automations_session.execute
    deleted = False

    async def execute_then_delete_bucket(statement: Any, *args: Any, **kwargs: Any):
        nonlocal deleted
        result = await original_execute(statement, *args, **kwargs)
        if not deleted and isinstance(statement, sa.Select):
            deleted = True
            # Simulate another transaction deleting the bucket right after the read
            await original_execute(
                sa.delete(db.AutomationBucket)
                .where(db.AutomationBucket.trigger_id == trigger.id)
                .execution_options(synchronize_session=False)
            )
        return result

    monkeypatch.setattr(automations_session, "execute", execute_then_delete_bucket)

    bucket = await triggers.read_bucket(automations_session, trigger, ())

    assert deleted
    assert bucket
    assert bucket.trigger_id == trigger.id


async def test_increment_bucket_returns_fresh_bucket_from_identity_map(
    start_of_test: DateTime,
    bucketed_automation: Automation,
    automations_session: AsyncSession,
):
    trigger = bucketed_automation.trigger
    assert isinstance(trigger, EventTrigger)

    bucket = await triggers.start_new_bucket(
        automations_session,
        trigger,
        bucketing_key=(),
        start=start_of_test,
        end=start_of_test + timedelta(hours=1),
        count=1,
    )
    assert bucket.count == 1

    incremented = await triggers.increment_bucket(
        automations_session, bucket, count=2, last_event=None
    )

    assert incremented is bucket
    assert incremented.count == 3


def _heartbeat_automation(name: str = "no heartbeat for 10 minutes") -> Automation:
    return Automation(
        name=name,
        trigger=EventTrigger(
            match={"prefect.resource.id": "some.*"},
            after={"heartbeat"},
            expect={"heartbeat"},
            for_each={"prefect.resource.id"},
            posture=Posture.Proactive,
            threshold=1,
            within=timedelta(minutes=10),
        ),
        actions=[actions.DoNothing()],
    )


@pytest.fixture
async def heartbeat_automation(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
) -> Automation:
    automation = await automations.create_automation(
        automations_session, _heartbeat_automation()
    )
    triggers.load_automation(automation)
    await automations_session.commit()
    return automation


def _delayed_heartbeat(now: DateTime) -> ReceivedEvent:
    return Event(
        occurred=now - timedelta(hours=2),
        event="heartbeat",
        resource={"prefect.resource.id": "some.resource"},
        id=uuid4(),
    ).receive()


async def test_restarting_while_behind_keeps_buckets_open_in_event_time(
    heartbeat_automation: Automation,
    automations_session: AsyncSession,
    frozen_time: DateTime,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/23942, where a
    restarted triggers process assumed it was caught up and swept buckets that were
    still open in event time"""
    await triggers.reactive_evaluation(_delayed_heartbeat(frozen_time))

    # The process restarts and runs its first periodic pass.
    await triggers.reset_events_clock()
    await triggers.periodic_evaluation(frozen_time)

    trigger = triggers.triggers[heartbeat_automation.trigger.id]
    assert await triggers.read_bucket(automations_session, trigger, ("some.resource",))


async def test_periodic_evaluation_uses_the_offset_it_checked(
    heartbeat_automation: Automation,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    monkeypatch: pytest.MonkeyPatch,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/23942, where a
    reset between checking the clock and reading its offset swept with wall time"""
    await triggers.reactive_evaluation(_delayed_heartbeat(frozen_time))

    original_get_offset = triggers.get_known_events_clock_offset

    async def reset_after_checking(now: DateTime) -> float | None:
        offset = await original_get_offset(now)
        # Consumer shutdown can reset the clock right after the check.
        await triggers.reset_events_clock()
        return offset

    monkeypatch.setattr(triggers, "get_known_events_clock_offset", reset_after_checking)
    await triggers.periodic_evaluation(frozen_time)

    trigger = triggers.triggers[heartbeat_automation.trigger.id]
    assert await triggers.read_bucket(automations_session, trigger, ("some.resource",))


@pytest.mark.parametrize("delay", [timedelta(), triggers.EVENTS_CLOCK_IDLE_THRESHOLD])
async def test_lost_followers_on_restart_do_not_sweep_buckets_open_in_event_time(
    heartbeat_automation: Automation,
    automations_session: AsyncSession,
    advance_time: Callable[[timedelta], DateTime],
    delay: timedelta,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/23942, where
    handling a lost follower during the first periodic pass made the clock known,
    but the sweep still used the wall-time cutoff computed before it"""
    heartbeat = _delayed_heartbeat(advance_time(timedelta()))
    await triggers.reactive_evaluation(heartbeat)

    # The follower becomes eligible for replay just before this sweep, either
    # on restart or once the idle fallback starts using wall time.
    lost_follower = Event(
        occurred=heartbeat.occurred,
        event="heartbeat",
        resource={"prefect.resource.id": "some.other-resource"},
        id=uuid4(),
        follows=uuid4(),
    ).receive()
    with temporary_settings(
        updates={
            PREFECT_SERVER_EVENTS_CAUSAL_ORDERING: "prefect.server.events.ordering.db"
        }
    ):
        with pytest.raises(triggers.EventArrivedEarly):
            await triggers.reactive_evaluation(lost_follower)

        advance_time(triggers.PRECEDING_EVENT_LOOKBACK - delay + timedelta(seconds=1))
        await triggers.reset_events_clock()
        await triggers.periodic_evaluation(advance_time(delay))

    trigger = triggers.triggers[heartbeat_automation.trigger.id]
    assert await triggers.read_bucket(automations_session, trigger, ("some.resource",))
    assert await triggers.read_bucket(
        automations_session, trigger, ("some.other-resource",)
    )


async def test_proactive_batch_waits_when_the_events_clock_is_reset(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    monkeypatch: pytest.MonkeyPatch,
    act: mock.AsyncMock,
):
    loaded: list[Automation] = []
    for index in range(2):
        automation = await automations.create_automation(
            automations_session,
            _heartbeat_automation(f"no heartbeat for 10 minutes {index}"),
        )
        triggers.load_automation(automation)
        loaded.append(automation)
    await automations_session.commit()

    event = _delayed_heartbeat(frozen_time)
    await triggers.reactive_evaluation(event)
    original_evaluation = triggers.proactive_evaluation

    async def reset_after_first(
        trigger: EventTrigger, as_of: DateTime, offset: float | None = None
    ) -> DateTime:
        run_again_at = await original_evaluation(trigger, as_of, offset)
        if trigger.id == loaded[0].trigger.id:
            # Consumer shutdown can reset the clock during a proactive batch.
            await triggers.reset_events_clock()
        return run_again_at

    monkeypatch.setattr(triggers, "proactive_evaluation", reset_after_first)
    await triggers.evaluate_proactive_triggers()

    act.assert_not_awaited()
    deferred_trigger = triggers.triggers[loaded[1].trigger.id]
    assert deferred_trigger.id not in triggers.next_proactive_runs
    assert await triggers.read_bucket(
        automations_session, deferred_trigger, ("some.resource",)
    )

    # The skipped trigger remains eligible once the consumer handles another event.
    monkeypatch.setattr(triggers, "proactive_evaluation", original_evaluation)
    await triggers.update_events_clock(event)
    await triggers.evaluate_proactive_triggers()

    act.assert_not_awaited()
    assert deferred_trigger.id in triggers.next_proactive_runs


async def test_reactive_run_deployment_deduplicates_after_commit_failure_and_redelivery(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/24439:
    if a reactive trigger publishes a RunDeployment action before its DB commit
    times out, redelivering the same event must produce the same invocation ID
    and idempotency key so only one flow run is created."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"repro-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"repro-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-automation-{uuid4().hex[:8]}",
            trigger=EventTrigger(
                expect={"repro.event"},
                posture=Posture.Reactive,
                threshold=1,
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.event",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )

    original_automations_session = triggers.automations_session
    fail_next_commit = True

    @asynccontextmanager
    async def flaky_automations_session(*args: Any, **kwargs: Any):
        nonlocal fail_next_commit
        async with original_automations_session(*args, **kwargs) as tx_session:
            if fail_next_commit:
                original_commit = tx_session.commit

                async def failing_commit() -> None:
                    nonlocal fail_next_commit
                    if fail_next_commit:
                        fail_next_commit = False
                        raise TimeoutError("Simulated Postgres commit timeout")
                    await original_commit()

                monkeypatch.setattr(tx_session, "commit", failing_commit)
            yield tx_session

    monkeypatch.setattr(triggers, "automations_session", flaky_automations_session)

    with pytest.raises(TimeoutError, match="Simulated Postgres commit timeout"):
        await triggers.reactive_evaluation(event)

    assert actions_publish.await_count == 1

    # Redeliver the same event after Postgres recovers.
    await triggers.reactive_evaluation(event)
    assert actions_publish.await_count == 2

    published_payloads = [call.args[0] for call in actions_publish.await_args_list]
    first_action = TriggeredAction.model_validate_json(published_payloads[0])
    second_action = TriggeredAction.model_validate_json(published_payloads[1])
    assert first_action.id == second_action.id
    assert first_action.idempotency_key() == second_action.idempotency_key()

    # Execute both published actions while clearing the in-memory dedup cache
    # between deliveries to simulate separate actions-service replicas.
    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=published_payloads[0], attributes={}))
        actions._recent_actions.clear()
        await action_handler(MemoryMessage(data=published_payloads[1], attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment.id])),
    )
    assert len(created_runs) == 1
    assert created_runs[0].idempotency_key == first_action.idempotency_key()

    # A distinct event must still create a second flow run.
    second_event = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=1),
        event="repro.event",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time + timedelta(seconds=1),
    )
    await triggers.reactive_evaluation(second_event)
    assert actions_publish.await_count == 3

    async with actions.consumer() as action_handler:
        await action_handler(
            MemoryMessage(
                data=actions_publish.await_args_list[2].args[0],
                attributes={},
            )
        )

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment.id])),
    )
    assert len(created_runs) == 2


async def test_compound_all_interleaved_replenishment_preserves_both_deployment_runs(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """With B pending in `all(A, B)`, an event matching both children completes
    the first pair through A; if another event replenishes A before B's
    transaction runs, B completes the second pair. Both invocations must receive
    distinct IDs and create two deployment runs."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"repro-compound-interleave-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"repro-compound-interleave-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_id = deployment.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-compound-interleave-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"repro.both", "repro.replenish_a"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    EventTrigger(
                        expect={"repro.both", "repro.seed_b"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                ],
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    assert isinstance(automation.trigger, CompoundTrigger)
    child_a, child_b = automation.trigger.triggers

    seed_b = ReceivedEvent(
        occurred=frozen_time,
        event="repro.seed_b",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(seed_b)
    assert actions_publish.await_count == 0

    event = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=1),
        event="repro.both",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time + timedelta(seconds=1),
    )
    replenish_a = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=2),
        event="repro.replenish_a",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time + timedelta(seconds=2),
    )

    original_find = triggers.find_interested_triggers
    monkeypatch.setattr(
        triggers,
        "find_interested_triggers",
        lambda e: [child_a, child_b] if e.id == event.id else original_find(e),
    )

    original_automations_session = triggers.automations_session
    replenished = False

    @asynccontextmanager
    async def replenish_a_before_b(
        begin_transaction: bool = False, with_for_update: bool = False
    ):
        nonlocal replenished
        if not replenished and actions_publish.await_count == 1:
            replenished = True
            await triggers.reactive_evaluation(replenish_a)
        async with original_automations_session(
            begin_transaction=begin_transaction, with_for_update=with_for_update
        ) as s:
            yield s

    monkeypatch.setattr(triggers, "automations_session", replenish_a_before_b)
    await triggers.reactive_evaluation(event)
    assert actions_publish.await_count == 2

    first_payload = actions_publish.await_args_list[0].args[0]
    second_payload = actions_publish.await_args_list[1].args[0]
    first_action = TriggeredAction.model_validate_json(first_payload)
    second_action = TriggeredAction.model_validate_json(second_payload)
    assert first_action.id != second_action.id
    assert first_action.idempotency_key() != second_action.idempotency_key()

    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=first_payload, attributes={}))
        await action_handler(MemoryMessage(data=second_payload, attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id])),
    )
    assert len(created_runs) == 2


async def test_compound_partial_threshold_preserves_multiple_completions_for_one_event(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
):
    """A `CompoundTrigger(require=2)` with 4 reactive children matching the same
    event legitimately completes twice in one delivery; both completions must
    receive distinct invocation IDs and create two flow runs."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"repro-compound-2of4-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"repro-compound-2of4-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_id = deployment.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-compound-2of4-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require=2,
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"repro.quad"},
                        posture=Posture.Reactive,
                        threshold=1,
                    )
                    for _ in range(4)
                ],
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.quad",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(event)
    assert actions_publish.await_count == 2

    published_payloads = [call.args[0] for call in actions_publish.await_args_list]
    first_action = TriggeredAction.model_validate_json(published_payloads[0])
    second_action = TriggeredAction.model_validate_json(published_payloads[1])
    assert first_action.id != second_action.id
    assert first_action.idempotency_key() != second_action.idempotency_key()

    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=published_payloads[0], attributes={}))
        await action_handler(MemoryMessage(data=published_payloads[1], attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id])),
    )
    assert len(created_runs) == 2


async def test_single_child_compound_all_wrapper_preserves_inner_any_completions(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
):
    """A single-child `CompoundTrigger(require='all')` wrapping a
    `CompoundTrigger(require='any')` with two matching leaves must forward both
    distinct completing child IDs so both actions keep distinct invocation IDs."""
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-nested-wrapper-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"repro.nested"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"repro.nested"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    )
                ],
            ),
            actions=[actions.DoNothing()],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.nested",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(event)
    assert actions_publish.await_count == 2

    first_action = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[0].args[0]
    )
    second_action = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[1].args[0]
    )
    assert first_action.id != second_action.id
    assert first_action.idempotency_key() != second_action.idempotency_key()


async def test_multi_child_compound_all_with_inner_any_preserves_multiple_completions(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """An outer `CompoundTrigger(require='all')` with two `require='any'`
    children (each having two matching leaves) legitimately completes twice when
    leaf evaluation interleaves across subtrees (A1, B1, A2, B2); both
    completions must receive distinct invocation IDs and stay stable on retry."""
    leaf_a1 = EventTrigger(
        expect={"repro.interleaved"}, posture=Posture.Reactive, threshold=1
    )
    leaf_a2 = EventTrigger(
        expect={"repro.interleaved"}, posture=Posture.Reactive, threshold=1
    )
    leaf_b1 = EventTrigger(
        expect={"repro.interleaved"}, posture=Posture.Reactive, threshold=1
    )
    leaf_b2 = EventTrigger(
        expect={"repro.interleaved"}, posture=Posture.Reactive, threshold=1
    )
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-interleaved-nested-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[leaf_a1, leaf_a2],
                    ),
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[leaf_b1, leaf_b2],
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    assert isinstance(automation.trigger, CompoundTrigger)
    inner_a, inner_b = automation.trigger.triggers
    assert isinstance(inner_a, CompoundTrigger)
    assert isinstance(inner_b, CompoundTrigger)
    interleaved = [
        inner_a.triggers[0],
        inner_b.triggers[0],
        inner_a.triggers[1],
        inner_b.triggers[1],
    ]
    monkeypatch.setattr(
        triggers, "find_interested_triggers", lambda _event: interleaved
    )

    event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.interleaved",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(event)
    assert actions_publish.await_count == 2

    first_action = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[0].args[0]
    )
    second_action = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[1].args[0]
    )
    assert first_action.id != second_action.id
    assert first_action.idempotency_key() != second_action.idempotency_key()


async def test_proactive_compound_any_with_shared_after_event_produces_distinct_ids(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    advance_time: Callable[[timedelta], DateTime],
    actions_publish: mock.AsyncMock,
):
    """Two proactive children under `CompoundTrigger(require='any')` whose windows
    start from the same `after` event both carry `bucket.last_event` when they
    expire; both proactive completions must receive distinct `uuid7()` IDs."""
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-proactive-any-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require="any",
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        after={"repro.started"},
                        expect={"repro.finished"},
                        posture=Posture.Proactive,
                        threshold=1,
                        within=timedelta(seconds=10),
                    ),
                    EventTrigger(
                        after={"repro.started"},
                        expect={"repro.finished"},
                        posture=Posture.Proactive,
                        threshold=1,
                        within=timedelta(seconds=10),
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    start_event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.started",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(start_event)
    assert actions_publish.await_count == 0

    advance_time(timedelta(seconds=15))
    await triggers.evaluate_proactive_triggers()
    assert actions_publish.await_count == 2

    first_action = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[0].args[0]
    )
    second_action = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[1].args[0]
    )
    assert first_action.triggering_event is not None
    assert second_action.triggering_event is not None
    assert first_action.triggering_event.id == start_event.id
    assert second_action.triggering_event.id == start_event.id
    assert first_action.id != second_action.id
    assert first_action.idempotency_key() != second_action.idempotency_key()


async def test_compound_any_partial_commit_redelivery_preserves_second_child_invocation(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """When child 1 of a `CompoundTrigger(require='any')` commits its nonzero-window
    bucket and child 2 fails before publishing, redelivery skips child 1 (whose
    bucket already advanced) and fires child 2; child 2's invocation ID must remain
    distinct from child 1's already-committed invocation."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"repro-partial-any-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"repro-partial-any-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_id = deployment.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-partial-any-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require="any",
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"repro.partial"},
                        posture=Posture.Reactive,
                        threshold=1,
                        within=timedelta(seconds=30),
                    ),
                    EventTrigger(
                        expect={"repro.partial"},
                        posture=Posture.Reactive,
                        threshold=1,
                        within=timedelta(seconds=30),
                    ),
                ],
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    assert isinstance(automation.trigger, CompoundTrigger)
    ordered_children = list(automation.trigger.triggers)
    monkeypatch.setattr(
        triggers, "find_interested_triggers", lambda _event: ordered_children
    )

    event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.partial",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )

    # First delivery: child 1 publishes and commits; child 2 fails during publish.
    publish_calls = 0

    async def fail_second_publish(*args: Any, **kwargs: Any) -> None:
        nonlocal publish_calls
        publish_calls += 1
        if publish_calls == 2:
            raise RuntimeError("transient broker error on child 2")

    actions_publish.side_effect = fail_second_publish
    with pytest.raises(RuntimeError, match="transient broker error on child 2"):
        await triggers.reactive_evaluation(event)

    # Redelivery: child 1 is skipped (its bucket advanced), child 2 succeeds.
    actions_publish.side_effect = None
    await triggers.reactive_evaluation(event)

    # Call 0 = child 1 (succeeded), Call 1 = child 2 (raised), Call 2 = child 2 (retry)
    assert actions_publish.await_count == 3
    child_1_payload = actions_publish.await_args_list[0].args[0]
    child_2_retry_payload = actions_publish.await_args_list[2].args[0]
    child_1_action = TriggeredAction.model_validate_json(child_1_payload)
    child_2_action = TriggeredAction.model_validate_json(child_2_retry_payload)
    assert child_1_action.id != child_2_action.id
    assert child_1_action.idempotency_key() != child_2_action.idempotency_key()

    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=child_1_payload, attributes={}))
        await action_handler(MemoryMessage(data=child_2_retry_payload, attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id])),
    )
    assert len(created_runs) == 2


async def test_compound_2_of_4_partial_commit_redelivery_preserves_second_deployment_run(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """For a `CompoundTrigger(require=2)` with 4 matching reactive children
    using nonzero windows, if A and B commit completion #1, C commits its
    pending firing, and evaluation is interrupted before D commits, redelivery
    skips A, B, and C (their buckets advanced) and completes with C+D. Both
    completions must receive distinct invocation IDs and create 2 flow runs."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"repro-partial-2of4-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"repro-partial-2of4-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_id = deployment.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-partial-2of4-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require=2,
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"repro.partial_2of4"},
                        posture=Posture.Reactive,
                        threshold=1,
                        within=timedelta(seconds=30),
                    )
                    for _ in range(4)
                ],
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    assert isinstance(automation.trigger, CompoundTrigger)
    ordered_children = list(automation.trigger.triggers)
    monkeypatch.setattr(
        triggers, "find_interested_triggers", lambda _event: ordered_children
    )

    event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.partial_2of4",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )

    # First delivery: A, B (completion #1), and C commit; interrupt just before
    # D's transaction starts.
    original_automations_session = triggers.automations_session
    session_calls = 0

    @asynccontextmanager
    async def interrupt_fourth_child(
        begin_transaction: bool = False, with_for_update: bool = False
    ):
        nonlocal session_calls
        session_calls += 1
        if session_calls == 4:
            raise RuntimeError("simulated interruption before fourth child")
        async with original_automations_session(
            begin_transaction=begin_transaction, with_for_update=with_for_update
        ) as s:
            yield s

    monkeypatch.setattr(triggers, "automations_session", interrupt_fourth_child)
    with pytest.raises(
        RuntimeError, match="simulated interruption before fourth child"
    ):
        await triggers.reactive_evaluation(event)
    assert actions_publish.await_count == 1

    # Redelivery: A, B, and C are skipped (buckets advanced); D completes with C.
    monkeypatch.setattr(triggers, "automations_session", original_automations_session)
    await triggers.reactive_evaluation(event)
    assert actions_publish.await_count == 2

    first_payload = actions_publish.await_args_list[0].args[0]
    second_payload = actions_publish.await_args_list[1].args[0]
    first_action = TriggeredAction.model_validate_json(first_payload)
    second_action = TriggeredAction.model_validate_json(second_payload)
    assert first_action.id != second_action.id
    assert first_action.idempotency_key() != second_action.idempotency_key()

    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=first_payload, attributes={}))
        await action_handler(MemoryMessage(data=second_payload, attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id])),
    )
    assert len(created_runs) == 2


async def test_compound_all_lost_broker_ack_retry_preserves_single_deployment_run(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
):
    """For `all(A, B)` with A pending, if B completes the trigger and the broker
    accepts `RunDeployment` before losing the acknowledgment, `reactive_evaluation`
    still commits the consumed child firing A so retrying B does not fire a second
    deployment run."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"repro-lost-ack-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"repro-lost-ack-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_id = deployment.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"repro-lost-ack-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"repro.child_a"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    EventTrigger(
                        expect={"repro.child_b"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                ],
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    event_a = ReceivedEvent(
        occurred=frozen_time,
        event="repro.child_a",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(event_a)
    assert actions_publish.await_count == 0

    event_b = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=1),
        event="repro.child_b",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time + timedelta(seconds=1),
    )

    accepted_payloads: list[bytes] = []

    async def accept_then_lose_ack(data: bytes, attributes: dict[str, str]) -> None:
        accepted_payloads.append(data)
        if len(accepted_payloads) == 1:
            raise TimeoutError("simulated lost broker ack")

    actions_publish.side_effect = accept_then_lose_ack

    with pytest.raises(TimeoutError, match="simulated lost broker ack"):
        await triggers.reactive_evaluation(event_b)
    assert len(accepted_payloads) == 1

    # Retrying B must not re-fire `all(A, B)` because A's child firing was
    # already committed as consumed.
    await triggers.reactive_evaluation(event_b)
    assert len(accepted_payloads) == 1

    async with actions.consumer() as action_handler:
        for payload in accepted_payloads:
            await action_handler(MemoryMessage(data=payload, attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id])),
    )
    assert len(created_runs) == 1


async def test_reactive_two_windows_after_failed_publish_preserves_both_deployment_runs(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
):
    """When publishing fails before broker acceptance, the full bucket is committed.
    If a later event arrives after the window expires and before redelivery, both
    windows must preserve their own triggering event and get distinct action IDs."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"two-window-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"two-window-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_id = deployment.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="two-window-reactive",
            trigger=EventTrigger(
                expect={"repro.window_event"},
                posture=Posture.Reactive,
                threshold=1,
                within=timedelta(seconds=5),
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    event_1 = ReceivedEvent(
        occurred=frozen_time,
        event="repro.window_event",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    event_2 = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=6),
        event="repro.window_event",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time + timedelta(seconds=6),
    )

    accepted_payloads: list[bytes] = []
    publish_attempts = 0

    async def fail_first_publish_then_accept(
        data: bytes, attributes: dict[str, str]
    ) -> None:
        nonlocal publish_attempts
        publish_attempts += 1
        if publish_attempts == 1:
            raise ConnectionError("simulated publish failure before broker accept")
        accepted_payloads.append(data)

    actions_publish.side_effect = fail_first_publish_then_accept

    with pytest.raises(
        ConnectionError, match="simulated publish failure before broker accept"
    ):
        await triggers.reactive_evaluation(event_1)
    assert len(accepted_payloads) == 0

    # Event 2 arrives 6s later (past the 5s window) before Event 1 is redelivered.
    # Both windows fire: window 1 keeps event_1, window 2 uses event_2.
    await triggers.reactive_evaluation(event_2)
    assert len(accepted_payloads) == 2

    triggered_actions = [
        TriggeredAction.model_validate_json(payload) for payload in accepted_payloads
    ]
    assert [
        a.triggering_event.id if a.triggering_event else None for a in triggered_actions
    ] == [event_1.id, event_2.id]
    assert triggered_actions[0].id != triggered_actions[1].id
    assert (
        triggered_actions[0].idempotency_key() != triggered_actions[1].idempotency_key()
    )

    # A subsequent redelivery of event_1 falls before the new bucket's start and is ignored.
    await triggers.reactive_evaluation(event_1)
    assert len(accepted_payloads) == 2

    async with actions.consumer() as action_handler:
        for payload in accepted_payloads:
            await action_handler(MemoryMessage(data=payload, attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id])),
    )
    assert len(created_runs) == 2


async def test_proactive_late_expected_event_preserves_inferred_deployment(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
):
    """When a proactive trigger's expected event arrives after the window expires
    (before the periodic sweep), the firing keeps the late event as its
    `triggering_event` (matching existing behavior) so inferred actions target the
    same deployment, while still using a `uuid7` invocation ID."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"proactive-late-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment_a = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"proactive-late-deployment-a-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_b = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"proactive-late-deployment-b-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_a_id = deployment_a.id
    deployment_b_id = deployment_b.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"proactive-late-event-{uuid4().hex[:8]}",
            trigger=EventTrigger(
                after={"repro.started"},
                expect={"repro.finished"},
                posture=Posture.Proactive,
                threshold=1,
                within=timedelta(seconds=10),
            ),
            actions=[actions.RunDeployment(source="inferred")],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    started_event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.started",
        resource={"prefect.resource.id": "repro.resource.1"},
        related=[
            {
                "prefect.resource.id": f"prefect.deployment.{deployment_a_id}",
                "prefect.resource.role": "deployment",
            }
        ],
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(started_event)
    assert actions_publish.await_count == 0

    late_finished_event = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=11),
        event="repro.finished",
        resource={"prefect.resource.id": "repro.resource.1"},
        related=[
            {
                "prefect.resource.id": f"prefect.deployment.{deployment_b_id}",
                "prefect.resource.role": "deployment",
            }
        ],
        id=uuid4(),
        received=frozen_time + timedelta(seconds=11),
    )
    await triggers.reactive_evaluation(late_finished_event)
    assert actions_publish.await_count == 1

    payload = actions_publish.await_args_list[0].args[0]
    triggered_action = TriggeredAction.model_validate_json(payload)
    assert triggered_action.triggering_event is not None
    assert triggered_action.triggering_event.id == late_finished_event.id
    assert triggered_action.id.version == 7

    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=payload, attributes={}))

    runs_a = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(
            id=DeploymentFilterId(any_=[deployment_a_id])
        ),
    )
    runs_b = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(
            id=DeploymentFilterId(any_=[deployment_b_id])
        ),
    )
    assert len(runs_a) == 0
    assert len(runs_b) == 1


async def test_reactive_threshold_zero_late_expected_event_preserves_inferred_deployment(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
):
    """For a reactive trigger with `after`, `expect`, `threshold=0`, and a 10s
    window, an expected event arriving at 11s fires the expired bucket (which has
    counted 0 expected events) and must keep the late expected event as
    `triggering_event` so inferred `RunDeployment` targets its deployment."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"reactive-zero-late-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment_a = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"reactive-zero-late-deployment-a-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_b = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"reactive-zero-late-deployment-b-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_a_id = deployment_a.id
    deployment_b_id = deployment_b.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"reactive-zero-late-event-{uuid4().hex[:8]}",
            trigger=EventTrigger(
                after={"repro.started"},
                expect={"repro.finished"},
                posture=Posture.Reactive,
                threshold=0,
                within=timedelta(seconds=10),
            ),
            actions=[actions.RunDeployment(source="inferred")],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    started_event = ReceivedEvent(
        occurred=frozen_time,
        event="repro.started",
        resource={"prefect.resource.id": "repro.resource.1"},
        related=[
            {
                "prefect.resource.id": f"prefect.deployment.{deployment_a_id}",
                "prefect.resource.role": "deployment",
            }
        ],
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(started_event)
    assert actions_publish.await_count == 0

    late_finished_event = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=11),
        event="repro.finished",
        resource={"prefect.resource.id": "repro.resource.1"},
        related=[
            {
                "prefect.resource.id": f"prefect.deployment.{deployment_b_id}",
                "prefect.resource.role": "deployment",
            }
        ],
        id=uuid4(),
        received=frozen_time + timedelta(seconds=11),
    )
    await triggers.reactive_evaluation(late_finished_event)
    assert actions_publish.await_count == 1

    payload = actions_publish.await_args_list[0].args[0]
    triggered_action = TriggeredAction.model_validate_json(payload)
    assert triggered_action.triggering_event is not None
    assert triggered_action.triggering_event.id == late_finished_event.id

    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=payload, attributes={}))

    runs_a = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(
            id=DeploymentFilterId(any_=[deployment_a_id])
        ),
    )
    runs_b = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(
            id=DeploymentFilterId(any_=[deployment_b_id])
        ),
    )
    assert len(runs_a) == 0
    assert len(runs_b) == 1


async def test_reactive_threshold_zero_expired_empty_bucket_preserves_distinct_runs(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """For a standalone reactive trigger with `threshold=0`, nonzero `within`,
    and no `after`, an earlier firing leaves an empty next bucket. When the next
    event arrives after that bucket expires, both the expired empty bucket and
    the new bucket fire with distinct, stable action IDs so replaying the second
    event after a commit timeout still produces exactly three runs."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"reactive-zero-two-window-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"reactive-zero-two-window-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_id = deployment.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"reactive-zero-two-window-{uuid4().hex[:8]}",
            trigger=EventTrigger(
                expect={"repro.window_event"},
                posture=Posture.Reactive,
                threshold=0,
                within=timedelta(seconds=5),
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    event_1 = ReceivedEvent(
        occurred=frozen_time,
        event="repro.window_event",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(event_1)
    assert actions_publish.await_count == 1

    # event_1 opened the next empty bucket [T+5s, T+10s). event_2 at T+12s arrives
    # after that bucket expires, firing both the expired empty bucket and the new
    # bucket. Simulate a commit timeout and replay event_2.
    event_2 = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=12),
        event="repro.window_event",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time + timedelta(seconds=12),
    )

    original_automations_session = triggers.automations_session
    fail_next_commit = True

    @asynccontextmanager
    async def flaky_automations_session(
        begin_transaction: bool = False,
        with_for_update: bool = False,
    ):
        async with original_automations_session(
            begin_transaction=begin_transaction, with_for_update=with_for_update
        ) as tx_session:
            if fail_next_commit:
                original_commit = tx_session.commit

                async def failing_commit() -> None:
                    nonlocal fail_next_commit
                    if fail_next_commit:
                        fail_next_commit = False
                        raise TimeoutError("Simulated Postgres commit timeout")
                    await original_commit()

                monkeypatch.setattr(tx_session, "commit", failing_commit)
            yield tx_session

    monkeypatch.setattr(triggers, "automations_session", flaky_automations_session)

    with pytest.raises(TimeoutError, match="Simulated Postgres commit timeout"):
        await triggers.reactive_evaluation(event_2)
    assert actions_publish.await_count == 3

    # Replay event_2 after commit recovery.
    await triggers.reactive_evaluation(event_2)
    assert actions_publish.await_count == 5

    payloads = [call.args[0] for call in actions_publish.await_args_list]
    triggered_actions = [TriggeredAction.model_validate_json(p) for p in payloads]
    assert triggered_actions[1].id != triggered_actions[2].id
    assert triggered_actions[1].id == triggered_actions[3].id
    assert triggered_actions[2].id == triggered_actions[4].id
    assert len({a.id for a in triggered_actions}) == 3
    assert len({a.idempotency_key() for a in triggered_actions}) == 3

    async with actions.consumer() as action_handler:
        for payload in payloads:
            await action_handler(MemoryMessage(data=payload, attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id])),
    )
    assert len(created_runs) == 3


async def test_compound_trigger_late_event_after_failed_publish_preserves_event_selection(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
):
    """Composite child triggers preserve the existing `triggering_event or
    bucket.last_event` selection when a late event fires an expired bucket after
    an earlier failed publish."""
    flow_a = await flows.create_flow(
        session=session,
        flow=Flow(name=f"compound-late-flow-a-{uuid4().hex[:8]}"),
    )
    flow_b = await flows.create_flow(
        session=session,
        flow=Flow(name=f"compound-late-flow-b-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment_a = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"compound-late-dep-a-{uuid4().hex[:8]}",
            flow_id=flow_a.id,
        ),
    )
    deployment_b = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"compound-late-dep-b-{uuid4().hex[:8]}",
            flow_id=flow_b.id,
        ),
    )
    deployment_a_id = deployment_a.id
    deployment_b_id = deployment_b.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"compound-late-event-{uuid4().hex[:8]}",
            trigger=CompoundTrigger(
                require="any",
                within=timedelta(seconds=60),
                triggers=[
                    EventTrigger(
                        expect={"repro.compound_window"},
                        posture=Posture.Reactive,
                        threshold=1,
                        within=timedelta(seconds=5),
                    ),
                ],
            ),
            actions=[actions.RunDeployment(source="inferred")],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    event_1 = ReceivedEvent(
        occurred=frozen_time,
        event="repro.compound_window",
        resource={"prefect.resource.id": f"prefect.deployment.{deployment_a_id}"},
        id=uuid4(),
        received=frozen_time,
    )
    actions_publish.side_effect = [RuntimeError("broker down"), None, None]
    with pytest.raises(RuntimeError, match="broker down"):
        await triggers.reactive_evaluation(event_1)

    event_2 = ReceivedEvent(
        occurred=frozen_time + timedelta(seconds=6),
        event="repro.compound_window",
        resource={"prefect.resource.id": f"prefect.deployment.{deployment_b_id}"},
        id=uuid4(),
        received=frozen_time + timedelta(seconds=6),
    )
    await triggers.reactive_evaluation(event_2)
    assert actions_publish.await_count == 3

    # Both the expired bucket and the new bucket fired using event_2 (deployment_b),
    # matching existing composite trigger behavior.
    second_payload = actions_publish.await_args_list[1].args[0]
    third_payload = actions_publish.await_args_list[2].args[0]
    second_action = TriggeredAction.model_validate_json(second_payload)
    third_action = TriggeredAction.model_validate_json(third_payload)
    assert second_action.triggering_event is not None
    assert second_action.triggering_event.id == event_2.id
    assert third_action.triggering_event is not None
    assert third_action.triggering_event.id == event_2.id

    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=second_payload, attributes={}))
        await action_handler(MemoryMessage(data=third_payload, attributes={}))

    runs_a = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(
            id=DeploymentFilterId(any_=[deployment_a_id])
        ),
    )
    runs_b = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(
            id=DeploymentFilterId(any_=[deployment_b_id])
        ),
    )
    assert len(runs_a) == 0
    assert len(runs_b) == 2


async def test_reactive_threshold_zero_after_pending_redelivery_deduplicates_deployment_run(
    cleared_buckets: None,
    cleared_automations: None,
    session: AsyncSession,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    actions_publish: mock.AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    """For a reactive `threshold=0` trigger with `after` and empty `expect` (like
    the pending-run trigger), replaying the `after` event after a commit timeout
    must produce the same deterministic `TriggeredAction.id` and a single run."""
    flow = await flows.create_flow(
        session=session,
        flow=Flow(name=f"reactive-zero-pending-flow-{uuid4().hex[:8]}"),
    )
    await session.flush()
    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name=f"reactive-zero-pending-deployment-{uuid4().hex[:8]}",
            flow_id=flow.id,
        ),
    )
    deployment_id = deployment.id
    await session.commit()

    automation = await automations.create_automation(
        automations_session,
        Automation(
            name=f"reactive-zero-pending-{uuid4().hex[:8]}",
            trigger=EventTrigger(
                match={"prefect.resource.id": "prefect.flow-run.*"},
                for_each={"prefect.resource.id"},
                after={"prefect.flow-run.pending"},
                expect=set(),
                posture=Posture.Reactive,
                threshold=0,
            ),
            actions=[
                actions.RunDeployment(
                    source="selected",
                    deployment_id=deployment.id,
                )
            ],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    pending_event = ReceivedEvent(
        occurred=frozen_time,
        event="prefect.flow-run.pending",
        resource={"prefect.resource.id": f"prefect.flow-run.{uuid4()}"},
        id=uuid4(),
        received=frozen_time,
    )

    original_automations_session = triggers.automations_session
    fail_next_commit = True

    @asynccontextmanager
    async def flaky_automations_session(
        begin_transaction: bool = False,
        with_for_update: bool = False,
    ):
        async with original_automations_session(
            begin_transaction=begin_transaction, with_for_update=with_for_update
        ) as tx_session:
            if fail_next_commit:
                original_commit = tx_session.commit

                async def failing_commit() -> None:
                    nonlocal fail_next_commit
                    if fail_next_commit:
                        fail_next_commit = False
                        raise TimeoutError("Simulated Postgres commit timeout")
                    await original_commit()

                monkeypatch.setattr(tx_session, "commit", failing_commit)
            yield tx_session

    monkeypatch.setattr(triggers, "automations_session", flaky_automations_session)

    with pytest.raises(TimeoutError, match="Simulated Postgres commit timeout"):
        await triggers.reactive_evaluation(pending_event)
    assert actions_publish.await_count == 1

    # Replay the same event after commit recovery.
    await triggers.reactive_evaluation(pending_event)
    assert actions_publish.await_count == 2

    first_payload = actions_publish.await_args_list[0].args[0]
    second_payload = actions_publish.await_args_list[1].args[0]
    first_action = TriggeredAction.model_validate_json(first_payload)
    second_action = TriggeredAction.model_validate_json(second_payload)
    assert first_action.id == second_action.id
    assert first_action.idempotency_key() == second_action.idempotency_key()

    async with actions.consumer() as action_handler:
        await action_handler(MemoryMessage(data=first_payload, attributes={}))
        await action_handler(MemoryMessage(data=second_payload, attributes={}))

    created_runs = await flow_runs.read_flow_runs(
        session=session,
        deployment_filter=DeploymentFilter(id=DeploymentFilterId(any_=[deployment_id])),
    )
    assert len(created_runs) == 1


async def test_reactive_evaluation_commits_bucket_on_after_only_continue(
    cleared_buckets: None,
    cleared_automations: None,
    automations_session: AsyncSession,
    frozen_time: DateTime,
    act: mock.AsyncMock,
):
    automation = await automations.create_automation(
        automations_session,
        Automation(
            name="after-only-commit",
            trigger=EventTrigger(
                after={"repro.started"},
                expect={"repro.finished"},
                posture=Posture.Reactive,
                threshold=1,
                within=timedelta(minutes=5),
            ),
            actions=[actions.DoNothing()],
        ),
    )
    await automations_session.commit()
    triggers.load_automation(automation)

    started = ReceivedEvent(
        occurred=frozen_time,
        event="repro.started",
        resource={"prefect.resource.id": "repro.resource.1"},
        id=uuid4(),
        received=frozen_time,
    )
    await triggers.reactive_evaluation(started)

    act.assert_not_awaited()
    trigger = triggers.triggers[automation.trigger.id]
    bucket = await triggers.read_bucket(automations_session, trigger, ())
    assert bucket is not None
    assert bucket.count == 0
