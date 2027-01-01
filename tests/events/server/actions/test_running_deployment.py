from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import anyio
import httpx
import jsonschema
import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from prefect.server.api.clients import OrchestrationClient
from prefect.server.database import PrefectDBInterface
from prefect.server.database.orm_models import FlowRun as ORMFlowRun
from prefect.server.events import actions
from prefect.server.events.clients import AssertingEventsClient
from prefect.server.events.schemas.automations import (
    Automation,
    EventTrigger,
    Firing,
    Posture,
    TriggeredAction,
    TriggerState,
)
from prefect.server.events.schemas.events import ReceivedEvent, RelatedResource
from prefect.server.models import deployments, flow_runs, flows, variables, workers
from prefect.server.orchestration.instrumentation_policies import (
    drain_pending_flow_run_state_events,
)
from prefect.server.schemas.actions import VariableCreate, WorkPoolCreate
from prefect.server.schemas.core import CreatedBy, Deployment, Flow
from prefect.server.utilities.messaging.memory import MemoryMessage
from prefect.settings import (
    PREFECT_SERVER_API_CSRF_PROTECTION_ENABLED,
    temporary_settings,
)
from prefect.types._datetime import now

pytestmark = pytest.mark.clear_db


async def test_action_can_omit_parameters():
    """Regression test for https://github.com/PrefectHQ/nebula/issues/2857, where
    `parameters` are omitted by the UI"""

    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
        }
    )
    assert action.parameters is None

    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
            "parameters": None,
        }
    )
    assert action.parameters is None

    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
            "parameters": {},
        }
    )
    assert action.parameters == {}


@pytest.fixture
async def take_a_picture(session: AsyncSession) -> Deployment:
    work_pool = await workers.create_work_pool(
        session=session,
        work_pool=WorkPoolCreate(
            name="wp-1",
            type="None",
            description="None",
            base_job_template={},
        ),
    )

    snap_a_pic = await flows.create_flow(
        session=session,
        flow=Flow(name="snap-a-pic"),
    )
    await session.flush()

    deployment = await deployments.create_deployment(
        session=session,
        deployment=Deployment(
            name="Take a picture on demand",
            flow_id=snap_a_pic.id,
            paused=False,
            work_queue_id=work_pool.default_queue_id,
        ),
    )
    assert deployment
    await session.commit()

    return Deployment.model_validate(deployment, from_attributes=True)


@pytest.fixture
def take_a_picture_of_the_culprit(take_a_picture: Deployment) -> Automation:
    return Automation(
        name="If my lilies get nibbled, take a picture of the culprit",
        trigger=EventTrigger(
            expect={"animal.ingested"},
            match_related={
                "prefect.resource.role": "meal",
                "genus": "Hemerocallis",
                "species": "fulva",
            },
            posture=Posture.Reactive,
            threshold=0,
            within=timedelta(seconds=30),
        ),
        actions=[
            actions.RunDeployment(
                deployment_id=take_a_picture.id,
                parameters={
                    "camera": "back-yard",
                    "focal_ratio": 1 / 6,
                    "flash": False,
                    "meta": {
                        "automation": "{{ automation.name }}",
                    },
                },
                job_variables={"resolution": "high", "mode": "color"},
            )
        ],
    )


@pytest.fixture
def snap_that_naughty_woodchuck(
    take_a_picture_of_the_culprit: Automation,
    woodchonk_nibbled: ReceivedEvent,
) -> TriggeredAction:
    firing = Firing(
        trigger=take_a_picture_of_the_culprit.trigger,
        trigger_states={TriggerState.Triggered},
        triggered=now("UTC"),
        triggering_labels={},
        triggering_event=woodchonk_nibbled,
    )
    return TriggeredAction(
        automation=take_a_picture_of_the_culprit,
        triggered=firing.triggered,
        triggering_labels=firing.triggering_labels,
        triggering_event=firing.triggering_event,
        action=take_a_picture_of_the_culprit.actions[0],
    )


async def test_running_a_deployment(
    snap_that_naughty_woodchuck: TriggeredAction,
    take_a_picture: Deployment,
    session: AsyncSession,
):
    action = snap_that_naughty_woodchuck.action

    assert isinstance(action, actions.RunDeployment)
    assert action.source == "selected"
    assert action.deployment_id

    await action.act(snap_that_naughty_woodchuck)

    (run,) = await flow_runs.read_flow_runs(session)

    assert run.state
    assert run.state.name == "Scheduled"
    assert run.deployment_id == take_a_picture.id

    assert run.parameters == {
        "camera": "back-yard",
        "focal_ratio": 1 / 6,
        "flash": False,
        "meta": {
            "automation": snap_that_naughty_woodchuck.automation.name,
        },
    }

    assert run.created_by == CreatedBy(
        id=snap_that_naughty_woodchuck.automation.id,
        type="AUTOMATION",
        display_value=snap_that_naughty_woodchuck.automation.name,
    )

    assert run.job_variables == {"mode": "color", "resolution": "high"}


def run_deployment_triggered_action(
    deployment: Deployment, automation_name: str, triggering_event: ReceivedEvent
) -> TriggeredAction:
    automation = Automation(
        name=automation_name,
        trigger=EventTrigger(
            expect={"animal.ingested"},
            posture=Posture.Reactive,
            threshold=0,
            within=timedelta(seconds=30),
        ),
        actions=[actions.RunDeployment(deployment_id=deployment.id)],
    )
    return TriggeredAction(
        automation=automation,
        triggered=now("UTC"),
        triggering_labels={},
        triggering_event=triggering_event,
        action=automation.actions[0],
    )


def as_message(triggered_action: TriggeredAction) -> MemoryMessage:
    return MemoryMessage(
        data=triggered_action.model_dump_json().encode(), attributes=None
    )


@pytest.fixture
def orchestration_clients_built(
    monkeypatch: pytest.MonkeyPatch,
) -> list[OrchestrationClient]:
    built: list[OrchestrationClient] = []
    original_init = OrchestrationClient.__init__

    def record_init(self: OrchestrationClient, *args: Any, **kwargs: Any) -> None:
        built.append(self)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(OrchestrationClient, "__init__", record_init)
    return built


async def test_consumer_shares_one_orchestration_client_across_actions(
    take_a_picture: Deployment,
    woodchonk_nibbled: ReceivedEvent,
    orchestration_clients_built: list[OrchestrationClient],
    session: AsyncSession,
):
    first = run_deployment_triggered_action(
        take_a_picture, "First automation", woodchonk_nibbled
    )
    second = run_deployment_triggered_action(
        take_a_picture, "Second automation", woodchonk_nibbled
    )

    async with actions.consumer() as handler:
        await handler(as_message(first))
        await handler(as_message(second))

    assert len(orchestration_clients_built) == 1
    assert len(await flow_runs.read_flow_runs(session)) == 2


def automation_attribution(runs: Sequence[ORMFlowRun]) -> set[tuple[UUID, str]]:
    return {
        (run.created_by.id, run.created_by.display_value)
        for run in runs
        if run.created_by and run.created_by.id and run.created_by.display_value
    }


async def test_consumer_does_not_share_orchestration_client_with_csrf_enabled(
    take_a_picture: Deployment,
    woodchonk_nibbled: ReceivedEvent,
    orchestration_clients_built: list[OrchestrationClient],
    session: AsyncSession,
    db: PrefectDBInterface,
):
    first = run_deployment_triggered_action(
        take_a_picture, "First automation", woodchonk_nibbled
    )
    second = run_deployment_triggered_action(
        take_a_picture, "Second automation", woodchonk_nibbled
    )

    with temporary_settings({PREFECT_SERVER_API_CSRF_PROTECTION_ENABLED: True}):
        async with actions.consumer() as handler:
            assert orchestration_clients_built == []

            await handler(as_message(first))
            await handler(as_message(second))

    csrf_clients = (await session.execute(sa.select(db.CsrfToken.client))).scalars()
    assert len(set(csrf_clients)) == 2

    runs = await flow_runs.read_flow_runs(session)
    assert automation_attribution(runs) == {
        (first.automation.id, first.automation.name),
        (second.automation.id, second.automation.name),
    }


async def test_concurrent_actions_on_a_shared_client_attribute_runs_correctly(
    take_a_picture: Deployment,
    woodchonk_nibbled: ReceivedEvent,
    orchestration_clients_built: list[OrchestrationClient],
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    first = run_deployment_triggered_action(
        take_a_picture, "First automation", woodchonk_nibbled
    )
    second = run_deployment_triggered_action(
        take_a_picture, "Second automation", woodchonk_nibbled
    )

    # Hold each action at its flow run creation until both have reached it, so
    # both requests go out on the shared client while both actions are in flight.
    arrived = 0
    both_arrived = anyio.Event()
    original_create_flow_run = OrchestrationClient.create_flow_run

    async def create_flow_run_together(
        self: OrchestrationClient, *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both_arrived.set()
        await both_arrived.wait()
        return await original_create_flow_run(self, *args, **kwargs)

    monkeypatch.setattr(
        OrchestrationClient, "create_flow_run", create_flow_run_together
    )

    async with actions.consumer() as handler:
        with anyio.fail_after(30):
            async with anyio.create_task_group() as tg:
                tg.start_soon(handler, as_message(first))
                tg.start_soon(handler, as_message(second))

    assert len(orchestration_clients_built) == 1

    runs = await flow_runs.read_flow_runs(session)
    assert automation_attribution(runs) == {
        (first.automation.id, first.automation.name),
        (second.automation.id, second.automation.name),
    }


async def test_running_a_deployment_with_overrides_enabled(
    snap_that_naughty_woodchuck: TriggeredAction,
    session: AsyncSession,
):
    action = snap_that_naughty_woodchuck.action

    assert isinstance(action, actions.RunDeployment)
    assert action.job_variables is not None

    await action.act(snap_that_naughty_woodchuck)

    *_, run = await flow_runs.read_flow_runs(session)
    assert run.job_variables == {"resolution": "high", "mode": "color"}


async def test_running_a_deployment_unicode_automation_name(
    snap_that_naughty_woodchuck: TriggeredAction,
    take_a_picture: Deployment,
    session: AsyncSession,
):
    action = snap_that_naughty_woodchuck.action

    snap_that_naughty_woodchuck.automation.name = "📸 Gotcha!"

    assert isinstance(action, actions.RunDeployment)
    assert action.source == "selected"
    assert action.deployment_id

    await action.act(snap_that_naughty_woodchuck)

    (run,) = await flow_runs.read_flow_runs(session)

    assert run.state
    assert run.state.name == "Scheduled"
    assert run.deployment_id == take_a_picture.id

    assert run.parameters == {
        "camera": "back-yard",
        "focal_ratio": 1 / 6,
        "flash": False,
        "meta": {
            "automation": snap_that_naughty_woodchuck.automation.name,
        },
    }

    assert run.created_by == CreatedBy(
        id=snap_that_naughty_woodchuck.automation.id,
        type="AUTOMATION",
        display_value="📸 Gotcha!",
    )


@pytest.fixture
async def my_workspace_variable(
    session: AsyncSession,
) -> None:
    await variables.create_variable(
        session, VariableCreate(name="my_variable", value="my variable value")
    )
    await session.commit()


async def test_running_a_deployment_supports_schemas_v2(
    snap_that_naughty_woodchuck: TriggeredAction,
    take_a_picture: Deployment,
    session: AsyncSession,
    my_workspace_variable: None,
):
    action = snap_that_naughty_woodchuck.action

    snap_that_naughty_woodchuck.automation.name = "📸 Gotcha!"

    assert isinstance(action, actions.RunDeployment)
    assert action.source == "selected"
    assert action.deployment_id

    action.parameters = {
        "camera": "back-yard",
        "focal_ratio": {"__prefect_kind": "whatevs", "value": 1 / 6},
        "flash": {"__prefect_kind": "json", "value": "false"},
        "meta": {
            "__prefect_kind": "json",
            "value": '{"one_thing": "hello", "another_thing": 5}',
        },
        "somefin": {
            "__prefect_kind": "workspace_variable",
            "variable_name": "my_variable",
        },
    }

    await action.act(snap_that_naughty_woodchuck)

    (run,) = await flow_runs.read_flow_runs(session)

    assert run.state
    assert run.state.name == "Scheduled"
    assert run.deployment_id == take_a_picture.id

    assert run.parameters == {
        "camera": "back-yard",
        "focal_ratio": 1 / 6,
        "flash": False,
        "meta": {"one_thing": "hello", "another_thing": 5},
        "somefin": "my variable value",
    }

    assert run.created_by == CreatedBy(
        id=snap_that_naughty_woodchuck.automation.id,
        type="AUTOMATION",
        display_value="📸 Gotcha!",
    )


async def test_run_deployment_parameter_validation_handles_workspace_variables(
    snap_that_naughty_woodchuck: TriggeredAction,
    my_workspace_variable: None,
):
    # regression test for https://github.com/PrefectHQ/nebula/issues/7425
    # previously this would raise a `ValidationError` due to the workspace variable not being found
    # and failing to hydrate.

    actions.RunDeployment(
        deployment_id=uuid4(),
        parameters={
            "my_string": {
                "__prefect_kind": "workspace_variable",
                "variable_name": "my_variable",
            }
        },
    )


@pytest.mark.parametrize(
    "value",
    ['"string-value"', 123, True, None, {"key": ["value1", "value2"]}],
)
async def test_run_deployment_handles_json_workspace_variables(
    snap_that_naughty_woodchuck: TriggeredAction,
    session: AsyncSession,
    value: Any,
):
    await variables.create_variable(
        session, VariableCreate(name="my_workspace_var", value=value)
    )
    await session.commit()

    action = snap_that_naughty_woodchuck.action
    assert action
    assert isinstance(action, actions.RunDeployment)

    action.parameters = {
        "my_param": {
            "__prefect_kind": "workspace_variable",
            "variable_name": "my_workspace_var",
        }
    }

    await action.act(snap_that_naughty_woodchuck)


async def test_run_deployment_tojson_serializes_pydantic_event_context(
    snap_that_naughty_woodchuck: TriggeredAction,
):
    action = snap_that_naughty_woodchuck.action
    assert action
    assert isinstance(action, actions.RunDeployment)

    action.parameters = {
        "event": {
            "__prefect_kind": "json",
            "value": {
                "__prefect_kind": "jinja",
                "template": "{{ event | tojson }}",
            },
        }
    }

    parameters = await action.render_parameters(snap_that_naughty_woodchuck)
    triggering_event = snap_that_naughty_woodchuck.triggering_event
    assert triggering_event
    event_id = triggering_event.id
    assert event_id

    assert parameters["event"]["id"] == str(event_id)
    assert parameters["event"]["event"] == "animal.ingested"


async def test_run_deployment_parameter_validation_handles_top_level_hydration_error(
    snap_that_naughty_woodchuck: TriggeredAction,
):
    # regression test for: https://github.com/PrefectHQ/prefect/issues/12585
    # Model instantiation would fail with `AttributeError` instead of correctly raising a ValidationError

    with pytest.raises(ValidationError) as exc:
        actions.RunDeployment(
            deployment_id=uuid4(),
            parameters={"__prefect_kind": "json", "value": "{notajsonstring}"},
        )
    assert (
        "Invalid JSON: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
        in str(exc.value)
    )


async def test_running_a_deployment_handles_top_level_hydration_error(
    snap_that_naughty_woodchuck: TriggeredAction,
):
    # regression test for: https://github.com/PrefectHQ/prefect/issues/12585
    # The action would fail due to an `AttributeError` instead of `InvalidJSON`

    action = snap_that_naughty_woodchuck.action
    assert isinstance(action, actions.RunDeployment)
    action.parameters = {
        "__prefect_kind": "json",
        "value": "{notvalidjson}",
    }

    with pytest.raises(
        actions.ActionFailed,
    ) as exc:
        await action.act(snap_that_naughty_woodchuck)
    assert "Unable to create flow run from deployment: InvalidJSON()" in str(exc.value)


async def test_running_an_inferred_deployment(
    snap_that_naughty_woodchuck: TriggeredAction,
    take_a_picture: Deployment,
    session: AsyncSession,
):
    action = snap_that_naughty_woodchuck.action

    assert isinstance(action, actions.RunDeployment)
    action.source = "inferred"
    action.deployment_id = None

    # add a related resource for finding the associated deployment
    assert snap_that_naughty_woodchuck.triggering_event
    snap_that_naughty_woodchuck.triggering_event.related.append(
        RelatedResource.model_validate(
            {
                "prefect.resource.role": "deployment",
                "prefect.resource.id": f"prefect.deployment.{take_a_picture.id}",
            }
        )
    )

    await action.act(snap_that_naughty_woodchuck)

    (run,) = await flow_runs.read_flow_runs(session)

    assert run.state
    assert run.state.name == "Scheduled"
    assert run.deployment_id == take_a_picture.id

    assert run.parameters == {
        "camera": "back-yard",
        "focal_ratio": 1 / 6,
        "flash": False,
        "meta": {
            "automation": snap_that_naughty_woodchuck.automation.name,
        },
    }

    assert run.created_by == CreatedBy(
        id=snap_that_naughty_woodchuck.automation.id,
        type="AUTOMATION",
        display_value=snap_that_naughty_woodchuck.automation.name,
    )


async def test_orchestration_errors_are_reported_as_events(
    snap_that_naughty_woodchuck: TriggeredAction,
):
    action = snap_that_naughty_woodchuck.action
    assert isinstance(action, actions.RunDeployment)

    action.deployment_id = uuid4()  # this doesn't exist

    with pytest.raises(
        actions.ActionFailed,
        match="Unexpected status from 'run-deployment' action: 404",
    ):
        await action.act(snap_that_naughty_woodchuck)


async def test_server_errors_are_redelivered_without_duplicate_runs(
    take_a_picture: Deployment,
    woodchonk_nibbled: ReceivedEvent,
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
):
    triggered_action = run_deployment_triggered_action(
        take_a_picture, "Flaky database", woodchonk_nibbled
    )
    original_create_flow_run = OrchestrationClient.create_flow_run
    calls = 0

    async def create_flow_run(
        self: OrchestrationClient, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        nonlocal calls
        calls += 1
        response = await original_create_flow_run(self, *args, **kwargs)
        if calls == 1:
            # the run is created, but the response is lost to a server error
            return httpx.Response(503, request=response.request)
        return response

    monkeypatch.setattr(OrchestrationClient, "create_flow_run", create_flow_run)

    async with actions.consumer() as handler:
        with pytest.raises(httpx.HTTPStatusError):
            await handler(as_message(triggered_action))

        await handler(as_message(triggered_action))

    assert calls == 2
    (run,) = await flow_runs.read_flow_runs(session)
    assert run.deployment_id == take_a_picture.id


async def test_validates_templates_in_parameters(
    take_a_picture: Deployment,
):
    expected_error = "bad_template: Invalid jinja: unexpected '}'"
    with pytest.raises(ValueError, match=expected_error):
        actions.RunDeployment(
            deployment_id=take_a_picture.id,
            parameters={
                "bad_template": "This is an {{ invalid } template.",
            },
        )


async def test_validates_templates_in_list_parameters(
    take_a_picture: Deployment,
):
    expected_error = r"bad_templates\[1\]: Invalid jinja: unexpected '}'"
    with pytest.raises(ValueError, match=expected_error):
        actions.RunDeployment(
            deployment_id=take_a_picture.id,
            parameters={
                "bad_templates": ["fine", "This is an {{ invalid } template."],
            },
        )


async def test_success_event(
    snap_that_naughty_woodchuck: TriggeredAction,
    take_a_picture: Deployment,
    session: AsyncSession,
):
    action = snap_that_naughty_woodchuck.action

    # Reset after fixture setup so only this action's events are captured;
    # unpacking the full list below then catches duplicate events too.
    AssertingEventsClient.reset()

    await action.act(snap_that_naughty_woodchuck)
    await action.succeed(snap_that_naughty_woodchuck)

    runs = await flow_runs.read_flow_runs(session)
    (new_flow_run,) = runs

    await drain_pending_flow_run_state_events()
    automation_events = [
        event
        for client in AssertingEventsClient.all
        for event in client.events
        if event.event.startswith("prefect.automation.action.")
    ]
    (triggered_event, executed_event) = automation_events

    assert triggered_event.event == "prefect.automation.action.triggered"
    assert snap_that_naughty_woodchuck.triggering_event is not None
    assert triggered_event.related == [
        RelatedResource.model_validate(
            {
                "prefect.resource.id": f"prefect.deployment.{take_a_picture.id}",
                "prefect.resource.role": "target",
            }
        ),
        RelatedResource.model_validate(
            {
                "prefect.resource.id": f"prefect.flow-run.{new_flow_run.id}",
                "prefect.resource.name": new_flow_run.name,
                "prefect.resource.role": "flow-run",
            }
        ),
        RelatedResource.model_validate(
            {
                "prefect.resource.id": f"prefect.event.{snap_that_naughty_woodchuck.triggering_event.id}",
                "prefect.resource.role": "triggering-event",
            }
        ),
    ]
    assert triggered_event.payload == {
        "action_index": 0,
        "action_type": "run-deployment",
        "invocation": str(snap_that_naughty_woodchuck.id),
    }

    assert executed_event.event == "prefect.automation.action.executed"
    assert executed_event.related == [
        RelatedResource.model_validate(
            {
                "prefect.resource.id": f"prefect.deployment.{take_a_picture.id}",
                "prefect.resource.role": "target",
            }
        ),
        RelatedResource.model_validate(
            {
                "prefect.resource.id": f"prefect.flow-run.{new_flow_run.id}",
                "prefect.resource.name": new_flow_run.name,
                "prefect.resource.role": "flow-run",
            }
        ),
        RelatedResource.model_validate(
            {
                "prefect.resource.id": f"prefect.event.{snap_that_naughty_woodchuck.triggering_event.id}",
                "prefect.resource.role": "triggering-event",
            }
        ),
    ]
    assert executed_event.payload == {
        "action_index": 0,
        "action_type": "run-deployment",
        "invocation": str(snap_that_naughty_woodchuck.id),
        "status_code": 201,
    }


async def test_running_a_deployment_action_fails_with_oversized_parameters(
    snap_that_naughty_woodchuck: TriggeredAction,
    take_a_picture: Deployment,
    session: AsyncSession,
):
    """The OSS Prefect API now enforces a configurable parameter size limit,
    matching the behavior of Prefect Cloud."""
    action = snap_that_naughty_woodchuck.action

    assert isinstance(action, actions.RunDeployment)
    assert action.source == "selected"
    assert action.deployment_id
    assert action.parameters

    action.parameters["camera"] = "testing" * 100000

    with pytest.raises(actions.ActionFailed, match="Unable to create flow run"):
        await action.act(snap_that_naughty_woodchuck)


async def test_deployment_action_accepts_job_variables():
    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
        }
    )
    assert action.job_variables is None

    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
            "job_variables": None,
        }
    )
    assert action.job_variables is None

    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
            "job_variables": {},
        }
    )
    assert action.job_variables == {}

    job_vars = {"foo": "bar"}
    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
            "job_variables": job_vars,
        }
    )
    assert action.job_variables == job_vars

    job_vars = {"nested": {"vars": "ok"}}
    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
            "job_variables": job_vars,
        }
    )
    assert action.job_variables == job_vars


async def test_action_can_omit_schedule_after_field():
    """Test that the schedule_after field defaults to timedelta(0)"""
    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
        }
    )
    assert action.schedule_after == timedelta(0)


async def test_action_accepts_schedule_after_field():
    """Test that the schedule_after field accepts various timedelta values"""
    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
            "schedule_after": 3600,  # seconds
        }
    )
    assert action.schedule_after == timedelta(hours=1)

    action = actions.RunDeployment.model_validate(
        {
            "type": "run-deployment",
            "source": "inferred",
            "schedule_after": "PT2H",  # ISO 8601 duration
        }
    )
    assert action.schedule_after == timedelta(hours=2)


async def test_action_rejects_negative_schedule_after():
    """Test that negative schedule_after values are rejected"""
    with pytest.raises(ValidationError, match="schedule_after must be non-negative"):
        actions.RunDeployment.model_validate(
            {
                "type": "run-deployment",
                "source": "inferred",
                "schedule_after": -3600,
            }
        )


@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_schedule_after_schema_publishes_its_lower_bound(mode: str):
    schedule_after = actions.RunDeployment.model_json_schema(mode=mode)["properties"][
        "schedule_after"
    ]
    validator = jsonschema.Draft202012Validator(schedule_after)

    assert not validator.is_valid(-3600)
    assert validator.is_valid(0)


async def test_running_deployment_with_delay(
    snap_that_naughty_woodchuck: TriggeredAction,
    take_a_picture: Deployment,
    session: AsyncSession,
):
    """Test that the schedule_after field correctly schedules the deployment for later"""
    action = snap_that_naughty_woodchuck.action

    assert isinstance(action, actions.RunDeployment)
    # Set a 2-hour delay
    action.schedule_after = timedelta(hours=2)

    start_time = datetime.now(timezone.utc)

    await action.act(snap_that_naughty_woodchuck)

    runs = await flow_runs.read_flow_runs(session)
    assert len(runs) == 1
    run = runs[0]

    assert run.state
    assert run.state.name == "Scheduled"
    assert run.state.state_details
    assert run.state.state_details.scheduled_time

    # Verify the scheduled time is approximately 2 hours from start_time
    scheduled_time = run.state.state_details.scheduled_time
    expected_time = start_time + timedelta(hours=2)

    # Allow 10 second tolerance for test execution time
    time_diff = abs((scheduled_time - expected_time).total_seconds())
    assert time_diff < 10, (
        f"Scheduled time {scheduled_time} not close enough to expected {expected_time}"
    )


class TestWrapV1Template:
    """Tests for RunDeployment._wrap_v1_template which wraps v1-style Jinja
    template strings in the appropriate __prefect_kind structure."""

    def test_single_expression_wrapped_in_json_jinja(self):
        result = actions.RunDeployment._wrap_v1_template("{{ event.payload.count }}")
        assert result == {
            "__prefect_kind": "json",
            "value": {
                "__prefect_kind": "jinja",
                "template": "{{ event.payload.count | tojson }}",
            },
        }

    def test_single_expression_with_filter_wrapped_in_json_jinja(self):
        result = actions.RunDeployment._wrap_v1_template(
            "{{ event.payload.items | join(',') }}"
        )
        assert result == {
            "__prefect_kind": "json",
            "value": {
                "__prefect_kind": "jinja",
                "template": "{{ event.payload.items | join(',') | tojson }}",
            },
        }

    def test_string_interpolation_template_stays_plain_jinja(self):
        result = actions.RunDeployment._wrap_v1_template(
            "Hello {{ event.payload.name }}"
        )
        assert result == {
            "__prefect_kind": "jinja",
            "template": "Hello {{ event.payload.name }}",
        }

    def test_multi_expression_template_stays_plain_jinja(self):
        result = actions.RunDeployment._wrap_v1_template("{{ first }} {{ last }}")
        assert result == {
            "__prefect_kind": "jinja",
            "template": "{{ first }} {{ last }}",
        }

    def test_single_expression_with_whitespace(self):
        result = actions.RunDeployment._wrap_v1_template(
            "  {{ event.payload.count }}  "
        )
        assert result == {
            "__prefect_kind": "json",
            "value": {
                "__prefect_kind": "jinja",
                "template": "{{ event.payload.count | tojson }}",
            },
        }


class TestUpgradeV1Templates:
    """Tests for RunDeployment._upgrade_v1_templates which upgrades v1-style
    template strings in parameter dicts."""

    def test_single_expression_gets_json_jinja_wrapping(self):
        params: dict[str, Any] = {"count": "{{ event.payload.count }}"}
        actions.RunDeployment._upgrade_v1_templates(params)
        assert params == {
            "count": {
                "__prefect_kind": "json",
                "value": {
                    "__prefect_kind": "jinja",
                    "template": "{{ event.payload.count | tojson }}",
                },
            }
        }

    def test_string_interpolation_gets_plain_jinja_wrapping(self):
        params: dict[str, Any] = {"greeting": "Hello {{ name }}"}
        actions.RunDeployment._upgrade_v1_templates(params)
        assert params == {
            "greeting": {
                "__prefect_kind": "jinja",
                "template": "Hello {{ name }}",
            }
        }

    def test_non_template_values_unchanged(self):
        params: dict[str, Any] = {"count": 42, "name": "hello"}
        actions.RunDeployment._upgrade_v1_templates(params)
        assert params == {"count": 42, "name": "hello"}

    def test_existing_prefect_kind_not_upgraded(self):
        params: dict[str, Any] = {
            "x": {"__prefect_kind": "jinja", "template": "{{ value }}"}
        }
        actions.RunDeployment._upgrade_v1_templates(params)
        assert params == {"x": {"__prefect_kind": "jinja", "template": "{{ value }}"}}

    def test_list_items_upgraded(self):
        params: dict[str, Any] = {"items": ["{{ event.payload.x }}", "static"]}
        actions.RunDeployment._upgrade_v1_templates(params)
        assert params == {
            "items": [
                {
                    "__prefect_kind": "json",
                    "value": {
                        "__prefect_kind": "jinja",
                        "template": "{{ event.payload.x | tojson }}",
                    },
                },
                "static",
            ]
        }


def test_validate_parameters_direct_call():
    assert actions.RunDeployment.validate_parameters({}) == {}
    assert actions.RunDeployment.validate_parameters(None) is None
    assert actions.RunDeployment.validate_parameters({"x": 1}) == {"x": 1}

    with pytest.raises(
        ValueError, match="Invalid variable_name: expected a string, got list"
    ):
        actions.RunDeployment.validate_parameters(
            {"x": {"__prefect_kind": "workspace_variable", "variable_name": ["a"]}}
        )
