import inspect
import re
import statistics
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest import mock
from uuid import uuid4

import pytest
import respx
from httpx import Response
from opentelemetry import trace

from prefect import flow
from prefect.client.orchestration import PrefectClient, SyncPrefectClient
from prefect.client.schemas import TaskRunResult
from prefect.client.schemas.responses import DeploymentResponse
from prefect.context import FlowRunContext
from prefect.deployments import arun_deployment, run_deployment
from prefect.exceptions import PrefectHTTPStatusError
from prefect.flow_engine import run_flow, run_flow_async
from prefect.settings import (
    PREFECT_API_URL,
)
from prefect.tasks import task
from prefect.telemetry.run_telemetry import (
    LABELS_TRACEPARENT_KEY,
)
from prefect.types._datetime import now
from prefect.utilities.slugify import slugify
from tests.telemetry.instrumentation_tester import InstrumentationTester

if TYPE_CHECKING:
    from prefect.client.orchestration import PrefectClient, SyncPrefectClient
    from prefect.client.schemas.objects import Deployment


class TestRunDeployment:
    @pytest.fixture
    async def test_deployment(self, prefect_client: PrefectClient):
        flow_name = f"foo-{uuid4()}"
        flow_id = await prefect_client.create_flow_from_name(flow_name)

        deployment_id = await prefect_client.create_deployment(
            name=f"foo-deployment-{uuid4()}",
            flow_id=flow_id,
            parameter_openapi_schema={"type": "object", "properties": {}},
        )
        deployment = await prefect_client.read_deployment(deployment_id)

        return deployment, flow_name

    async def test_run_deployment_with_ephemeral_api(
        self, prefect_client: PrefectClient, test_deployment
    ):
        deployment, flow_name = test_deployment
        flow_run = await run_deployment(
            f"{flow_name}/{deployment.name}",
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.state

    async def test_run_deployment_with_deployment_id_str(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        deployment, _ = test_deployment

        flow_run = await run_deployment(
            f"{deployment.id}",
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.state

    async def test_run_deployment_with_deployment_id_uuid(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        deployment, _ = test_deployment

        flow_run = await run_deployment(
            deployment.id,
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.state

    async def test_run_deployment_with_job_vars_creates_run_with_job_vars(
        self,
        test_deployment,
        prefect_client,
    ):
        # This can be removed once the flow run infra overrides is no longer an experiment
        deployment, _ = test_deployment

        job_vars = {"foo": "bar"}
        flow_run = await run_deployment(
            deployment.id,
            timeout=0,
            job_variables=job_vars,
            client=prefect_client,
        )
        assert flow_run.job_variables == job_vars
        flow_run = await prefect_client.read_flow_run(flow_run.id)
        assert flow_run.job_variables == job_vars

    async def test_run_deployment_with_variadic_parameters_and_enforced_schema(
        self, prefect_client: PrefectClient
    ):
        @flow
        async def flow_with_variadic_parameters(x: int = 1, *args: int, **kwargs: str):
            return x, args, kwargs

        flow_id = await prefect_client.create_flow(flow_with_variadic_parameters)
        deployment_id = await prefect_client.create_deployment(
            name=f"foo-deployment-{uuid4()}",
            flow_id=flow_id,
            parameter_openapi_schema=(
                flow_with_variadic_parameters.parameters.model_dump_for_openapi()
            ),
            enforce_parameter_schema=True,
        )

        for parameters, expected in [
            ({}, (1, (), {})),
            ({"args": [2, 3], "kwargs": {"y": "z"}}, (1, (2, 3), {"y": "z"})),
            ({"x": 5, "args": [2]}, (5, (2,), {})),
        ]:
            flow_run = await run_deployment(
                deployment_id, parameters=parameters, timeout=0, client=prefect_client
            )
            assert flow_run.parameters == parameters
            assert await run_flow(flow_with_variadic_parameters, flow_run) == expected

        for parameters in [{"args": None}, {"kwargs": None}]:
            with pytest.raises(PrefectHTTPStatusError, match="409"):
                await run_deployment(
                    deployment_id,
                    parameters=parameters,
                    timeout=0,
                    client=prefect_client,
                )

    async def test_returns_flow_run_on_timeout(
        self,
        test_deployment,
        use_hosted_api_server,
    ):
        deployment, flow_name = test_deployment

        mock_flowrun_response = {
            "id": str(uuid4()),
            "flow_id": str(uuid4()),
        }

        with respx.mock(
            base_url=PREFECT_API_URL.value(), assert_all_mocked=True, using="httpx"
        ) as router:
            router.get("/csrf-token", params={"client": mock.ANY}).pass_through()
            router.get(
                f"/deployments/name/{flow_name}/{deployment.name}"
            ).pass_through()
            router.post(f"/deployments/{deployment.id}/create_flow_run").pass_through()
            flow_polls = router.request(
                "GET", re.compile(PREFECT_API_URL.value() + "/flow_runs/.*")
            ).mock(
                return_value=Response(
                    200, json={**mock_flowrun_response, "state": {"type": "SCHEDULED"}}
                )
            )

            flow_run = await run_deployment(
                f"{flow_name}/{deployment.name}", timeout=1, poll_interval=0
            )
            assert len(flow_polls.calls) > 0
            assert flow_run.state

    async def test_returns_flow_run_immediately_when_timeout_is_zero(
        self,
        test_deployment,
        use_hosted_api_server,
    ):
        deployment, flow_name = test_deployment

        mock_flowrun_response = {
            "id": str(uuid4()),
            "flow_id": str(uuid4()),
        }

        with respx.mock(
            base_url=PREFECT_API_URL.value(),
            assert_all_mocked=True,
            assert_all_called=False,
            using="httpx",
        ) as router:
            router.get("/csrf-token", params={"client": mock.ANY}).pass_through()
            router.get(
                f"/deployments/name/{flow_name}/{deployment.name}"
            ).pass_through()
            router.post(f"/deployments/{deployment.id}/create_flow_run").pass_through()
            flow_polls = router.request(
                "GET", re.compile(PREFECT_API_URL.value() + "/flow_runs/.*")
            ).mock(
                return_value=Response(
                    200, json={**mock_flowrun_response, "state": {"type": "SCHEDULED"}}
                )
            )

            flow_run = await run_deployment(
                f"{flow_name}/{deployment.name}", timeout=0, poll_interval=0
            )
            assert len(flow_polls.calls) == 0
            assert flow_run.state.is_scheduled()

    async def test_returns_flow_run_from_2_dot_0(
        self,
        test_deployment,
        use_hosted_api_server,
    ):
        """
        See https://github.com/PrefectHQ/prefect/issues/15694
        """
        deployment, flow_name = test_deployment

        mock_flowrun_response = {
            "id": str(uuid4()),
            "flow_id": str(uuid4()),
        }

        side_effects = [
            Response(
                200, json={**mock_flowrun_response, "state": {"type": "SCHEDULED"}}
            )
        ]
        side_effects.append(
            Response(
                200,
                json={
                    **mock_flowrun_response,
                    "state": {"type": "COMPLETED", "data": {"type": "unpersisted"}},
                },
            )
        )

        with respx.mock(
            base_url=PREFECT_API_URL.value(),
            assert_all_mocked=True,
            assert_all_called=False,
            using="httpx",
        ) as router:
            router.get("/csrf-token", params={"client": mock.ANY}).pass_through()
            router.get(
                f"/deployments/name/{flow_name}/{deployment.name}"
            ).pass_through()
            router.post(f"/deployments/{deployment.id}/create_flow_run").pass_through()
            router.request(
                "GET", re.compile(PREFECT_API_URL.value() + "/flow_runs/.*")
            ).mock(side_effect=side_effects)

            flow_run = await run_deployment(
                f"{flow_name}/{deployment.name}", timeout=None, poll_interval=0
            )
            assert flow_run.state.is_completed()
            assert flow_run.state.data is None

    async def test_polls_indefinitely(
        self,
        test_deployment,
        use_hosted_api_server,
    ):
        deployment, flow_name = test_deployment

        mock_flowrun_response = {
            "id": str(uuid4()),
            "flow_id": str(uuid4()),
        }

        side_effects = [
            Response(
                200, json={**mock_flowrun_response, "state": {"type": "SCHEDULED"}}
            )
        ] * 99
        side_effects.append(
            Response(
                200, json={**mock_flowrun_response, "state": {"type": "COMPLETED"}}
            )
        )

        with respx.mock(
            base_url=PREFECT_API_URL.value(),
            assert_all_mocked=True,
            assert_all_called=False,
            using="httpx",
        ) as router:
            router.get("/csrf-token", params={"client": mock.ANY}).pass_through()
            router.get(
                f"/deployments/name/{flow_name}/{deployment.name}"
            ).pass_through()
            router.post(f"/deployments/{deployment.id}/create_flow_run").pass_through()
            flow_polls = router.request(
                "GET", re.compile(PREFECT_API_URL.value() + "/flow_runs/.*")
            ).mock(side_effect=side_effects)

            await run_deployment(
                f"{flow_name}/{deployment.name}", timeout=None, poll_interval=0
            )
            assert len(flow_polls.calls) == 100

    async def test_jittered_sleeps_between_polls(
        self,
        test_deployment: "tuple[Deployment, str]",
        use_hosted_api_server: str,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployment, flow_name = test_deployment

        mock_flowrun_response = {
            "id": str(uuid4()),
            "flow_id": str(uuid4()),
        }

        side_effects = [
            Response(
                200, json={**mock_flowrun_response, "state": {"type": "SCHEDULED"}}
            )
        ] * 9
        side_effects.append(
            Response(
                200, json={**mock_flowrun_response, "state": {"type": "COMPLETED"}}
            )
        )

        sleeper = mock.AsyncMock()
        monkeypatch.setattr("prefect.deployments.flow_runs.anyio.sleep", sleeper)

        with respx.mock(
            base_url=PREFECT_API_URL.value(),
            assert_all_mocked=True,
            assert_all_called=False,
            using="httpx",
        ) as router:
            router.get("/csrf-token", params={"client": mock.ANY}).pass_through()
            router.get(
                f"/deployments/name/{flow_name}/{deployment.name}"
            ).pass_through()
            router.post(f"/deployments/{deployment.id}/create_flow_run").pass_through()
            router.request(
                "GET", re.compile(PREFECT_API_URL.value() + "/flow_runs/.*")
            ).mock(side_effect=side_effects)

            await run_deployment(
                f"{flow_name}/{deployment.name}", timeout=None, poll_interval=5
            )

        sleep_times = [call.args[0] for call in sleeper.await_args_list]
        assert len(sleep_times) == 9
        assert min(sleep_times) > 5 * 0.7
        assert max(sleep_times) < 5 * 1.3
        assert statistics.variance(sleep_times) > 0

    async def test_schedules_immediately_by_default(
        self, test_deployment, use_hosted_api_server
    ):
        deployment, flow_name = test_deployment

        scheduled_time = now("UTC")
        flow_run = await run_deployment(
            f"{flow_name}/{deployment.name}",
            timeout=0,
            poll_interval=0,
        )

        assert (flow_run.expected_start_time - scheduled_time).total_seconds() < 1

    async def test_accepts_custom_scheduled_time(
        self, test_deployment, use_hosted_api_server
    ):
        deployment, flow_name = test_deployment

        scheduled_time = now("UTC") + timedelta(minutes=5)
        flow_run = await run_deployment(
            f"{flow_name}/{deployment.name}",
            scheduled_time=scheduled_time,
            timeout=0,
            poll_interval=0,
        )

        assert (flow_run.expected_start_time - scheduled_time).total_seconds() < 1

    async def test_custom_flow_run_names(self, test_deployment, use_hosted_api_server):
        deployment, flow_name = test_deployment

        flow_run = await run_deployment(
            f"{flow_name}/{deployment.name}",
            flow_run_name="a custom flow run name",
            timeout=0,
            poll_interval=0,
        )

        assert flow_run.name == "a custom flow run name"

    async def test_accepts_tags(self, test_deployment):
        deployment, flow_name = test_deployment

        flow_run = await run_deployment(
            f"{flow_name}/{deployment.name}",
            tags=["I", "love", "prefect"],
            timeout=0,
            poll_interval=0,
        )

        assert sorted(flow_run.tags) == ["I", "love", "prefect"]

    async def test_accepts_idempotency_key(self, test_deployment):
        deployment, flow_name = test_deployment

        flow_run_a = await run_deployment(
            f"{flow_name}/{deployment.name}",
            idempotency_key="12345",
            timeout=0,
            poll_interval=0,
        )

        flow_run_b = await run_deployment(
            f"{flow_name}/{deployment.name}",
            idempotency_key="12345",
            timeout=0,
            poll_interval=0,
        )

        assert flow_run_a.id == flow_run_b.id

    async def test_links_to_parent_flow_run_when_used_in_flow_by_default(
        self, test_deployment, use_hosted_api_server, prefect_client: "PrefectClient"
    ):
        my_deployment, flow_name = test_deployment

        @flow(name=f"test_links_parent_flow_{uuid4()}")
        async def foo():
            return await run_deployment(
                f"{flow_name}/{my_deployment.name}",
                timeout=0,
                poll_interval=0,
            )

        parent_state = await foo(return_state=True)
        child_flow_run = await parent_state.result()
        assert child_flow_run.parent_task_run_id is not None
        task_run = await prefect_client.read_task_run(child_flow_run.parent_task_run_id)
        assert task_run.flow_run_id == parent_state.state_details.flow_run_id
        deployment_name = f"{flow_name}/{my_deployment.name}"
        assert isinstance(deployment_name, str)
        assert slugify(deployment_name) in task_run.task_key

    async def test_optionally_does_not_link_to_parent_flow_run_when_used_in_flow(
        self, test_deployment, use_hosted_api_server, prefect_client: "PrefectClient"
    ):
        deployment, flow_name = test_deployment

        @flow(name=f"test_optionally_no_link_{uuid4()}")
        async def foo():
            return await run_deployment(
                f"{flow_name}/{deployment.name}",
                timeout=0,
                poll_interval=0,
                as_subflow=False,
            )

        parent_state = await foo(return_state=True)
        child_flow_run = await parent_state.result()
        assert child_flow_run.parent_task_run_id is None

    @pytest.mark.usefixtures("use_hosted_api_server")
    async def test_links_to_parent_flow_run_when_used_in_task_without_flow_context(
        self, test_deployment, prefect_client
    ):
        """
        Regression test for deployments in a task on Dask and Ray task runners
        which do not have access to the flow run context - https://github.com/PrefectHQ/prefect/issues/9135
        """
        deployment, flow_name = test_deployment

        @task(name=f"yeet_deployment_{uuid4()}")
        async def yeet_deployment():
            with mock.patch.object(FlowRunContext, "get", return_value=None):
                assert FlowRunContext.get() is None
                result = await run_deployment(
                    f"{flow_name}/{deployment.name}",
                    timeout=0,
                    poll_interval=0,
                )
                return result

        @flow(name=f"test_links_task_no_context_{uuid4()}")
        async def foo():
            return await yeet_deployment()

        parent_state = await foo(return_state=True)
        child_flow_run = await parent_state.result()
        assert child_flow_run.parent_task_run_id is not None
        task_run = await prefect_client.read_task_run(child_flow_run.parent_task_run_id)
        assert task_run.flow_run_id == parent_state.state_details.flow_run_id
        assert slugify(f"{flow_name}/{deployment.name}") in task_run.task_key

    async def test_tracks_dependencies_when_used_in_flow(
        self, test_deployment, use_hosted_api_server, prefect_client, events_pipeline
    ):
        deployment, flow_name = test_deployment

        @task(name=f"bar_{uuid4()}")
        def bar():
            return "hello-world!!"

        @flow(name=f"test_tracks_deps_{uuid4()}")
        async def foo():
            upstream_task_state = bar(return_state=True)
            upstream_result = await upstream_task_state.result()
            child_flow_run = await run_deployment(
                f"{flow_name}/{deployment.name}",
                timeout=0,
                poll_interval=0,
                parameters={"x": upstream_result},
            )
            return upstream_task_state, child_flow_run

        parent_state = await foo(return_state=True)
        upstream_task_state, child_flow_run = await parent_state.result()
        assert child_flow_run.parent_task_run_id is not None

        task_run = await prefect_client.read_task_run(child_flow_run.parent_task_run_id)
        assert task_run.task_inputs == {
            "x": [
                TaskRunResult(
                    input_type="task_run",
                    id=upstream_task_state.state_details.task_run_id,
                )
            ]
        }

    async def test_tracks_parent_task_when_called_from_task(
        self, test_deployment, use_hosted_api_server, prefect_client
    ):
        """
        Test that when run_deployment is called from within a task,
        the wrapper task run tracks the calling task as a parent
        in task_inputs["__parents__"].

        This is important for the execution graph to correctly display
        the deployment flow run as nested under the calling task.

        Regression test for https://github.com/PrefectHQ/prefect/issues/19359
        """
        deployment, flow_name = test_deployment

        @task(name=f"trigger_deployment_{uuid4()}")
        async def trigger_deployment():
            return await run_deployment(
                f"{flow_name}/{deployment.name}",
                timeout=0,
                poll_interval=0,
            )

        @flow(name=f"parent_flow_{uuid4()}")
        async def parent_flow():
            return await trigger_deployment(return_state=True)

        parent_state = await parent_flow(return_state=True)
        calling_task_state = await parent_state.result()
        child_flow_run = await calling_task_state.result()

        # The wrapper task run should exist and be linked to the child flow run
        assert child_flow_run.parent_task_run_id is not None
        wrapper_task_run = await prefect_client.read_task_run(
            child_flow_run.parent_task_run_id
        )

        # The wrapper task run should have the calling task as its parent
        # in the __parents__ field, which enables proper execution graph display
        assert "__parents__" in wrapper_task_run.task_inputs
        assert wrapper_task_run.task_inputs["__parents__"] == [
            TaskRunResult(
                input_type="task_run",
                id=calling_task_state.state_details.task_run_id,
            )
        ]

    async def test_propagates_otel_trace_to_deployment_flow_run(
        self,
        test_deployment,
        instrumentation: InstrumentationTester,
        prefect_client: "PrefectClient",
    ):
        """Test that OTEL trace context gets propagated from parent flow to deployment flow run"""
        _, flow_name = test_deployment

        @flow(name=f"child_flow_{uuid4()}", flow_run_name="child-flow")
        async def child_flow() -> None:
            pass

        flow_id = await prefect_client.create_flow(child_flow)

        deployment_id = await prefect_client.create_deployment(
            name=f"foo-deployment-{uuid4()}",
            flow_id=flow_id,
            parameter_openapi_schema={"type": "object", "properties": {}},
        )
        deployment = await prefect_client.read_deployment(deployment_id)
        child_flow_name = child_flow.name

        @flow(name=f"parent_flow_{uuid4()}", flow_run_name="parent-flow")
        async def parent_flow():
            return await run_deployment(
                f"{child_flow_name}/{deployment.name}",
                timeout=0,
                poll_interval=0,
            )

        parent_state = await parent_flow(return_state=True)
        child_flow_run = await parent_state.result()

        await run_flow_async(child_flow, child_flow_run)
        # Get all spans
        spans = instrumentation.get_finished_spans()

        # Find parent flow span
        parent_span = next(
            span
            for span in spans
            if span.attributes.get("prefect.run.name") == "parent-flow"
        )
        child_span = next(
            span
            for span in spans
            if span.attributes.get("prefect.run.name") == "child-flow"
        )
        assert child_span
        assert parent_span

        assert child_span.parent.span_id == parent_span.get_span_context().span_id
        assert child_span.parent.trace_id == parent_span.get_span_context().trace_id

    async def test_propagates_otel_trace_from_app_to_deployment_flow_run(
        self,
        test_deployment,
        instrumentation: InstrumentationTester,
        prefect_client: "PrefectClient",
    ):
        """Test that OTEL trace context gets propagated from external app to deployment flow run"""
        deployment, flow_name = test_deployment

        @flow(name=f"foo_flow_{uuid4()}", flow_run_name="foo-flow")
        async def foo_flow() -> None:
            pass

        with trace.get_tracer("prefect-test").start_as_current_span(
            name="app-root-span"
        ):
            flow_run = await run_deployment(
                f"{flow_name}/{deployment.name}",
                timeout=0,
                poll_interval=0,
                client=prefect_client,
            )

            assert LABELS_TRACEPARENT_KEY in flow_run.labels

        # Get all spans
        spans = instrumentation.get_finished_spans()
        # Find parent flow span
        app_root_span = next(span for span in spans if span.name == "app-root-span")

        # Reset InstrumentationTester so that the app_root_span is forgotten
        instrumentation = InstrumentationTester()

        await run_flow_async(foo_flow, flow_run)

        # Get all spans
        spans = instrumentation.get_finished_spans()

        foo_span = next(
            span
            for span in spans
            if span.attributes.get("prefect.run.name") == "foo-flow"
        )
        assert foo_span
        assert app_root_span

        assert foo_span.parent
        assert foo_span.parent.span_id == app_root_span.get_span_context().span_id
        assert foo_span.parent.trace_id == app_root_span.get_span_context().trace_id


class TestArunDeployment:
    """Tests for the explicit async arun_deployment function."""

    @pytest.fixture
    async def test_deployment(self, prefect_client: PrefectClient):
        flow_name = f"foo-{uuid4()}"
        flow_id = await prefect_client.create_flow_from_name(flow_name)

        deployment_id = await prefect_client.create_deployment(
            name=f"foo-deployment-{uuid4()}",
            flow_id=flow_id,
            parameter_openapi_schema={"type": "object", "properties": {}},
        )
        deployment = await prefect_client.read_deployment(deployment_id)

        return deployment, flow_name

    async def test_arun_deployment_basic(
        self, prefect_client: PrefectClient, test_deployment
    ):
        """Test that arun_deployment can be called directly."""
        deployment, flow_name = test_deployment
        flow_run = await arun_deployment(
            f"{flow_name}/{deployment.name}",
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.state

    async def test_arun_deployment_with_deployment_id(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment works with deployment UUID."""
        deployment, _ = test_deployment

        flow_run = await arun_deployment(
            deployment.id,
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.state

    async def test_arun_deployment_with_parameters(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment passes parameters correctly."""
        deployment, flow_name = test_deployment

        flow_run = await arun_deployment(
            f"{flow_name}/{deployment.name}",
            parameters={"test_param": "test_value"},
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.parameters == {"test_param": "test_value"}

    async def test_arun_deployment_with_tags(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment accepts tags."""
        deployment, flow_name = test_deployment

        flow_run = await arun_deployment(
            f"{flow_name}/{deployment.name}",
            tags=["async", "test"],
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert sorted(flow_run.tags) == ["async", "test"]

    async def test_arun_deployment_with_custom_name(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment accepts custom flow run names."""
        deployment, flow_name = test_deployment

        flow_run = await arun_deployment(
            f"{flow_name}/{deployment.name}",
            flow_run_name="custom-async-run",
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert flow_run.name == "custom-async-run"

    async def test_arun_deployment_with_job_variables(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment passes job variables correctly."""
        deployment, _ = test_deployment

        job_vars = {"env.MY_VAR": "my_value"}
        flow_run = await arun_deployment(
            deployment.id,
            timeout=0,
            job_variables=job_vars,
            client=prefect_client,
        )
        assert flow_run.job_variables == job_vars

    async def test_arun_deployment_with_retries(
        self,
        test_deployment: tuple[DeploymentResponse, str],
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment configures retries and retry_delay_seconds."""
        deployment, _ = test_deployment

        default_flow_run = await arun_deployment(
            deployment.id,
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert default_flow_run.empirical_policy.retries is None
        assert default_flow_run.empirical_policy.retry_delay is None
        assert default_flow_run.empirical_policy.retry_type is None

        flow_run = await arun_deployment(
            deployment.id,
            retries=2,
            retry_delay_seconds=5,
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert flow_run.empirical_policy.retries == 2
        assert flow_run.empirical_policy.retry_delay == 5
        assert flow_run.empirical_policy.retry_type is None

        read_back = await prefect_client.read_flow_run(flow_run.id)
        assert read_back.empirical_policy.retries == 2
        assert read_back.empirical_policy.retry_delay == 5
        assert read_back.empirical_policy.retry_type is None

        zero_flow_run = await arun_deployment(
            deployment.id,
            retries=0,
            retry_delay_seconds=0,
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )
        assert zero_flow_run.empirical_policy.retries == 0
        assert zero_flow_run.empirical_policy.retry_delay == 0
        assert zero_flow_run.empirical_policy.retry_type is None

    async def test_arun_deployment_negative_timeout_raises(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment raises on negative timeout."""
        deployment, flow_name = test_deployment

        with pytest.raises(ValueError, match="`timeout` cannot be negative"):
            await arun_deployment(
                f"{flow_name}/{deployment.name}",
                timeout=-1,
                client=prefect_client,
            )

    async def test_arun_deployment_negative_poll_interval_raises(
        self,
        test_deployment: "tuple[Deployment, str]",
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment raises on negative poll_interval."""
        deployment, flow_name = test_deployment

        with pytest.raises(ValueError, match="`poll_interval` cannot be negative"):
            await arun_deployment(
                f"{flow_name}/{deployment.name}",
                poll_interval=-1,
                client=prefect_client,
            )

    async def test_arun_deployment_idempotency_key(
        self,
        test_deployment,
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment respects idempotency keys."""
        deployment, flow_name = test_deployment

        flow_run_a = await arun_deployment(
            f"{flow_name}/{deployment.name}",
            idempotency_key="async-12345",
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )

        flow_run_b = await arun_deployment(
            f"{flow_name}/{deployment.name}",
            idempotency_key="async-12345",
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )

        assert flow_run_a.id == flow_run_b.id

    async def test_arun_deployment_links_to_parent_flow(
        self,
        test_deployment,
        use_hosted_api_server,
        prefect_client: PrefectClient,
    ):
        """Test that arun_deployment links to parent flow when called from within a flow."""
        my_deployment, flow_name = test_deployment

        @flow(name=f"parent_flow_{uuid4()}")
        async def parent_flow():
            return await arun_deployment(
                f"{flow_name}/{my_deployment.name}",
                timeout=0,
                poll_interval=0,
            )

        parent_state = await parent_flow(return_state=True)
        child_flow_run = await parent_state.result()
        assert child_flow_run.parent_task_run_id is not None
        task_run = await prefect_client.read_task_run(child_flow_run.parent_task_run_id)
        assert task_run.flow_run_id == parent_state.state_details.flow_run_id


class TestRunDeploymentSyncContext:
    """Tests for run_deployment behavior in sync context."""

    @pytest.fixture
    def test_deployment_sync(self, sync_prefect_client):
        flow_name = f"foo-sync-{uuid4()}"
        flow_id = sync_prefect_client.create_flow_from_name(flow_name)

        deployment_id = sync_prefect_client.create_deployment(
            name=f"foo-sync-deployment-{uuid4()}",
            flow_id=flow_id,
            parameter_openapi_schema={"type": "object", "properties": {}},
        )
        deployment = sync_prefect_client.read_deployment(deployment_id)

        return deployment, flow_name

    def test_run_deployment_sync_basic(
        self,
        sync_prefect_client,
        test_deployment_sync,
    ):
        """Test that run_deployment works in a synchronous context."""
        deployment, flow_name = test_deployment_sync
        # Force sync execution using _sync parameter
        flow_run = run_deployment(
            f"{flow_name}/{deployment.name}",
            timeout=0,
            poll_interval=0,
            _sync=True,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.state

    def test_run_deployment_sync_with_parameters(
        self,
        sync_prefect_client,
        test_deployment_sync,
    ):
        """Test that run_deployment in sync context passes parameters correctly."""
        deployment, flow_name = test_deployment_sync

        flow_run = run_deployment(
            f"{flow_name}/{deployment.name}",
            parameters={"sync_param": "sync_value"},
            timeout=0,
            poll_interval=0,
            _sync=True,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.parameters == {"sync_param": "sync_value"}

    def test_run_deployment_sync_with_tags(
        self,
        sync_prefect_client,
        test_deployment_sync,
    ):
        """Test that run_deployment in sync context accepts tags."""
        deployment, flow_name = test_deployment_sync

        flow_run = run_deployment(
            f"{flow_name}/{deployment.name}",
            tags=["sync", "test"],
            timeout=0,
            poll_interval=0,
            _sync=True,
        )
        assert sorted(flow_run.tags) == ["sync", "test"]

    def test_run_deployment_sync_with_retries(
        self,
        sync_prefect_client: SyncPrefectClient,
        test_deployment_sync: tuple[DeploymentResponse, str],
    ):
        """Test that run_deployment in sync context configures retries and retry_delay_seconds."""
        deployment, _ = test_deployment_sync

        default_flow_run = run_deployment(
            deployment.id,
            timeout=0,
            poll_interval=0,
            _sync=True,
        )
        assert default_flow_run.empirical_policy.retries is None
        assert default_flow_run.empirical_policy.retry_delay is None
        assert default_flow_run.empirical_policy.retry_type is None

        flow_run = run_deployment(
            deployment.id,
            retries=1,
            retry_delay_seconds=5,
            timeout=0,
            poll_interval=0,
            _sync=True,
        )
        assert flow_run.empirical_policy.retries == 1
        assert flow_run.empirical_policy.retry_delay == 5
        assert flow_run.empirical_policy.retry_type is None

        read_back = sync_prefect_client.read_flow_run(flow_run.id)
        assert read_back.empirical_policy.retries == 1
        assert read_back.empirical_policy.retry_delay == 5
        assert read_back.empirical_policy.retry_type is None

        zero_flow_run = run_deployment(
            deployment.id,
            retries=0,
            retry_delay_seconds=0,
            timeout=0,
            poll_interval=0,
            _sync=True,
        )
        assert zero_flow_run.empirical_policy.retries == 0
        assert zero_flow_run.empirical_policy.retry_delay == 0
        assert zero_flow_run.empirical_policy.retry_type is None

    def test_run_deployment_sync_negative_timeout_raises(
        self,
        sync_prefect_client,
        test_deployment_sync,
    ):
        """Test that run_deployment in sync context raises on negative timeout."""
        deployment, flow_name = test_deployment_sync

        with pytest.raises(ValueError, match="`timeout` cannot be negative"):
            run_deployment(
                f"{flow_name}/{deployment.name}",
                timeout=-1,
                _sync=True,
            )

    def test_run_deployment_sync_negative_poll_interval_raises(
        self,
        sync_prefect_client: "SyncPrefectClient",
        test_deployment_sync: "tuple[Deployment, str]",
    ):
        """Test that run_deployment in sync context raises on negative poll_interval."""
        deployment, flow_name = test_deployment_sync

        with pytest.raises(ValueError, match="`poll_interval` cannot be negative"):
            run_deployment(
                f"{flow_name}/{deployment.name}",
                poll_interval=-1,
                _sync=True,
            )

    def test_run_deployment_sync_with_deployment_id(
        self,
        sync_prefect_client,
        test_deployment_sync,
    ):
        """Test that run_deployment in sync context works with deployment UUID."""
        deployment, _ = test_deployment_sync

        flow_run = run_deployment(
            deployment.id,
            timeout=0,
            poll_interval=0,
            _sync=True,
        )
        assert flow_run.deployment_id == deployment.id
        assert flow_run.state

    def test_run_deployment_sync_jittered_sleeps_between_polls(
        self,
        sync_prefect_client: "SyncPrefectClient",
        test_deployment_sync: "tuple[Deployment, str]",
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Test that the sync polling loop jitters its sleeps."""
        deployment, flow_name = test_deployment_sync

        mock_flowrun_response = {
            "id": str(uuid4()),
            "flow_id": str(uuid4()),
        }

        side_effects = [
            Response(
                200, json={**mock_flowrun_response, "state": {"type": "SCHEDULED"}}
            )
        ] * 9
        side_effects.append(
            Response(
                200, json={**mock_flowrun_response, "state": {"type": "COMPLETED"}}
            )
        )

        sleeper = mock.Mock()
        monkeypatch.setattr("time.sleep", sleeper)

        with respx.mock(
            base_url=PREFECT_API_URL.value(),
            assert_all_mocked=True,
            assert_all_called=False,
            using="httpx",
        ) as router:
            router.get("/csrf-token", params={"client": mock.ANY}).pass_through()
            router.get(
                f"/deployments/name/{flow_name}/{deployment.name}"
            ).pass_through()
            router.post(f"/deployments/{deployment.id}/create_flow_run").pass_through()
            router.request(
                "GET", re.compile(PREFECT_API_URL.value() + "/flow_runs/.*")
            ).mock(side_effect=side_effects)

            run_deployment(
                f"{flow_name}/{deployment.name}",
                timeout=None,
                poll_interval=5,
                _sync=True,
            )

        sleep_times = [call.args[0] for call in sleeper.call_args_list]
        assert len(sleep_times) == 9
        assert min(sleep_times) > 5 * 0.7
        assert max(sleep_times) < 5 * 1.3
        assert statistics.variance(sleep_times) > 0


class TestAsyncDispatchBehavior:
    """Tests to verify async_dispatch routes correctly between sync and async."""

    @pytest.fixture
    async def test_deployment(self, prefect_client: PrefectClient):
        flow_name = f"dispatch-test-{uuid4()}"
        flow_id = await prefect_client.create_flow_from_name(flow_name)

        deployment_id = await prefect_client.create_deployment(
            name=f"dispatch-deployment-{uuid4()}",
            flow_id=flow_id,
            parameter_openapi_schema={"type": "object", "properties": {}},
        )
        deployment = await prefect_client.read_deployment(deployment_id)

        return deployment, flow_name

    async def test_run_deployment_dispatches_to_async_in_async_context(
        self,
        prefect_client: PrefectClient,
        test_deployment,
    ):
        """Test that run_deployment returns a coroutine when called in async context."""
        deployment, flow_name = test_deployment

        # When called without await, run_deployment should return a coroutine in async context
        result = run_deployment(
            f"{flow_name}/{deployment.name}",
            timeout=0,
            poll_interval=0,
            client=prefect_client,
        )

        # Verify it's a coroutine
        assert inspect.iscoroutine(result)

        # Now await it
        flow_run = await result
        assert flow_run.deployment_id == deployment.id

    async def test_run_deployment_aio_attribute(
        self,
        prefect_client: PrefectClient,
        test_deployment,
    ):
        """Test that run_deployment.aio attribute references arun_deployment."""
        # The .aio attribute should be available for backward compatibility
        assert hasattr(run_deployment, "aio")
        assert run_deployment.aio is arun_deployment
