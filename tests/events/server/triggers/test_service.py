import asyncio
import datetime
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Callable
from unittest import mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from prefect.server.events import actions, triggers
from prefect.server.events.ordering import get_triggers_causal_ordering
from prefect.server.events.schemas.automations import (
    Automation,
    CompoundTrigger,
    EventTrigger,
    Firing,
    Posture,
    ReceivedEvent,
    TriggeredAction,
    TriggerState,
)
from prefect.server.events.services.triggers import ReactiveTriggers
from prefect.server.utilities.messaging import MessageHandler
from prefect.server.utilities.messaging.memory import MemoryMessage
from prefect.types import DateTime
from prefect.types._datetime import now

pytestmark = pytest.mark.clear_db


async def test_acting_publishes_an_action_message_from_a_reactive_event(
    frozen_time: DateTime,
    arachnophobia: Automation,
    daddy_long_legs_walked: ReceivedEvent,
    actions_publish: mock.AsyncMock,
    create_actions_publisher: mock.MagicMock,
):
    firing = Firing(
        trigger=arachnophobia.trigger,
        trigger_states=[TriggerState.Triggered],
        triggered=frozen_time,
        triggering_labels={"hello": "world"},
        triggering_event=daddy_long_legs_walked,
    )
    await triggers.act(firing)

    assert actions_publish.await_count == 1
    assert actions_publish.await_args
    action_message: bytes = actions_publish.await_args_list[0].args[0]

    create_actions_publisher.assert_called_with()

    parsed = TriggeredAction.model_validate_json(action_message)
    assert parsed == TriggeredAction(
        automation=arachnophobia,
        firing=firing,
        triggered=frozen_time,
        triggering_labels={"hello": "world"},
        triggering_event=daddy_long_legs_walked,
        action=actions.DoNothing(),
        id=parsed.id,
        automation_triggered_event_id=parsed.automation_triggered_event_id,
    )


async def test_acting_publishes_an_action_message_from_a_proactive_trigger(
    frozen_time: DateTime,
    arachnophobia: Automation,
    actions_publish: mock.AsyncMock,
    create_actions_publisher: mock.MagicMock,
):
    firing = Firing(
        trigger=arachnophobia.trigger,
        trigger_states=[TriggerState.Triggered],
        triggered=frozen_time,
        triggering_labels={"hello": "world"},
    )
    await triggers.act(firing)

    assert actions_publish.await_count == 1
    assert actions_publish.await_args

    action_message: bytes = actions_publish.await_args_list[0].args[0]

    create_actions_publisher.assert_called_with()

    parsed = TriggeredAction.model_validate_json(action_message)
    assert parsed == TriggeredAction(
        triggered=frozen_time,
        automation=arachnophobia,
        firing=firing,
        triggering_labels={"hello": "world"},
        triggering_event=None,
        action=actions.DoNothing(),
        id=parsed.id,
        automation_triggered_event_id=parsed.automation_triggered_event_id,
    )


async def test_acting_produces_deterministic_id_for_redelivered_event(
    frozen_time: DateTime,
    daddy_long_legs_walked: ReceivedEvent,
    actions_publish: mock.AsyncMock,
):
    automation = Automation(
        name="Multi-action automation",
        trigger=EventTrigger(
            expect={"animal.walked"},
            posture=Posture.Reactive,
            threshold=1,
        ),
        actions=[actions.DoNothing()],
        actions_on_trigger=[actions.DoNothing()],
        actions_on_resolve=[actions.DoNothing()],
    )

    firing_1 = Firing(
        trigger=automation.trigger,
        trigger_states={TriggerState.Triggered, TriggerState.Resolved},
        triggered=frozen_time,
        triggering_event=daddy_long_legs_walked,
    )
    firing_2 = Firing(
        trigger=automation.trigger,
        trigger_states={TriggerState.Triggered, TriggerState.Resolved},
        triggered=frozen_time + timedelta(seconds=5),
        triggering_event=daddy_long_legs_walked,
    )

    await triggers.act(firing_1)
    await triggers.act(firing_2)

    assert actions_publish.await_count == 6
    parsed = [
        TriggeredAction.model_validate_json(call.args[0])
        for call in actions_publish.await_args_list
    ]
    first_delivery = parsed[:3]
    second_delivery = parsed[3:]

    assert [a.id for a in first_delivery] == [a.id for a in second_delivery]
    assert [a.idempotency_key() for a in first_delivery] == [
        a.idempotency_key() for a in second_delivery
    ]
    assert len({a.id for a in first_delivery}) == 3


async def test_acting_produces_distinct_ids_for_different_events(
    frozen_time: DateTime,
    arachnophobia: Automation,
    daddy_long_legs_walked: ReceivedEvent,
    actions_publish: mock.AsyncMock,
):
    second_event = daddy_long_legs_walked.model_copy(update={"id": uuid4()})

    await triggers.act(
        Firing(
            trigger=arachnophobia.trigger,
            trigger_states={TriggerState.Triggered},
            triggered=frozen_time,
            triggering_event=daddy_long_legs_walked,
        )
    )
    await triggers.act(
        Firing(
            trigger=arachnophobia.trigger,
            trigger_states={TriggerState.Triggered},
            triggered=frozen_time,
            triggering_event=second_event,
        )
    )

    assert actions_publish.await_count == 2
    first = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[0].args[0]
    )
    second = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[1].args[0]
    )
    assert first.id != second.id
    assert first.idempotency_key() != second.idempotency_key()


async def test_acting_produces_distinct_ids_for_different_compound_child_triggers(
    frozen_time: DateTime,
    daddy_long_legs_walked: ReceivedEvent,
    actions_publish: mock.AsyncMock,
):
    child_1 = EventTrigger(
        expect={"animal.walked"},
        posture=Posture.Reactive,
        threshold=1,
    )
    child_2 = EventTrigger(
        expect={"animal.walked"},
        posture=Posture.Reactive,
        threshold=1,
    )
    automation = Automation(
        name="Compound any automation",
        trigger=CompoundTrigger(
            require="any",
            within=timedelta(seconds=10),
            triggers=[child_1, child_2],
        ),
        actions=[actions.DoNothing()],
    )
    assert isinstance(automation.trigger, CompoundTrigger)

    child_1_firing = Firing(
        trigger=automation.trigger.triggers[0],
        trigger_states={TriggerState.Triggered},
        triggered=frozen_time,
        triggering_event=daddy_long_legs_walked,
    )
    child_2_firing = Firing(
        trigger=automation.trigger.triggers[1],
        trigger_states={TriggerState.Triggered},
        triggered=frozen_time,
        triggering_event=daddy_long_legs_walked,
    )

    await triggers.act(
        Firing(
            trigger=automation.trigger,
            trigger_states={TriggerState.Triggered},
            triggered=frozen_time,
            triggering_firings=[child_1_firing],
            triggering_event=daddy_long_legs_walked,
        )
    )
    await triggers.act(
        Firing(
            trigger=automation.trigger,
            trigger_states={TriggerState.Triggered},
            triggered=frozen_time,
            triggering_firings=[child_2_firing],
            triggering_event=daddy_long_legs_walked,
        )
    )

    assert actions_publish.await_count == 2
    first = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[0].args[0]
    )
    second = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[1].args[0]
    )
    assert first.id != second.id


async def test_acting_produces_distinct_ids_for_composite_trigger_firings(
    frozen_time: DateTime,
    daddy_long_legs_walked: ReceivedEvent,
    actions_publish: mock.AsyncMock,
):
    child_a = EventTrigger(
        expect={"animal.a"},
        posture=Posture.Reactive,
        threshold=1,
    )
    child_b = EventTrigger(
        expect={"animal.walked"},
        posture=Posture.Reactive,
        threshold=1,
    )
    automation = Automation(
        name="Compound all automation",
        trigger=CompoundTrigger(
            require="all",
            within=timedelta(seconds=10),
            triggers=[child_a, child_b],
        ),
        actions=[actions.DoNothing()],
    )
    assert isinstance(automation.trigger, CompoundTrigger)

    event_a = daddy_long_legs_walked.model_copy(
        update={"id": uuid4(), "event": "animal.a"}
    )
    firing_a = Firing(
        trigger=automation.trigger.triggers[0],
        trigger_states={TriggerState.Triggered},
        triggered=frozen_time,
        triggering_event=event_a,
    )
    firing_b = Firing(
        trigger=automation.trigger.triggers[1],
        trigger_states={TriggerState.Triggered},
        triggered=frozen_time + timedelta(seconds=1),
        triggering_event=daddy_long_legs_walked,
    )

    # Composite triggers retain fresh uuid7() invocation IDs.
    for offset in (1, 2):
        await triggers.act(
            Firing(
                trigger=automation.trigger,
                trigger_states={TriggerState.Triggered},
                triggered=frozen_time + timedelta(seconds=offset),
                triggering_firings=[firing_a, firing_b],
                triggering_event=daddy_long_legs_walked,
            )
        )

    assert actions_publish.await_count == 2
    first = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[0].args[0]
    )
    second = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[1].args[0]
    )
    assert first.id != second.id
    assert first.idempotency_key() != second.idempotency_key()


async def test_acting_produces_distinct_ids_for_proactive_firings_without_event(
    frozen_time: DateTime,
    arachnophobia: Automation,
    actions_publish: mock.AsyncMock,
):
    firing = Firing(
        trigger=arachnophobia.trigger,
        trigger_states={TriggerState.Triggered},
        triggered=frozen_time,
        triggering_event=None,
    )
    await triggers.act(firing)
    await triggers.act(firing)

    assert actions_publish.await_count == 2
    first = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[0].args[0]
    )
    second = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[1].args[0]
    )
    assert first.id != second.id


async def test_acting_produces_distinct_ids_for_proactive_firings_with_same_event(
    frozen_time: DateTime,
    daddy_long_legs_walked: ReceivedEvent,
    actions_publish: mock.AsyncMock,
):
    proactive = Automation(
        name="proactive-with-event",
        trigger=EventTrigger(
            expect={"animal.walked"},
            posture=Posture.Proactive,
            threshold=1,
            within=timedelta(seconds=10),
        ),
        actions=[actions.DoNothing()],
    )
    firing = Firing(
        trigger=proactive.trigger,
        trigger_states={TriggerState.Triggered},
        triggered=frozen_time,
        triggering_event=daddy_long_legs_walked,
    )
    await triggers.act(firing)
    await triggers.act(firing)

    assert actions_publish.await_count == 2
    first = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[0].args[0]
    )
    second = TriggeredAction.model_validate_json(
        actions_publish.await_args_list[1].args[0]
    )
    assert first.id != second.id
    assert first.idempotency_key() != second.idempotency_key()


@pytest.fixture(autouse=True)
def load_automations(monkeypatch: pytest.MonkeyPatch) -> mock.AsyncMock:
    m = mock.AsyncMock()
    m.return_value = []
    monkeypatch.setattr("prefect.server.events.triggers.load_automations", m)
    return m


@pytest.fixture(autouse=True)
def read_automation_state_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> mock.AsyncMock:
    m = mock.AsyncMock(return_value=(None, 0))
    monkeypatch.setattr(
        "prefect.server.events.triggers.read_automation_state_snapshot", m
    )
    return m


@pytest.fixture(autouse=True)
def periodic_evaluation(monkeypatch: pytest.MonkeyPatch) -> mock.AsyncMock:
    m = mock.AsyncMock(spec=triggers.periodic_evaluation)
    monkeypatch.setattr("prefect.server.events.triggers.periodic_evaluation", m)
    return m


@pytest.fixture(autouse=True)
def reactive_evaluation(monkeypatch: pytest.MonkeyPatch) -> mock.AsyncMock:
    m = mock.AsyncMock(spec=triggers.reactive_evaluation)
    monkeypatch.setattr("prefect.server.events.triggers.reactive_evaluation", m)
    return m


@pytest.fixture
def open_automations_session(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    mock_session = mock.Mock()

    @asynccontextmanager
    async def automations_session() -> AsyncGenerator[AsyncSession, None]:
        yield mock_session

    monkeypatch.setattr(
        "prefect.server.events.triggers.automations_session", automations_session
    )
    return mock_session


@pytest.fixture
def effective_automations(
    cleared_automations: None,
    frozen_time: DateTime,
):
    triggers.load_automation(
        Automation(
            id=UUID("dddddddd-dddd-dddd-dddd-dddddddddddd"),
            name="example automation 1",
            trigger=EventTrigger(
                expect={"stuff.happened"},
                match={"prefect.resource.id": "foo"},
                posture=Posture.Reactive,
                threshold=0,
                within=timedelta(seconds=10),
            ),
            actions=[actions.DoNothing()],
        )
    )
    triggers.load_automation(
        Automation(
            id=UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"),
            name="example automation 2",
            trigger=EventTrigger(
                expect={"stuff.happened"},
                match={"prefect.resource.id": "bar"},
                posture=Posture.Reactive,
                threshold=0,
                within=timedelta(seconds=10),
            ),
            actions=[actions.DoNothing()],
        )
    )


@pytest.fixture
async def message_handler(
    cleared_buckets: None,
    effective_automations,
) -> AsyncGenerator[MessageHandler, None]:
    async with triggers.consumer(
        periodic_granularity=timedelta(seconds=0.0001),
    ) as handler:
        yield handler


async def test_loading_none_automation_is_a_noop():
    original_triggers_length = len(triggers.triggers)
    original_automations_length = len(triggers.automations_by_id)

    triggers.load_automation(None)

    assert len(triggers.triggers) == original_triggers_length
    assert len(triggers.automations_by_id) == original_automations_length


async def test_skips_empty_messages(
    message_handler: MessageHandler,
    reactive_evaluation: mock.AsyncMock,
):
    await message_handler(
        MemoryMessage(
            data=b"",
            attributes=None,
        )
    )

    reactive_evaluation.assert_not_awaited()


async def test_runs_periodic_tasks(
    reset_events_clock: None,
    message_handler: MessageHandler,
    open_automations_session: mock.Mock,
    periodic_evaluation: mock.AsyncMock,
    frozen_time: DateTime,
):
    # it's called one time up front to catch any buckets that may have expired since
    # we restored them from backup
    periodic_evaluation.assert_awaited_once_with(frozen_time)
    periodic_evaluation.reset_mock()

    # Note that periodic_evaluation should take the current wall-clock time and then it
    # internally adjusts it for the local triggers time offset.  We can set it to
    # anything we want here and it shouldn't affect what's passed into
    # periodic_evaluation from the periodic task
    event = ReceivedEvent(
        occurred=frozen_time - timedelta(seconds=42),
        event="not.important",
        resource={"prefect.resource.id": "not.important"},
        id=uuid4(),
    )
    await triggers.update_events_clock(event)
    assert await triggers.get_events_clock_offset() == -42.0

    await asyncio.sleep(0.01)  # 100x more time than required (see fixture)

    assert periodic_evaluation.await_count >= 1
    periodic_evaluation.assert_awaited_with(frozen_time)


async def test_loads_automations_at_startup(
    effective_automations,
    open_automations_session: mock.Mock,
    load_automations: mock.AsyncMock,
):
    async with triggers.consumer(
        periodic_granularity=timedelta(seconds=0.0001),
    ):
        load_automations.assert_awaited_once_with(open_automations_session)


@pytest.mark.db
async def test_resets_the_events_clock_at_startup_and_shutdown(
    frozen_time: DateTime,
):
    event = ReceivedEvent(
        occurred=frozen_time - timedelta(hours=2),
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )
    await triggers.update_events_clock(event)
    assert await triggers.get_events_clock() is not None

    async with triggers.consumer(
        periodic_granularity=timedelta(seconds=0.0001),
    ):
        assert await triggers.get_events_clock() is None
        assert await triggers.get_known_events_clock_offset(frozen_time) is None

        await triggers.update_events_clock(event)
        assert await triggers.get_known_events_clock_offset(frozen_time) is not None

    assert await triggers.get_events_clock() is None
    assert await triggers.get_known_events_clock_offset(frozen_time) is None

    # A late handler from the stopped consumer cannot make the clock known again.
    await triggers.update_events_clock(event)
    assert await triggers.get_known_events_clock_offset(frozen_time) is None


@pytest.mark.db
async def test_events_clock_stays_unknown_while_the_consumer_is_stopping(
    advance_time: Callable[[timedelta], DateTime],
    periodic_evaluation: mock.AsyncMock,
):
    started = asyncio.Event()
    offsets: list[float | None] = []

    async def in_progress(now: DateTime) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            # Docket can still check the clock while the consumer drains its tasks.
            later = advance_time(triggers.EVENTS_CLOCK_IDLE_THRESHOLD)
            offsets.append(await triggers.get_known_events_clock_offset(later))

    periodic_evaluation.side_effect = in_progress
    async with triggers.consumer(periodic_granularity=timedelta()):
        await started.wait()

    assert offsets == [None]


async def test_events_clock_idle_timer_starts_after_reconciling(
    advance_time: Callable[[timedelta], DateTime],
    monkeypatch: pytest.MonkeyPatch,
):
    reconciled_at: list[DateTime] = []

    async def slow_reconcile(force: bool = False) -> bool:
        reconciled_at.append(advance_time(triggers.EVENTS_CLOCK_IDLE_THRESHOLD * 2))
        return False

    monkeypatch.setattr(triggers, "reconcile_automations", slow_reconcile)

    async with triggers.consumer(periodic_granularity=timedelta(hours=1)):
        assert await triggers.get_known_events_clock_offset(reconciled_at[0]) is None


@pytest.mark.db
async def test_events_clock_stays_unknown_while_the_consumer_is_starting(
    advance_time: Callable[[timedelta], DateTime],
    monkeypatch: pytest.MonkeyPatch,
):
    # Simulate a previous consumer in this process having stopped a while ago
    async with triggers.consumer(periodic_granularity=timedelta(hours=1)):
        pass

    threshold = triggers.EVENTS_CLOCK_IDLE_THRESHOLD
    stopped_for = advance_time(threshold * 2)
    assert await triggers.get_known_events_clock_offset(stopped_for) is None

    reconciled_at: list[DateTime] = []
    offsets_while_reconciling: list[float | None] = []

    async def slow_reconcile(force: bool = False) -> bool:
        reconciled_at.append(advance_time(threshold * 2))
        offsets_while_reconciling.append(
            await triggers.get_known_events_clock_offset(reconciled_at[0])
        )
        return False

    monkeypatch.setattr(triggers, "reconcile_automations", slow_reconcile)

    async with triggers.consumer(periodic_granularity=timedelta(hours=1)):
        assert offsets_while_reconciling == [None]
        ready = reconciled_at[0]
        assert await triggers.get_known_events_clock_offset(ready) is None
        idle = ready + threshold + timedelta(seconds=1)
        assert await triggers.get_known_events_clock_offset(idle) == 0.0


async def test_reconcile_automations_skips_reload_when_snapshot_matches(
    open_automations_session: mock.Mock,
    load_automations: mock.AsyncMock,
    read_automation_state_snapshot: mock.AsyncMock,
):
    snapshot = (now("UTC"), 2)
    triggers.automation_state_snapshot = snapshot
    read_automation_state_snapshot.return_value = snapshot

    changed = await triggers.reconcile_automations()

    assert changed is False
    load_automations.assert_not_awaited()


async def test_reconcile_automations_reloads_when_snapshot_changes(
    open_automations_session: mock.Mock,
    load_automations: mock.AsyncMock,
    read_automation_state_snapshot: mock.AsyncMock,
):
    previous_snapshot = (now("UTC"), 1)
    current_snapshot = (now("UTC") + timedelta(seconds=1), 2)
    triggers.automation_state_snapshot = previous_snapshot
    read_automation_state_snapshot.return_value = current_snapshot

    changed = await triggers.reconcile_automations()

    assert changed is True
    load_automations.assert_awaited_once_with(open_automations_session)
    assert triggers.automation_state_snapshot == current_snapshot


@pytest.fixture
def named_automation() -> Automation:
    return Automation(
        name="Named deployment",
        trigger=EventTrigger(
            expect={"prefect.flow-run.Completed"},
            match_related={"prefect.resource.name": "deployment-0"},
            posture=Posture.Reactive,
            threshold=1,
        ),
        actions=[actions.DoNothing()],
    )


@pytest.fixture
def named_event(frozen_time: DateTime) -> ReceivedEvent:
    return ReceivedEvent(
        occurred=frozen_time,
        event="prefect.flow-run.Completed",
        resource={"prefect.resource.id": "prefect.flow-run.example"},
        related=[
            {
                "prefect.resource.id": "prefect.deployment.example",
                "prefect.resource.role": "deployment",
                "prefect.resource.name": "deployment-0",
            }
        ],
        id=uuid4(),
    )


async def test_automation_update_replaces_name_matches(
    named_automation: Automation,
    named_event: ReceivedEvent,
    open_automations_session: mock.Mock,
    monkeypatch: pytest.MonkeyPatch,
):
    triggers.load_automation(named_automation)
    assert list(triggers.find_interested_triggers(named_event)) == [
        named_automation.trigger
    ]
    updated = Automation.model_validate(
        {
            **named_automation.model_dump(),
            "trigger": {
                **named_automation.trigger.model_dump(),
                "match_related": {"prefect.resource.name": "deployment-1"},
            },
        }
    )
    monkeypatch.setattr(
        triggers, "read_automation", mock.AsyncMock(return_value=updated)
    )

    await triggers.automation_changed(named_automation.id, "automation__updated")

    assert not triggers.find_interested_triggers(named_event)
    updated_event = named_event.model_copy(deep=True)
    updated_event.related[0]["prefect.resource.name"] = "deployment-1"
    assert list(triggers.find_interested_triggers(updated_event)) == [updated.trigger]


@pytest.mark.db
async def test_only_considers_messages_with_attributes(
    effective_automations,
    reactive_evaluation: mock.AsyncMock,
    daddy_long_legs_walked: ReceivedEvent,
):
    async with triggers.consumer() as handler:
        await handler(
            MemoryMessage(
                data=daddy_long_legs_walked.model_dump_json().encode(),
                attributes=None,  # ...but no attributes
            )
        )
        reactive_evaluation.assert_not_awaited()


@pytest.mark.db
async def test_only_considers_messages_that_are_not_log_writes(
    effective_automations,
    reactive_evaluation: mock.AsyncMock,
    daddy_long_legs_walked: ReceivedEvent,
):
    async with triggers.consumer() as handler:
        await handler(
            MemoryMessage(
                data=daddy_long_legs_walked.model_dump_json().encode(),
                attributes={
                    "event": "prefect.log.write",
                },
            )
        )
        reactive_evaluation.assert_not_awaited()


async def test_only_considers_messages_with_event_ids(
    start_of_test: DateTime,
    effective_automations,
    message_handler: MessageHandler,
    reactive_evaluation: mock.AsyncMock,
    daddy_long_legs_walked: ReceivedEvent,
):
    event = ReceivedEvent(
        occurred=start_of_test,
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )

    await message_handler(
        MemoryMessage(
            data=event.model_dump_json().encode(),
            attributes={},
        )
    )

    reactive_evaluation.assert_not_awaited()


async def test_only_considers_messages_with_valid_event_ids(
    start_of_test: DateTime,
    effective_automations,
    message_handler: MessageHandler,
    reactive_evaluation: mock.AsyncMock,
    daddy_long_legs_walked: ReceivedEvent,
):
    event = ReceivedEvent(
        occurred=start_of_test,
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )

    await message_handler(
        MemoryMessage(
            data=event.model_dump_json().encode(),
            attributes={
                "id": "do you even UUID, bro?",
            },
        )
    )

    reactive_evaluation.assert_not_awaited()


async def test_acks_early_arrivals(
    start_of_test: DateTime,
    message_handler: MessageHandler,
    reactive_evaluation: mock.AsyncMock,
):
    event = ReceivedEvent(
        occurred=start_of_test,
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )
    reactive_evaluation.side_effect = triggers.EventArrivedEarly(event)

    # the fact that the message handler does _not_ raise means we will ack this message
    await message_handler(
        MemoryMessage(
            data=event.model_dump_json().encode(),
            attributes={
                "id": str(event.id),
            },
        )
    )

    reactive_evaluation.assert_awaited_once_with(event)


async def test_only_processes_event_once(
    start_of_test: DateTime,
    message_handler: MessageHandler,
    reactive_evaluation: mock.AsyncMock,
):
    event = ReceivedEvent(
        occurred=start_of_test,
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )
    message = MemoryMessage(
        data=event.model_dump_json().encode(),
        attributes={
            "id": str(event.id),
        },
    )

    causal_ordering = get_triggers_causal_ordering()
    reactive_evaluation.side_effect = causal_ordering.record_event_as_seen

    await asyncio.gather(*[message_handler(message) for _ in range(50)])

    reactive_evaluation.assert_awaited_once_with(event)


async def test_periodic_evaluation_continues_event_if_it_raises(
    periodic_evaluation: mock.AsyncMock,
):
    """Regression test for discovery that periodic evaluation would sometimes
    go offline after any brief error"""
    evaluated_twice = asyncio.Event()

    def raise_woops(*args: object, **kwargs: object) -> None:
        if periodic_evaluation.await_count > 1:
            evaluated_twice.set()
        raise ValueError("woops!")

    periodic_evaluation.side_effect = raise_woops
    task = asyncio.create_task(triggers.evaluate_periodically(timedelta(seconds=0.01)))

    # wait for the loop to evaluate again after the first error instead of
    # sleeping for a fixed period, which can elapse before the second
    # evaluation on a loaded machine
    await evaluated_twice.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert periodic_evaluation.await_count > 1


async def test_event_clock_produces_none_when_never_updated(reset_events_clock: None):
    assert await triggers.get_events_clock() is None
    assert await triggers.get_events_clock_offset() == 0.0


async def test_event_clock_produces_accurate_offsets(
    reset_events_clock: None,
    frozen_time: DateTime,
):
    event = ReceivedEvent(
        occurred=frozen_time - timedelta(seconds=42),
        event="not.important",
        resource={"prefect.resource.id": "not.important"},
        id=uuid4(),
    )
    await triggers.update_events_clock(event)
    assert await triggers.get_events_clock_offset() == -42.0


async def test_event_clock_only_moves_forward(
    reset_events_clock: None, start_of_test: DateTime
):
    event = ReceivedEvent(
        occurred=now("UTC"),
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )

    event.occurred = now("UTC") - datetime.timedelta(seconds=100)
    await triggers.update_events_clock(event)
    first_tick = await triggers.get_events_clock()
    assert first_tick == event.occurred.timestamp()

    event.occurred += timedelta(seconds=10)
    await triggers.update_events_clock(event)
    second_tick = await triggers.get_events_clock()
    assert second_tick == event.occurred.timestamp()

    # now try to move backwards and see that the clock doesn't move backward
    event.occurred -= timedelta(seconds=5)
    await triggers.update_events_clock(event)
    third_tick = await triggers.get_events_clock()
    assert third_tick == second_tick


async def test_event_clock_avoids_the_future(
    reset_events_clock: None, start_of_test: DateTime
):
    event = ReceivedEvent(
        occurred=now("UTC"),
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )

    event.occurred = now("UTC") - timedelta(seconds=100)
    await triggers.update_events_clock(event)
    first_tick = await triggers.get_events_clock()
    assert first_tick
    assert first_tick == event.occurred.timestamp()

    # now try a future date and see that the clock stays pinned to the present
    event.occurred = now("UTC") + timedelta(seconds=100)
    await triggers.update_events_clock(event)
    second_tick = await triggers.get_events_clock()
    assert second_tick
    assert first_tick < second_tick <= now("UTC").timestamp()


async def test_offset_is_resilient_to_low_volume(
    reset_events_clock: None, monkeypatch: pytest.MonkeyPatch
):
    base_time = now("UTC")

    mock_now = mock.Mock()
    monkeypatch.setattr("prefect.types._datetime.now", mock_now)

    mock_now.return_value = base_time

    event = ReceivedEvent(
        occurred=base_time - timedelta(seconds=42),
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )
    await triggers.update_events_clock(event)
    assert await triggers.get_events_clock() == event.occurred.timestamp()
    assert await triggers.get_events_clock_offset() == -42.0

    # now advance time a bit without an event, and confirm that the offset is the same

    mock_now.return_value = base_time + timedelta(seconds=10)
    assert await triggers.get_events_clock() == event.occurred.timestamp()
    assert await triggers.get_events_clock_offset() == -42.0


async def test_events_clock_is_unknown_until_an_event_is_handled(
    frozen_time: DateTime,
):
    await triggers.reset_events_clock()
    assert await triggers.get_known_events_clock_offset(frozen_time) is None

    event = ReceivedEvent(
        occurred=frozen_time - timedelta(hours=2),
        event="things.happened",
        resource={"prefect.resource.id": "something"},
        id=uuid4(),
    )
    await triggers.update_events_clock(event)
    assert await triggers.get_known_events_clock_offset(frozen_time) is not None


async def test_events_clock_is_known_after_being_idle(frozen_time: DateTime):
    await triggers.reset_events_clock()

    threshold = triggers.EVENTS_CLOCK_IDLE_THRESHOLD
    assert (
        await triggers.get_known_events_clock_offset(
            frozen_time + threshold - timedelta(seconds=1)
        )
        is None
    )
    assert await triggers.get_known_events_clock_offset(frozen_time + threshold) == 0.0


async def test_events_clock_starts_idling_when_first_checked(
    frozen_time: DateTime,
    monkeypatch: pytest.MonkeyPatch,
):
    # A new process that took a long time to start up hasn't been idle
    monkeypatch.setattr(triggers, "_events_clock", None)
    monkeypatch.setattr(triggers, "_events_clock_updated", None)
    monkeypatch.setattr(triggers, "_events_clock_reset", None)

    threshold = triggers.EVENTS_CLOCK_IDLE_THRESHOLD
    assert await triggers.get_known_events_clock_offset(frozen_time) is None
    assert (
        await triggers.get_known_events_clock_offset(
            frozen_time + threshold - timedelta(seconds=1)
        )
        is None
    )
    assert await triggers.get_known_events_clock_offset(frozen_time + threshold) == 0.0


@pytest.fixture
def proactive_automation() -> Automation:
    automation = Automation(
        name="proactive",
        trigger=EventTrigger(
            expect={"things.happened"},
            posture=Posture.Proactive,
            threshold=1,
            within=timedelta(minutes=10),
        ),
        actions=[actions.DoNothing()],
    )
    triggers.load_automation(automation)
    return automation


@pytest.fixture
def proactive_evaluation(monkeypatch: pytest.MonkeyPatch) -> mock.AsyncMock:
    evaluate = mock.AsyncMock(spec=triggers.proactive_evaluation)
    monkeypatch.setattr(triggers, "proactive_evaluation", evaluate)
    return evaluate


async def test_proactive_triggers_wait_for_the_events_clock(
    advance_time: Callable[[timedelta], DateTime],
    proactive_automation: Automation,
    proactive_evaluation: mock.AsyncMock,
):
    await triggers.reset_events_clock()
    await triggers.evaluate_proactive_triggers()
    proactive_evaluation.assert_not_awaited()

    proactive_evaluation.return_value = advance_time(
        triggers.EVENTS_CLOCK_IDLE_THRESHOLD
    )
    await triggers.evaluate_proactive_triggers()
    proactive_evaluation.assert_awaited_once()


async def test_proactive_triggers_use_the_offset_they_checked(
    frozen_time: DateTime,
    monkeypatch: pytest.MonkeyPatch,
    proactive_automation: Automation,
    proactive_evaluation: mock.AsyncMock,
):
    proactive_evaluation.return_value = frozen_time + timedelta(minutes=10)
    await triggers.update_events_clock(
        ReceivedEvent(
            occurred=frozen_time - timedelta(hours=2),
            event="things.happened",
            resource={"prefect.resource.id": "something"},
            id=uuid4(),
        )
    )

    original_get_offset = triggers.get_known_events_clock_offset

    async def reset_after_checking(now: DateTime) -> float | None:
        offset = await original_get_offset(now)
        # Consumer shutdown can reset the clock right after the check.
        await triggers.reset_events_clock()
        return offset

    monkeypatch.setattr(triggers, "get_known_events_clock_offset", reset_after_checking)
    await triggers.evaluate_proactive_triggers()

    proactive_evaluation.assert_awaited_once_with(
        triggers.triggers[proactive_automation.trigger.id], frozen_time, offset=-7200.0
    )


async def test_reactive_triggers_service_can_stop_while_loading_automations(
    monkeypatch: pytest.MonkeyPatch,
):
    """Regression test for a race where a short-lived server would shut down while
    `ReactiveTriggers` was still loading automations, causing `stop()` to fail with
    "Reactive triggers not started"."""
    reconciling = asyncio.Event()

    async def never_finish_reconciling(force: bool = False) -> None:
        reconciling.set()
        await asyncio.Event().wait()

    listener_cancelled = asyncio.Event()

    async def listen_forever() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            listener_cancelled.set()
            raise

    monkeypatch.setattr(triggers, "reconcile_automations", never_finish_reconciling)
    monkeypatch.setattr(triggers, "listen_for_automation_changes", listen_forever)

    service = ReactiveTriggers()
    start_task = asyncio.create_task(service.start())
    await reconciling.wait()

    await service.stop()
    await start_task

    assert service.consumer_task is None
    assert listener_cancelled.is_set()
