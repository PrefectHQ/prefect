import asyncio
import datetime
from datetime import timedelta
from typing import List
from unittest import mock
from uuid import uuid4

import pytest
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
    SequenceTrigger,
    TriggerState,
)
from prefect.server.events.schemas.events import ReceivedEvent
from prefect.types import DateTime
from prefect.types._datetime import now

pytestmark = pytest.mark.clear_db


@pytest.fixture
def flow_run_events(
    start_of_test: DateTime,
) -> List[ReceivedEvent]:
    # give me a sequence of events along with some superfluous events
    return [
        ReceivedEvent(
            occurred=start_of_test + timedelta(microseconds=1),
            event="prefect.flow-run.Pending",
            resource={
                "flow_run_id": "1234",
                "flow_id": "5678",
                "tenant_id": "1234",
                "prefect.resource.id": "prefect.flow-run.23456",
            },
            related=[
                {
                    "prefect.resource.id": "my-deployment",
                    "prefect.resource.role": "deployment",
                    "prefect.resource.name": "My Sweet Deployment",
                },
            ],
            id=uuid4(),
        ),
        ReceivedEvent(
            occurred=start_of_test + timedelta(microseconds=2),
            event="prefect.flow-run.Running",
            resource={
                "flow_run_id": "1234",
                "flow_id": "5678",
                "tenant_id": "1234",
                "prefect.resource.id": "prefect.flow-run.34567",
            },
            related=[
                {
                    "prefect.resource.id": "my-deployment",
                    "prefect.resource.role": "deployment",
                    "prefect.resource.name": "My Sweet Deployment",
                },
            ],
            id=uuid4(),
        ),
        ReceivedEvent(
            occurred=start_of_test + timedelta(microseconds=3),
            event="prefect.flow-run.Completed",
            resource={
                "flow_run_id": "1234",
                "flow_id": "5678",
                "tenant_id": "1234",
                "prefect.resource.id": "prefect.flow-run.45678",
            },
            related=[
                {
                    "prefect.resource.id": "my-deployment",
                    "prefect.resource.role": "deployment",
                    "prefect.resource.name": "My Sweet Deployment",
                },
            ],
            id=uuid4(),
        ),
        ReceivedEvent(
            occurred=start_of_test + timedelta(microseconds=4),
            event="prefect.flow-run.Failed",
            resource={
                "flow_run_id": "1234",
                "flow_id": "5678",
                "tenant_id": "1234",
                "prefect.resource.id": "prefect.flow-run.56789",
            },
            related=[
                {
                    "prefect.resource.id": "my-deployment",
                    "prefect.resource.role": "deployment",
                    "prefect.resource.name": "My Sweet Deployment",
                },
            ],
            id=uuid4(),
        ),
    ]


@pytest.fixture
def act(monkeypatch: pytest.MonkeyPatch) -> mock.AsyncMock:
    mock_act = mock.AsyncMock()
    monkeypatch.setattr("prefect.server.events.triggers.act", mock_act)
    return mock_act


class TestCompoundTriggerAny:
    @pytest.fixture
    async def compound_automation_any(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires any of the triggers to be met.
        """
        compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="any",
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"prefect.flow-run.Failed"},
                        match={"prefect.resource.id": "prefect.flow-run.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    EventTrigger(
                        expect={"prefect.flow-run.NonExistent"},
                        match={"prefect.resource.id": "prefect.flow-run.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=compound_automation
        )
        compound_automation.created = persisted.created
        compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return compound_automation

    @pytest.fixture
    async def compound_automation_any_nested(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires any of the triggers to be met.
        """
        nested_compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="any",
                within=timedelta(minutes=5),
                triggers=[
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Failed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.NonExistent"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=nested_compound_automation
        )
        nested_compound_automation.created = persisted.created
        nested_compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return nested_compound_automation

    @pytest.fixture
    async def compound_automation_any_double_nested(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires any of the triggers to be met.
        """
        nested_compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="any",  # ideally this would get change to all
                within=timedelta(minutes=5),
                triggers=[
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Failed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.NonExistent"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.NonExistent"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=nested_compound_automation
        )
        nested_compound_automation.created = persisted.created
        nested_compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return nested_compound_automation

    async def test_compound_automation_any_trigger(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_any: Automation,
    ):
        """
        Ensures that when a stream of events is received,
        the compound trigger is called if any expected event is present.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert firing.trigger.id == compound_automation_any.trigger.id

    async def test_compound_automation_any_nested_trigger(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_any_nested: Automation,
    ):
        """
        Ensures that when a stream of events is received,
        the compound trigger is called if any expected event is present.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert firing.trigger.id == compound_automation_any_nested.trigger.id
        assert firing.triggering_event == flow_run_events[-1]

    async def test_compound_automation_any_double_nested_trigger(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_any_double_nested: Automation,
    ):
        """ """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        assert act.call_count == 2

        firing: Firing = act.call_args.args[0]

        assert firing.trigger.id == compound_automation_any_double_nested.trigger.id
        assert firing.triggering_event == flow_run_events[-1]


class TestCompoundTriggerAll:
    @pytest.fixture
    async def compound_automation_all_no_match(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires all of the triggers to be met.
        """
        compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"prefect.flow-run.Failed"},
                        match={"prefect.resource.id": "prefect.flow-run.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    EventTrigger(
                        expect={"prefect.flow-run.NotExistent"},
                        match={"prefect.resource.id": "prefect.flow-run.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=compound_automation
        )
        compound_automation.created = persisted.created
        compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return compound_automation

    async def test_compound_automation_all_no_match_trigger_does_not_act(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_all_no_match: Automation,
    ):
        """
        Ensures that when a stream of events is received,
        the compound trigger is not called if the expected event is not present.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_not_called()

    @pytest.fixture
    async def compound_automation_all_with_match(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires all of the triggers to be met.
        """
        compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"prefect.flow-run.Failed"},
                        match={"prefect.resource.id": "prefect.flow-run.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    EventTrigger(
                        expect={"prefect.flow-run.Completed"},
                        match={"prefect.resource.id": "prefect.flow-run.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=compound_automation
        )
        compound_automation.created = persisted.created
        compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return compound_automation

    async def test_compound_automation_all_match_trigger_acts(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_all_with_match: Automation,
    ):
        """
        Ensures that when a stream of events is received,
        the compound trigger is called if all expected events are present.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert firing.trigger.id == compound_automation_all_with_match.trigger.id

    async def test_compound_automation_all_will_not_double_fire(
        self,
        db: PrefectDBInterface,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_all_with_match: Automation,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """
        Special case test for the race condition where two identical firings land at the
        same time.  This can't be reproduced reliably during tests, so it is mocked.
        """

        # Replace the get_child_firings function with one that returns firings that
        # are _not_ the one that should have just happened
        async def get_child_firings(
            session: AsyncSession,
            firing: Firing,
            bucketing_key: object = None,
        ) -> List[db.CompositeTriggerChildFiring]:
            assert isinstance(
                compound_automation_all_with_match.trigger, CompoundTrigger
            )
            return [
                db.CompositeTriggerChildFiring(
                    child_firing=Firing(
                        id=uuid4(),
                        trigger=compound_automation_all_with_match.trigger.triggers[0],
                        trigger_states={TriggerState.Triggered},
                        triggered=now("UTC"),
                    )
                ),
                db.CompositeTriggerChildFiring(
                    child_firing=Firing(
                        id=uuid4(),
                        trigger=compound_automation_all_with_match.trigger.triggers[1],
                        trigger_states={TriggerState.Triggered},
                        triggered=now("UTC"),
                    )
                ),
            ]

        monkeypatch.setattr(
            "prefect.server.events.triggers.get_child_firings", get_child_firings
        )

        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_not_called()

    @pytest.fixture
    async def compound_automation_all_double_nested_anys(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires any of the triggers to be met in both compound triggers.
        """
        nested_compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Failed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.NonExistent"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=nested_compound_automation
        )
        nested_compound_automation.created = persisted.created
        nested_compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return nested_compound_automation

    async def test_compound_automation_all_double_nested_trigger_anys_acts(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_all_double_nested_anys: Automation,
    ):
        """
        Ensures that when a stream of events is received,
        the compound trigger is called if any expected events are present in both compound triggers.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert (
            firing.trigger.id == compound_automation_all_double_nested_anys.trigger.id
        )

    @pytest.fixture
    async def compound_automation_all_double_nested_all_and_any(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires any of the triggers to be met.
        """
        nested_compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    CompoundTrigger(
                        require="all",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Failed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                    CompoundTrigger(
                        require="any",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.NonExistent"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=nested_compound_automation
        )
        nested_compound_automation.created = persisted.created
        nested_compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return nested_compound_automation

    async def test_compound_automation_all_double_nested_trigger_all_and_any_acts(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_all_double_nested_all_and_any: Automation,
    ):
        """
        Ensures that when a stream of events is received, the compound trigger is
        called once when the nested `all` trigger sees all of its expected events and
        the nested `any` trigger sees at least one of its expected events.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert (
            firing.trigger.id
            == compound_automation_all_double_nested_all_and_any.trigger.id
        )

    @pytest.fixture
    async def compound_automation_all_double_nested_all_and_all_no_match(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires all of the triggers to be met.
        """
        nested_compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    CompoundTrigger(
                        require="all",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Failed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                    CompoundTrigger(
                        require="all",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.NonExistent"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=nested_compound_automation
        )
        nested_compound_automation.created = persisted.created
        nested_compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return nested_compound_automation

    async def test_compound_automation_all_double_nested_trigger_all_all_does_not_act(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_all_double_nested_all_and_all_no_match: Automation,
    ):
        """
        Ensures that when a stream of events is received,
        the compound trigger is not called if the expected event is not present.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_not_called()

    @pytest.fixture
    async def compound_automation_all_double_nested_events_all_and_all_with_match(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ):
        """
        This automation has a compound trigger that requires all of the triggers to be met.
        """
        nested_compound_automation = Automation(
            name="Compound Automation",
            description="",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    CompoundTrigger(
                        require="all",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Failed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                    CompoundTrigger(
                        require="all",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"prefect.flow-run.Completed"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"prefect.flow-run.Pending"},
                                match={"prefect.resource.id": "prefect.flow-run.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=nested_compound_automation
        )
        nested_compound_automation.created = persisted.created
        nested_compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return nested_compound_automation

    async def test_compound_automation_all_double_nested_trigger_acts(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_all_double_nested_events_all_and_all_with_match: Automation,
    ):
        """
        Ensure that the compound trigger is fired when all triggers are met.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        assert act.call_count == 1

        firing: Firing = act.call_args.args[0]

        assert (
            firing.trigger.id
            == compound_automation_all_double_nested_events_all_and_all_with_match.trigger.id
        )

    async def test_compound_automation_all_double_nested_trigger_acts_and_queues_action(
        self,
        act: mock.AsyncMock,
        flow_run_events: List[ReceivedEvent],
        compound_automation_all_double_nested_events_all_and_all_with_match: Automation,
        publish: mock.AsyncMock,
        create_publisher: mock.MagicMock,
    ):
        """
        Ensure one action is queued after the compound trigger is fired.
        """
        for received_event in flow_run_events:
            await triggers.reactive_evaluation(received_event)

        act.assert_awaited_once()


@pytest.fixture
async def chonk_baker(
    automations_session: AsyncSession,
    cleared_buckets: None,
    cleared_automations: None,
) -> Automation:
    """
    Create a sequence automation that triggers on the following events:
    - ingredients.buy
    - ingredients.mix
    - cake.bake
    """
    sequence_automation = Automation(
        name="Sequence Automation",
        trigger=SequenceTrigger(
            triggers=[
                EventTrigger(
                    expect={"ingredients.buy"},
                    match={"prefect.resource.id": "prefect.ingredients.*"},
                    posture=Posture.Reactive,
                    threshold=1,
                ),
                EventTrigger(
                    expect={"ingredients.mix"},
                    match={"prefect.resource.id": "prefect.ingredients.*"},
                    posture=Posture.Reactive,
                    threshold=1,
                ),
                EventTrigger(
                    expect={"cake.bake"},
                    match={"prefect.resource.id": "prefect.cake.*"},
                    posture=Posture.Reactive,
                    threshold=1,
                ),
            ],
            within=5,
        ),
        actions=[actions.DoNothing()],
    )
    persisted = await automations.create_automation(
        automations_session, sequence_automation
    )
    sequence_automation.created = persisted.created
    sequence_automation.updated = persisted.updated
    triggers.load_automation(sequence_automation)
    await automations_session.commit()

    return sequence_automation


@pytest.fixture
async def chonk_buyer(
    automations_session: AsyncSession,
    cleared_buckets: None,
    cleared_automations: None,
) -> Automation:
    sequence_automation = Automation(
        name="Sequence Automation",
        trigger=SequenceTrigger(
            triggers=[
                EventTrigger(
                    expect={"cake.buy"},
                    match={"prefect.resource.id": "prefect.cake.*"},
                    posture=Posture.Reactive,
                    threshold=1,
                ),
            ],
            within=5,
        ),
        actions=[actions.DoNothing()],
    )

    persisted = await automations.create_automation(
        automations_session, sequence_automation
    )
    sequence_automation.created = persisted.created
    sequence_automation.updated = persisted.updated
    triggers.load_automation(sequence_automation)
    await automations_session.commit()

    return sequence_automation


class TestSequenceTriggers:
    @pytest.fixture
    def cake_buy(
        self,
        start_of_test: DateTime,
    ) -> ReceivedEvent:
        return ReceivedEvent(
            occurred=start_of_test + timedelta(seconds=4),
            resource={
                "prefect.resource.id": "prefect.cake.12345",
            },
            event="cake.buy",
            id=uuid4(),
        )

    async def test_sequence_trigger_single_trigger_fired_acts(
        self,
        chonk_buyer: Automation,
        cake_buy: ReceivedEvent,
        act: mock.AsyncMock,
    ):
        await triggers.reactive_evaluation(cake_buy)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert firing.trigger.id == chonk_buyer.trigger.id

        act.reset_mock()

    @pytest.fixture
    def ingredients_buy(
        self,
        start_of_test: DateTime,
    ) -> ReceivedEvent:
        return ReceivedEvent(
            occurred=start_of_test + timedelta(seconds=1),
            resource={
                "prefect.resource.id": "prefect.ingredients.12345",
            },
            event="ingredients.buy",
            id=uuid4(),
        )

    async def test_sequence_trigger_single_trigger_not_fired_does_not_act(
        self,
        chonk_buyer: Automation,
        ingredients_buy: ReceivedEvent,
        act: mock.AsyncMock,
    ):
        await triggers.reactive_evaluation(ingredients_buy)

        act.assert_not_called()

    @pytest.fixture
    def baking_wrong(
        self,
        start_of_test: DateTime,
    ) -> List[ReceivedEvent]:
        return [
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=1),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.buy",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=2),
                resource={
                    "prefect.resource.id": "prefect.cake.23456",
                },
                event="cake.bake",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=3),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.mix",
                id=uuid4(),
            ),
        ]

    async def test_sequence_trigger_multiple_triggers_fired_out_of_order_does_not_act(
        self,
        chonk_baker: Automation,
        baking_wrong: List[ReceivedEvent],
        act: mock.AsyncMock,
    ):
        for event in baking_wrong:
            await triggers.reactive_evaluation(event)

        act.assert_not_called()

    @pytest.fixture
    def baking_right(
        self,
        start_of_test: DateTime,
    ) -> List[ReceivedEvent]:
        return [
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=1),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.buy",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=2),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.mix",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=3),
                resource={
                    "prefect.resource.id": "prefect.cake.23456",
                },
                event="cake.bake",
                id=uuid4(),
            ),
        ]

    async def test_sequence_trigger_multiple_triggers_fired_in_order_acts(
        self,
        chonk_baker: Automation,
        baking_right: List[ReceivedEvent],
        act: mock.AsyncMock,
    ):
        for event in baking_right:
            await triggers.reactive_evaluation(event)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert firing.trigger.id == chonk_baker.trigger.id

        act.reset_mock()

    @pytest.fixture
    def baking_right_but_expired(
        self,
        start_of_test: DateTime,
    ) -> List[ReceivedEvent]:
        baseline: DateTime = start_of_test
        return [
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=1),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.buy",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=2),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.mix",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(minutes=14),
                resource={
                    "prefect.resource.id": "prefect.cake.23456",
                },
                event="cake.bake",
                id=uuid4(),
            ),
        ]

    async def test_sequence_trigger_no_within_and_expired_triggers(
        self,
        chonk_baker: Automation,
        baking_right_but_expired: List[ReceivedEvent],
        act: mock.AsyncMock,
    ):
        """
        SequenceTrigger(triggers=[event1, event2, event3])

        1. event1 (the ingredients have all expired, but we don't care)
        2. event2
        3. event3
        """
        assert isinstance(chonk_baker.trigger, SequenceTrigger)
        chonk_baker.trigger.within = None

        for event in baking_right_but_expired:
            await triggers.reactive_evaluation(event)

        act.assert_called_once()

    @pytest.fixture
    def baking_right_with_dupes(
        self,
        start_of_test: DateTime,
    ) -> List[ReceivedEvent]:
        return [
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=1),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.buy",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=2),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.mix",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=3),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.mix",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=4),
                resource={
                    "prefect.resource.id": "prefect.cake.23456",
                },
                event="cake.bake",
                id=uuid4(),
            ),
        ]

    async def test_sequence_trigger_multiple_triggers_fired_in_order_duplicate_events_acts(
        self,
        chonk_baker: Automation,
        baking_right_with_dupes: List[ReceivedEvent],
        act: mock.AsyncMock,
    ):
        """
        SequenceTrigger(triggers=[event1, event2, event3])

        1. event1
        2. event2
        3. event2
        4. event3
        """
        for event in baking_right_with_dupes:
            await triggers.reactive_evaluation(event)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert firing.trigger.id == chonk_baker.trigger.id

        act.reset_mock()

    @pytest.fixture
    def baking_wrong_with_dupes(
        self,
        start_of_test: DateTime,
    ) -> List[ReceivedEvent]:
        baseline: DateTime = start_of_test
        return [
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=1),
                resource={
                    "prefect.resource.id": "prefect.ingredients.23456",
                },
                event="ingredients.buy",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=2),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.mix",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=3),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.buy",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=4),
                resource={
                    "prefect.resource.id": "prefect.cake.23456",
                },
                event="cake.bake",
                id=uuid4(),
            ),
        ]

    async def test_sequence_trigger_multiple_triggers_fired_somewhat_out_of_order_duplicate_events_does_not_act(
        self,
        chonk_baker: Automation,
        baking_wrong_with_dupes: List[ReceivedEvent],
        act: mock.AsyncMock,
    ):
        """
        SequenceTrigger(triggers=[event1, event2, event3])

        1. event1
        2. event2
        3. event1
        4. event3
        """

        for event in baking_wrong_with_dupes:
            await triggers.reactive_evaluation(event)

        act.assert_not_called()

    @pytest.fixture
    async def chonk_host(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ) -> Automation:
        sequence_automation = Automation(
            name="Sequence Automation",
            trigger=SequenceTrigger(
                triggers=[
                    EventTrigger(
                        expect={"ingredients.buy"},
                        match={"prefect.resource.id": "prefect.ingredients.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    EventTrigger(
                        expect={"ingredients.mix"},
                        match={"prefect.resource.id": "prefect.ingredients.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    EventTrigger(
                        expect={"cake.bake"},
                        match={"prefect.resource.id": "prefect.cake.*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    CompoundTrigger(
                        require="all",
                        within=timedelta(minutes=5),
                        triggers=[
                            EventTrigger(
                                expect={"guests.greet"},
                                match={"prefect.resource.id": "prefect.guests.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                            EventTrigger(
                                expect={"cake.serve"},
                                match={"prefect.resource.id": "prefect.cake.*"},
                                posture=Posture.Reactive,
                                threshold=1,
                            ),
                        ],
                    ),
                ],
                within=5,
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            automations_session, sequence_automation
        )
        sequence_automation.created = persisted.created
        sequence_automation.updated = persisted.updated
        triggers.load_automation(sequence_automation)
        await automations_session.commit()

        return sequence_automation

    @pytest.fixture
    def host_duties(
        self,
        start_of_test: DateTime,
    ) -> List[ReceivedEvent]:
        baseline: DateTime = start_of_test
        return [
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=4),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.buy",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=5),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.mix",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=6),
                resource={
                    "prefect.resource.id": "prefect.cake.23456",
                },
                event="cake.bake",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=7),
                resource={
                    "prefect.resource.id": "prefect.guests.12345",
                },
                event="guests.greet",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=8),
                resource={
                    "prefect.resource.id": "prefect.cake.23456",
                },
                event="cake.serve",
                id=uuid4(),
            ),
        ]

    async def test_sequence_and_compound_trigger_multiple_triggers_fired_in_order_acts(
        self,
        chonk_host: Automation,
        baking_right: List[ReceivedEvent],
        host_duties: List[ReceivedEvent],
        act: mock.AsyncMock,
    ):
        for event in baking_right:
            await triggers.reactive_evaluation(event)

        for event in host_duties:
            await triggers.reactive_evaluation(event)

        act.assert_called_once()

        firing: Firing = act.call_args.args[0]

        assert firing.trigger.id == chonk_host.trigger.id

        act.reset_mock()

    async def test_sequence_and_compound_trigger_multiple_triggers_fired_in_order_acts_and_queues_action(
        self,
        act: mock.AsyncMock,
        chonk_host: Automation,
        baking_right: List[ReceivedEvent],
        host_duties: List[ReceivedEvent],
        publish: mock.AsyncMock,
        create_publisher: mock.MagicMock,
    ):
        for event in baking_right:
            await triggers.reactive_evaluation(event)

        for event in host_duties:
            await triggers.reactive_evaluation(event)

        act.assert_awaited_once()

    @pytest.fixture
    def host_duties_out_of_order(
        self,
        start_of_test: DateTime,
    ) -> List[ReceivedEvent]:
        baseline: DateTime = start_of_test
        return [
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=4),
                resource={
                    "prefect.resource.id": "prefect.ingredients.12345",
                },
                event="ingredients.buy",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=5),
                resource={
                    "prefect.resource.id": "prefect.cake.12345",
                },
                event="cake.bake",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=6),
                resource={
                    "prefect.resource.id": "prefect.ingredients.23456",
                },
                event="ingredients.mix",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=7),
                resource={
                    "prefect.resource.id": "prefect.cake.23456",
                },
                event="cake.serve",
                id=uuid4(),
            ),
            ReceivedEvent(
                occurred=baseline + datetime.timedelta(seconds=8),
                resource={
                    "prefect.resource.id": "prefect.guests.12345",
                },
                event="guests.greet",
                id=uuid4(),
            ),
        ]

    async def test_sequence_and_compound_trigger_multiple_triggers_fired_out_of_order_does_not_act(
        self,
        chonk_host: Automation,
        host_duties_out_of_order: List[ReceivedEvent],
        act: mock.AsyncMock,
    ):
        for event in host_duties_out_of_order:
            await triggers.reactive_evaluation(event)

        act.assert_not_called()


class TestCompoundTriggerConcurrency:
    """Tests for concurrent child trigger evaluation race condition fix."""

    @pytest.fixture
    async def compound_automation_concurrent(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
    ) -> Automation:
        """Compound trigger requiring all child triggers to fire."""
        compound_automation = Automation(
            name="Compound Automation Concurrency Test",
            trigger=CompoundTrigger(
                require="all",
                within=timedelta(minutes=5),
                triggers=[
                    EventTrigger(
                        expect={"event.A"},
                        match={"prefect.resource.id": "*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                    EventTrigger(
                        expect={"event.B"},
                        match={"prefect.resource.id": "*"},
                        posture=Posture.Reactive,
                        threshold=1,
                    ),
                ],
            ),
            actions=[actions.DoNothing()],
        )

        persisted = await automations.create_automation(
            session=automations_session, automation=compound_automation
        )
        compound_automation.created = persisted.created
        compound_automation.updated = persisted.updated
        triggers.load_automation(persisted)
        await automations_session.commit()

        return compound_automation

    async def test_compound_trigger_does_not_double_fire_when_children_race(
        self,
        act: mock.AsyncMock,
        compound_automation_concurrent: Automation,
        start_of_test: DateTime,
    ):
        """
        Regression test for compound trigger double-firing when child firings race.

        Verifies that when two child trigger events are processed concurrently,
        the compound trigger fires exactly once. The DELETE ... RETURNING fix
        ensures only one worker proceeds to fire the parent trigger.
        """
        event_a = ReceivedEvent(
            occurred=start_of_test + timedelta(microseconds=1),
            event="event.A",
            resource={"prefect.resource.id": "test.resource"},
            id=uuid4(),
        )
        event_b = ReceivedEvent(
            occurred=start_of_test + timedelta(microseconds=2),
            event="event.B",
            resource={"prefect.resource.id": "test.resource"},
            id=uuid4(),
        )

        # Process both events concurrently
        await asyncio.gather(
            triggers.reactive_evaluation(event_a),
            triggers.reactive_evaluation(event_b),
        )

        # The compound trigger should fire exactly once
        act.assert_called_once()

        firing: Firing = act.call_args.args[0]
        assert isinstance(firing.trigger, CompoundTrigger)
        assert firing.trigger.id == compound_automation_concurrent.trigger.id

    async def test_concurrent_child_firings_still_triggers_parent(
        self,
        act: mock.AsyncMock,
        compound_automation_concurrent: Automation,
        start_of_test: DateTime,
    ):
        """
        Verify that when two child trigger events arrive nearly simultaneously,
        the compound trigger still fires. This tests that the race condition fix
        doesn't prevent legitimate firings.
        """
        event_a = ReceivedEvent(
            occurred=start_of_test + timedelta(microseconds=1),
            event="event.A",
            resource={"prefect.resource.id": "test.resource"},
            id=uuid4(),
        )
        event_b = ReceivedEvent(
            occurred=start_of_test + timedelta(microseconds=2),
            event="event.B",
            resource={"prefect.resource.id": "test.resource"},
            id=uuid4(),
        )

        # Process both events concurrently to simulate the race condition
        await asyncio.gather(
            triggers.reactive_evaluation(event_a),
            triggers.reactive_evaluation(event_b),
        )

        # The compound trigger should fire exactly once
        act.assert_called_once()

        firing: Firing = act.call_args.args[0]
        assert firing.trigger.id == compound_automation_concurrent.trigger.id


class TestCompositeTriggerForEach:
    async def test_compound_trigger_for_each_groups_by_resource_label(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
        act: mock.AsyncMock,
        start_of_test: DateTime,
    ):
        automation = await automations.create_automation(
            session=automations_session,
            automation=Automation(
                name="Per-slot compound automation",
                trigger=CompoundTrigger(
                    require="all",
                    within=timedelta(minutes=5),
                    for_each={"task.slot"},
                    triggers=[
                        EventTrigger(
                            expect={"task.worker_a.complete"},
                            match={"prefect.resource.id": "task.complete.*.worker-a"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                        EventTrigger(
                            expect={"task.worker_b.complete"},
                            match={"prefect.resource.id": "task.complete.*.worker-b"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                    ],
                ),
                actions=[actions.DoNothing()],
            ),
        )
        triggers.load_automation(automation)
        await automations_session.commit()

        def slot_event(worker: str, slot: str, offset_ms: int) -> ReceivedEvent:
            return ReceivedEvent(
                occurred=start_of_test + timedelta(milliseconds=offset_ms),
                event=f"task.worker_{worker}.complete",
                resource={
                    "prefect.resource.id": f"task.complete.{slot}.worker-{worker}",
                    "task.slot": slot,
                },
                id=uuid4(),
            )

        # Worker A completes slot-1 and Worker B completes slot-2: different slots must not pair
        await triggers.reactive_evaluation(slot_event("a", "slot-1", 1))
        await triggers.reactive_evaluation(slot_event("b", "slot-2", 2))
        act.assert_not_called()

        # Worker B completes slot-1: fires once for slot-1 with slot-1's triggering labels
        await triggers.reactive_evaluation(slot_event("b", "slot-1", 3))
        act.assert_called_once()
        first_firing: Firing = act.call_args.args[0]
        assert first_firing.trigger.id == automation.trigger.id
        assert first_firing.triggering_labels == {"task.slot": "slot-1"}
        assert {
            f.triggering_event.resource["task.slot"]
            for f in first_firing.triggering_firings
            if f.triggering_event
        } == {"slot-1"}

        # Worker A completes slot-2: slot-2's pending Worker B firing was preserved, so it fires now
        await triggers.reactive_evaluation(slot_event("a", "slot-2", 4))
        assert act.call_count == 2
        second_firing: Firing = act.call_args.args[0]
        assert second_firing.triggering_labels == {"task.slot": "slot-2"}
        assert {
            f.triggering_event.resource["task.slot"]
            for f in second_firing.triggering_firings
            if f.triggering_event
        } == {"slot-2"}

    async def test_compound_trigger_for_each_related_resource_and_multiple_labels(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
        act: mock.AsyncMock,
        start_of_test: DateTime,
    ):
        automation = await automations.create_automation(
            session=automations_session,
            automation=Automation(
                name="Per-deployment and region compound automation",
                trigger=CompoundTrigger(
                    require="all",
                    within=timedelta(minutes=5),
                    for_each={
                        "region",
                        "related:deployment:prefect.resource.id",
                    },
                    triggers=[
                        EventTrigger(
                            expect={"step.a"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                        EventTrigger(
                            expect={"step.b"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                    ],
                ),
                actions=[actions.DoNothing()],
            ),
        )
        triggers.load_automation(automation)
        await automations_session.commit()

        def make_event(
            step: str, deployment_id: str, region: str, offset_ms: int
        ) -> ReceivedEvent:
            return ReceivedEvent(
                occurred=start_of_test + timedelta(milliseconds=offset_ms),
                event=f"step.{step}",
                resource={"prefect.resource.id": f"res.{step}", "region": region},
                related=[
                    {
                        "prefect.resource.id": deployment_id,
                        "prefect.resource.role": "deployment",
                    }
                ],
                id=uuid4(),
            )

        # Same deployment, different region -> must not pair
        await triggers.reactive_evaluation(make_event("a", "dep-1", "us-east", 1))
        await triggers.reactive_evaluation(make_event("b", "dep-1", "eu-west", 2))
        # Different deployment, same region -> must not pair
        await triggers.reactive_evaluation(make_event("b", "dep-2", "us-east", 3))
        act.assert_not_called()

        # Matching deployment AND region -> fires
        await triggers.reactive_evaluation(make_event("b", "dep-1", "us-east", 4))
        act.assert_called_once()
        firing: Firing = act.call_args.args[0]
        assert firing.triggering_labels == {
            "region": "us-east",
            "related:deployment:prefect.resource.id": "dep-1",
        }

    async def test_sequence_trigger_for_each_orders_independently_per_group(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
        act: mock.AsyncMock,
        start_of_test: DateTime,
    ):
        automation = await automations.create_automation(
            session=automations_session,
            automation=Automation(
                name="Per-slot sequence automation",
                trigger=SequenceTrigger(
                    within=timedelta(minutes=5),
                    for_each={"task.slot"},
                    triggers=[
                        EventTrigger(
                            expect={"phase.extract"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                        EventTrigger(
                            expect={"phase.load"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                    ],
                ),
                actions=[actions.DoNothing()],
            ),
        )
        triggers.load_automation(automation)
        await automations_session.commit()

        def phase_event(phase: str, slot: str, offset_ms: int) -> ReceivedEvent:
            return ReceivedEvent(
                occurred=start_of_test + timedelta(milliseconds=offset_ms),
                event=f"phase.{phase}",
                resource={
                    "prefect.resource.id": f"job.{slot}.{phase}",
                    "task.slot": slot,
                },
                id=uuid4(),
            )

        # slot-1 extracts; slot-2 loads before extracting -> neither should fire
        await triggers.reactive_evaluation(phase_event("extract", "slot-1", 1))
        await triggers.reactive_evaluation(phase_event("load", "slot-2", 2))
        act.assert_not_called()

        # slot-2 extracts AFTER its earlier load -> still out of order for slot-2
        await triggers.reactive_evaluation(phase_event("extract", "slot-2", 3))
        act.assert_not_called()

        # slot-1 loads -> fires for slot-1
        await triggers.reactive_evaluation(phase_event("load", "slot-1", 4))
        act.assert_called_once()
        assert act.call_args.args[0].triggering_labels == {"task.slot": "slot-1"}

        # slot-2 loads again after its extract -> now fires for slot-2
        await triggers.reactive_evaluation(phase_event("load", "slot-2", 5))
        assert act.call_count == 2
        assert act.call_args.args[0].triggering_labels == {"task.slot": "slot-2"}

    async def test_compound_trigger_for_each_pairs_proactive_and_reactive_children(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
        act: mock.AsyncMock,
        start_of_test: DateTime,
    ):
        """A proactive child firing may have `triggering_event=None` while carrying
        `triggering_labels` from its own `for_each`.  The parent must still resolve
        its grouping key from `triggering_labels` rather than collapsing to `[]`."""
        automation = await automations.create_automation(
            session=automations_session,
            automation=Automation(
                name="Mixed proactive + reactive compound",
                trigger=CompoundTrigger(
                    require="all",
                    within=timedelta(minutes=5),
                    for_each={"task.slot"},
                    triggers=[
                        EventTrigger(
                            expect={"task.worker_a.complete"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                        EventTrigger(
                            after={"task.worker_b.started"},
                            expect={"task.worker_b.complete"},
                            for_each={"task.slot"},
                            posture=Posture.Proactive,
                            threshold=1,
                            within=timedelta(seconds=30),
                        ),
                    ],
                ),
                actions=[actions.DoNothing()],
            ),
        )
        triggers.load_automation(automation)
        await automations_session.commit()

        assert isinstance(automation.trigger, CompoundTrigger)
        proactive_child = automation.trigger.triggers[1]

        # Simulate a proactive child firing with `triggering_event=None` for slot-1
        await triggers.evaluate_composite_trigger(
            automations_session,
            Firing(
                trigger=proactive_child,
                trigger_states={TriggerState.Triggered},
                triggered=start_of_test + timedelta(seconds=31),
                triggering_labels={"task.slot": "slot-1"},
                triggering_event=None,
            ),
        )
        await automations_session.commit()
        act.assert_not_called()

        # Reactive child for slot-2 must NOT pair with slot-1's proactive firing
        await triggers.reactive_evaluation(
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=32),
                event="task.worker_a.complete",
                resource={
                    "prefect.resource.id": "task.complete.slot-2.worker-a",
                    "task.slot": "slot-2",
                },
                id=uuid4(),
            )
        )
        act.assert_not_called()

        # Reactive child for slot-1 DOES pair with slot-1's proactive firing
        await triggers.reactive_evaluation(
            ReceivedEvent(
                occurred=start_of_test + timedelta(seconds=33),
                event="task.worker_a.complete",
                resource={
                    "prefect.resource.id": "task.complete.slot-1.worker-a",
                    "task.slot": "slot-1",
                },
                id=uuid4(),
            )
        )
        act.assert_called_once()
        firing: Firing = act.call_args.args[0]
        assert firing.triggering_labels == {"task.slot": "slot-1"}

    async def test_compound_trigger_require_any_populates_triggering_labels(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
        act: mock.AsyncMock,
        start_of_test: DateTime,
    ):
        automation = await automations.create_automation(
            session=automations_session,
            automation=Automation(
                name="Require-any with for_each",
                trigger=CompoundTrigger(
                    require="any",
                    within=timedelta(minutes=5),
                    for_each={"task.slot"},
                    triggers=[
                        EventTrigger(
                            expect={"task.done"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                        EventTrigger(
                            expect={"task.other"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                    ],
                ),
                actions=[actions.DoNothing()],
            ),
        )
        triggers.load_automation(automation)
        await automations_session.commit()

        await triggers.reactive_evaluation(
            ReceivedEvent(
                occurred=start_of_test + timedelta(milliseconds=1),
                event="task.done",
                resource={
                    "prefect.resource.id": "task.slot-9",
                    "task.slot": "slot-9",
                },
                id=uuid4(),
            )
        )
        act.assert_called_once()
        assert act.call_args.args[0].triggering_labels == {"task.slot": "slot-9"}

    async def test_nested_compound_triggers_propagate_for_each_labels(
        self,
        automations_session: AsyncSession,
        cleared_buckets: None,
        cleared_automations: None,
        act: mock.AsyncMock,
        start_of_test: DateTime,
    ):
        automation = await automations.create_automation(
            session=automations_session,
            automation=Automation(
                name="Nested compound for_each",
                trigger=CompoundTrigger(
                    require="all",
                    within=timedelta(minutes=5),
                    for_each={"task.slot"},
                    triggers=[
                        CompoundTrigger(
                            require="all",
                            within=timedelta(minutes=5),
                            for_each={"task.slot"},
                            triggers=[
                                EventTrigger(
                                    expect={"step.1"},
                                    posture=Posture.Reactive,
                                    threshold=1,
                                ),
                                EventTrigger(
                                    expect={"step.2"},
                                    posture=Posture.Reactive,
                                    threshold=1,
                                ),
                            ],
                        ),
                        EventTrigger(
                            expect={"step.3"},
                            posture=Posture.Reactive,
                            threshold=1,
                        ),
                    ],
                ),
                actions=[actions.DoNothing()],
            ),
        )
        triggers.load_automation(automation)
        await automations_session.commit()

        def ev(name: str, slot: str, ms: int) -> ReceivedEvent:
            return ReceivedEvent(
                occurred=start_of_test + timedelta(milliseconds=ms),
                event=name,
                resource={"prefect.resource.id": f"{name}.{slot}", "task.slot": slot},
                id=uuid4(),
            )

        # Complete inner compound for slot-1, and step.3 for slot-2 -> must not pair
        await triggers.reactive_evaluation(ev("step.1", "slot-1", 1))
        await triggers.reactive_evaluation(ev("step.2", "slot-1", 2))
        await triggers.reactive_evaluation(ev("step.3", "slot-2", 3))
        act.assert_not_called()

        # step.3 for slot-1 completes outer compound for slot-1
        await triggers.reactive_evaluation(ev("step.3", "slot-1", 4))
        act.assert_called_once()
        assert act.call_args.args[0].triggering_labels == {"task.slot": "slot-1"}
