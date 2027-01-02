import contextlib
import datetime
import math
import random
from collections.abc import Awaitable, Callable
from datetime import timedelta, timezone
from typing import NoReturn, Optional
from unittest import mock
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from prefect._internal.result_records import ResultRecordMetadata
from prefect._internal.testing import retry_asserts
from prefect.server import schemas
from prefect.server.concurrency.lease_storage import (
    ConcurrencyLimitLeaseMetadata,
    get_concurrency_lease_storage,
)
from prefect.server.database import PrefectDBInterface, provide_database_interface
from prefect.server.database import orm_models as orm
from prefect.server.exceptions import ObjectNotFoundError
from prefect.server.models import (
    concurrency_limits,
    concurrency_limits_v2,
    deployments,
    flow_run_input,
    flow_runs,
    workers,
)
from prefect.server.orchestration.core_policy import (
    BypassCancellingFlowRunsWithNoInfra,
    CacheInsertion,
    CacheRetrieval,
    CopyScheduledTime,
    CopyTaskParametersID,
    CoreFlowPolicy,
    EnforceCancellingToCancelledTransition,
    EnsureOnlyScheduledFlowsMarkedLate,
    HandleFlowTerminalStateTransitions,
    HandlePausingFlows,
    HandleResumingPausedFlows,
    HandleTaskTerminalStateTransitions,
    MinimalFlowPolicy,
    PreserveDeploymentConcurrencyLeaseId,
    PreventDuplicateTransitions,
    PreventPendingTransitions,
    PreventResultDataLoss,
    PreventRunningTasksFromStoppedFlows,
    ReleaseFlowConcurrencySlots,
    ReleaseTaskConcurrencySlots,
    RemoveDeploymentConcurrencyLeaseForOldClientVersions,
    RenameReruns,
    RetryFailedFlows,
    RetryFailedTasks,
    SecureFlowConcurrencySlots,
    SecureTaskConcurrencySlots,
    UpdateFlowRunTrackerOnTasks,
    ValidateDeploymentConcurrencyAtRunning,
    WaitForScheduledTime,
)
from prefect.server.orchestration.rules import (
    ALL_ORCHESTRATION_STATES,
    TERMINAL_STATES,
    BaseOrchestrationRule,
    FlowOrchestrationContext,
    OrchestrationContext,
)
from prefect.server.schemas import actions, states
from prefect.server.schemas.responses import SetStateStatus
from prefect.server.schemas.states import StateType
from prefect.server.services.repossessor import revoke_expired_lease
from prefect.settings import (
    PREFECT_DEPLOYMENT_CONCURRENCY_SLOT_WAIT_SECONDS,
    PREFECT_SERVER_CONCURRENCY_INITIAL_DEPLOYMENT_LEASE_DURATION,
    get_current_settings,
    temporary_settings,
)
from prefect.types._datetime import DateTime, now, parse_datetime

pytestmark = pytest.mark.clear_db

# Convert constants from sets to lists for deterministic ordering of tests
ALL_ORCHESTRATION_STATES = list(
    sorted(ALL_ORCHESTRATION_STATES, key=lambda item: str(item))
    # Set the key to sort the `None` state
)
TERMINAL_STATES = list(sorted(TERMINAL_STATES))


class ExpectedDeploymentConcurrencyAcquisitionAbortRace(AssertionError):
    """An orphaned acquisition lease consumed replacement capacity."""


def transition_names(transition):
    initial = f"{transition[0].name if transition[0] else None}"
    proposed = f" => {transition[1].name if transition[1] else None}"
    return initial + proposed


async def commit_and_assert_lease_revoked(session: AsyncSession, lease_id: UUID):
    """Commit the session and wait for the deferred revocation of `lease_id`."""
    await session.commit()
    lease_storage = get_concurrency_lease_storage()
    async for attempt in retry_asserts(max_attempts=10, delay=0.05):
        with attempt:
            assert await lease_storage.read_lease(lease_id) is None


async def assert_deployment_concurrency_limit(
    session,
    deployment,
    expected_limit: int,
    expected_active_slots: int,
):
    """
    Assert that the deployment concurrency limit matches the expected values.
    Args:
        session: The database session.
        deployment_id: The ID of the deployment to check.
        expected_limit: The expected concurrency limit.
        expected_active_slots: The expected number of active slots.
    Raises:
        AssertionError: If the actual values don't match the expected values.
    """
    await session.refresh(deployment)
    limit = deployment.global_concurrency_limit
    assert limit is not None, (
        f"No concurrency limit found for deployment {deployment.id}"
    )
    assert limit.limit == expected_limit, (
        f"Expected concurrency limit {expected_limit}, but got {limit.limit}"
    )
    assert limit.active_slots == expected_active_slots, (
        f"Expected {expected_active_slots} active slots, but got {limit.active_slots}"
    )


@pytest.fixture
def fizzling_rule():
    class FizzlingRule(BaseOrchestrationRule):
        FROM_STATES = ALL_ORCHESTRATION_STATES
        TO_STATES = ALL_ORCHESTRATION_STATES

        async def before_transition(
            self,
            initial_state: states.State,
            proposed_state: states.State,
            context: OrchestrationContext,
        ):
            # this rule mutates the proposed state type, but won't fizzle itself upon exiting
            mutated_state = proposed_state.model_copy()
            mutated_state.type = random.choice(
                list(set(states.StateType) - {initial_state.type, proposed_state.type})
            )
            await self.reject_transition(mutated_state, reason="for testing, of course")

    return FizzlingRule


@pytest.mark.parametrize("run_type", ["task", "flow"])
class TestWaitForScheduledTimeRule:
    @pytest.mark.parametrize(
        "initial_state_type", [states.StateType.SCHEDULED, states.StateType.PENDING]
    )
    async def test_running_after_scheduled_start_time_is_not_delayed(
        self,
        session,
        run_type,
        initialize_orchestration,
        initial_state_type,
    ):
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_details={
                "scheduled_time": now("UTC") - datetime.timedelta(minutes=5)
            },
        )

        async with WaitForScheduledTime(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.validated_state_type == proposed_state_type

    @pytest.mark.parametrize(
        "initial_state_type", [states.StateType.SCHEDULED, states.StateType.PENDING]
    )
    async def test_running_before_scheduled_start_time_is_delayed(
        self,
        session,
        run_type,
        initialize_orchestration,
        initial_state_type,
    ):
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        scheduled_time = now("UTC") + timedelta(minutes=5)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_details={"scheduled_time": scheduled_time},
        )

        # Bracket the rule execution so slow DB setup in initialize_orchestration
        # cannot shift delay_seconds outside a fixed 300s tolerance.
        before = now("UTC")
        async with WaitForScheduledTime(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()
        after = now("UTC")

        assert ctx.response_status == SetStateStatus.WAIT
        assert ctx.proposed_state is None
        min_delay = math.floor((scheduled_time - after).total_seconds())
        max_delay = math.ceil((scheduled_time - before).total_seconds())
        assert min_delay <= ctx.response_details.delay_seconds <= max_delay

    @pytest.mark.parametrize(
        "proposed_state_type",
        [
            states.StateType.COMPLETED,
            states.StateType.FAILED,
            states.StateType.CANCELLED,
            states.StateType.CRASHED,
        ],
    )
    async def test_scheduling_rule_does_not_fire_against_other_state_types(
        self,
        session,
        run_type,
        initialize_orchestration,
        proposed_state_type,
    ):
        initial_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_details={"scheduled_time": now("UTC") + timedelta(minutes=5)},
        )

        scheduling_rule = WaitForScheduledTime(ctx, *intended_transition)
        async with scheduling_rule as ctx:
            pass
        assert await scheduling_rule.invalid()


@pytest.mark.parametrize("run_type", ["task", "flow"])
class TestCopyScheduledTime:
    async def test_scheduled_time_copied_from_scheduled_to_pending(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.SCHEDULED
        proposed_state_type = states.StateType.PENDING
        intended_transition = (initial_state_type, proposed_state_type)
        scheduled_time = now("UTC") - timedelta(minutes=5)

        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_details={"scheduled_time": scheduled_time},
        )

        async with CopyScheduledTime(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.validated_state_type == proposed_state_type
        assert ctx.validated_state.state_details.scheduled_time == scheduled_time

    @pytest.mark.parametrize(
        "proposed_state_type",
        [
            states.StateType.COMPLETED,
            states.StateType.FAILED,
            states.StateType.CANCELLED,
            states.StateType.CRASHED,
            states.StateType.RUNNING,
        ],
    )
    async def test_scheduled_time_not_copied_for_other_transitions(
        self,
        session,
        run_type,
        initialize_orchestration,
        proposed_state_type,
    ):
        initial_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_details={"scheduled_time": now("UTC") + timedelta(minutes=5)},
        )

        scheduling_rule = CopyScheduledTime(ctx, *intended_transition)
        async with scheduling_rule as ctx:
            await ctx.validate_proposed_state()

        assert await scheduling_rule.invalid()


class TestCopyTaskParametersID:
    @pytest.mark.parametrize(
        "initial_state_type",
        [
            states.StateType.SCHEDULED,
            states.StateType.PENDING,
        ],
    )
    @pytest.mark.parametrize(
        "proposed_state_type",
        [
            states.StateType.PENDING,
            states.StateType.RUNNING,
        ],
    )
    async def test_task_parameters_id_copied_from_scheduled_to_pending(
        self,
        session,
        initialize_orchestration,
        initial_state_type,
        proposed_state_type,
    ):
        intended_transition = (initial_state_type, proposed_state_type)
        task_parameters_id = uuid4()

        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_details={"task_parameters_id": task_parameters_id},
        )

        async with CopyTaskParametersID(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.validated_state_type == proposed_state_type
        assert (
            ctx.validated_state.state_details.task_parameters_id == task_parameters_id
        )

    @pytest.mark.parametrize(
        "initial_state_type",
        [
            states.StateType.SCHEDULED,
            states.StateType.PENDING,
        ],
    )
    @pytest.mark.parametrize(
        "proposed_state_type",
        [
            states.StateType.COMPLETED,
            states.StateType.FAILED,
            states.StateType.CANCELLED,
            states.StateType.CRASHED,
        ],
    )
    async def test_task_parameters_id_not_copied_for_other_transitions(
        self,
        session,
        initialize_orchestration,
        initial_state_type,
        proposed_state_type,
    ):
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_details={"task_parameters_id": uuid4()},
        )

        scheduling_rule = CopyTaskParametersID(ctx, *intended_transition)
        async with scheduling_rule as ctx:
            await ctx.validate_proposed_state()

        assert await scheduling_rule.invalid()


class TestCachingBackendLogic:
    @pytest.mark.parametrize(
        ["expiration", "expected_status", "expected_name"],
        [
            (now("UTC") - timedelta(days=1), SetStateStatus.ACCEPT, "Running"),
            (now("UTC") + timedelta(days=1), SetStateStatus.REJECT, "Cached"),
            (None, SetStateStatus.REJECT, "Cached"),
        ],
        ids=["past", "future", "null"],
    )
    async def test_set_and_retrieve_unexpired_cached_states(
        self,
        session,
        initialize_orchestration,
        expiration,
        expected_status,
        expected_name,
    ):
        caching_policy = [CacheInsertion, CacheRetrieval]

        # this first proposed state is added to the cache table
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.COMPLETED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx1 = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_details={"cache_key": "cache-hit", "cache_expiration": expiration},
            proposed_details={"cache_key": "cache-hit", "cache_expiration": expiration},
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in caching_policy:
                ctx1 = await stack.enter_async_context(rule(ctx1, *intended_transition))
            await ctx1.validate_proposed_state()

        assert ctx1.response_status == SetStateStatus.ACCEPT

        initial_state_type = states.StateType.PENDING
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx2 = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_details={"cache_key": "cache-hit", "cache_expiration": expiration},
            proposed_details={"cache_key": "cache-hit", "cache_expiration": expiration},
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in caching_policy:
                ctx2 = await stack.enter_async_context(rule(ctx2, *intended_transition))
            await ctx2.validate_proposed_state()

        assert ctx2.response_status == expected_status
        assert ctx2.validated_state.name == expected_name

    async def test_cache_insertion_requires_validated_state(
        self,
        session,
        initialize_orchestration,
    ):
        """Regression test for the bug observed when exiting the CacheInsertion
        rule after a database error that prevented committing the validated state"""
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.COMPLETED
        intended_transition = (initial_state_type, proposed_state_type)
        expiration = now("UTC") - timedelta(days=1)

        ctx1 = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_details={"cache_key": "cache-hit", "cache_expiration": expiration},
            proposed_details={"cache_key": "cache-hit", "cache_expiration": expiration},
        )

        with pytest.raises(ValueError, match="this better be mine"):
            async with contextlib.AsyncExitStack() as stack:
                ctx1 = await stack.enter_async_context(
                    CacheInsertion(ctx1, *intended_transition)
                )
                # Simulate an exception (for example, a database error) that happens
                # within the context manager; when this happens, we've observed the
                # CacheInsertion to raise:
                #
                #   AttributeError: 'NoneType' object has no attribute 'state_details'
                #
                # because the `validated_state` passed to its after_transition
                # handler is None
                raise ValueError("this better be mine")

    @pytest.mark.parametrize(
        "proposed_state_type",
        # Include all state types but COMPLETED; cast to sorted list for determinism
        list(sorted(set(states.StateType) - set([states.StateType.COMPLETED]))),
        ids=lambda statetype: statetype.name,
    )
    async def test_only_cache_completed_states(
        self,
        session,
        initialize_orchestration,
        proposed_state_type,
    ):
        caching_policy = [CacheInsertion, CacheRetrieval]

        # this first proposed state is added to the cache table
        initial_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx1 = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_details={"cache_key": "cache-hit"},
            proposed_details={"cache_key": "cache-hit"},
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in caching_policy:
                ctx1 = await stack.enter_async_context(rule(ctx1, *intended_transition))
            await ctx1.validate_proposed_state()

        assert ctx1.response_status == SetStateStatus.ACCEPT

        initial_state_type = states.StateType.PENDING
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx2 = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_details={"cache_key": "cache-hit"},
            proposed_details={"cache_key": "cache-hit"},
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in caching_policy:
                ctx2 = await stack.enter_async_context(rule(ctx2, *intended_transition))
            await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.ACCEPT


class TestFlowRetryingRule:
    async def test_retries(
        self,
        session,
        initialize_orchestration,
        monkeypatch,
        frozen_time,
    ):
        failed_task_runs = [
            mock.Mock(id="task_run_001"),
            mock.Mock(id="task_run_002"),
        ]
        read_task_runs = AsyncMock(side_effect=lambda *args, **kwargs: failed_task_runs)
        monkeypatch.setattr(
            "prefect.server.models.task_runs.read_task_runs", read_task_runs
        )
        set_task_run_state = AsyncMock()
        monkeypatch.setattr(
            "prefect.server.models.task_runs.set_task_run_state", set_task_run_state
        )

        retry_policy = [RetryFailedFlows]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.run.run_count = 1
        ctx.run_settings.retries = 1

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        # When retrying a flow any failed tasks should be set to AwaitingRetry
        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.SCHEDULED

    async def test_retry_state_keeps_the_proposed_transition_id(
        self,
        session,
        initialize_orchestration,
    ):
        transition_id = uuid4()
        intended_transition = (states.StateType.RUNNING, states.StateType.FAILED)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            proposed_details={"transition_id": transition_id},
        )
        ctx.run.run_count = 1
        ctx.run_settings.retries = 1

        async with RetryFailedFlows(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state.name == "AwaitingRetry"
        # lets `PreventDuplicateTransitions` recognize a resend of the `Failed` proposal
        assert ctx.validated_state.state_details.transition_id == transition_id

    async def test_stops_retrying_eventually(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RetryFailedFlows]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.run.run_count = 2
        ctx.run_settings.retries = 1

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.FAILED

    async def test_sets_retry_type(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RetryFailedFlows]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.run.run_count = 2
        ctx.run_settings.retries = 3

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.run.empirical_policy.retry_type == "in_process"

    async def test_clears_retry_type_on_exhausted_retries(
        self,
        session,
        initialize_orchestration,
    ):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/17913
        """
        retry_policy = [RetryFailedFlows]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.run.run_count = 2
        ctx.run_settings.retries = 1

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.run.empirical_policy.retry_type is None


class TestManualFlowRetries:
    @pytest.fixture
    async def in_process_retry(
        self, session: AsyncSession, deployment: orm.Deployment
    ) -> orm.FlowRun:
        run = await flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=deployment.flow_id,
                deployment_id=deployment.id,
                work_queue_id=deployment.work_queue_id,
                empirical_policy=schemas.core.FlowRunPolicy(retries=1),
                state=states.Running(),
            ),
        )
        result = await flow_runs.set_flow_run_state(
            session, run.id, states.Failed(), flow_policy=CoreFlowPolicy
        )
        assert result.status == SetStateStatus.REJECT
        assert result.state is not None
        assert result.state.name == "AwaitingRetry"
        return run

    @pytest.mark.parametrize("terminal_state", TERMINAL_STATES)
    @pytest.mark.parametrize("retry_name", ["AwaitingRetry", "Scheduled"])
    async def test_workers_can_pick_up_forced_retry_after_in_process_retry(
        self,
        session: AsyncSession,
        in_process_retry: orm.FlowRun,
        work_pool: orm.WorkPool,
        terminal_state: StateType,
        retry_name: str,
    ):
        run = in_process_retry
        result = await flow_runs.set_flow_run_state(
            session, run.id, states.Running(), flow_policy=CoreFlowPolicy
        )
        assert result.status == SetStateStatus.ACCEPT
        # Without force, failing with no retries left already clears the retry type.
        result = await flow_runs.set_flow_run_state(
            session,
            run.id,
            states.State(type=terminal_state),
            force=terminal_state == StateType.FAILED,
            flow_policy=CoreFlowPolicy,
        )
        assert result.status == SetStateStatus.ACCEPT
        assert run.empirical_policy.retry_type == "in_process"

        result = await flow_runs.set_flow_run_state(
            session,
            run.id,
            states.Scheduled(name=retry_name),
            force=True,
            flow_policy=CoreFlowPolicy,
        )
        assert result.status == SetStateStatus.ACCEPT
        assert run.empirical_policy.retry_type == "reschedule"
        polled = await workers.get_scheduled_flow_runs(
            session, work_pool_ids=[work_pool.id]
        )
        assert [row.flow_run.id for row in polled] == [run.id]

    async def test_workers_cannot_pick_up_a_local_retry_without_a_deployment(
        self, session: AsyncSession, flow: orm.Flow, work_pool: orm.WorkPool
    ):
        run = await flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                work_queue_id=work_pool.default_queue_id,
                empirical_policy=schemas.core.FlowRunPolicy(
                    retry_type="in_process", pause_keys={"approval"}
                ),
                state=states.Crashed(),
            ),
        )

        result = await flow_runs.set_flow_run_state(
            session, run.id, states.Scheduled(), force=True, flow_policy=CoreFlowPolicy
        )
        assert result.status == SetStateStatus.ACCEPT
        assert not await workers.get_scheduled_flow_runs(
            session, work_pool_ids=[work_pool.id]
        )
        assert run.empirical_policy.retry_type == "in_process"
        assert run.empirical_policy.pause_keys == set()

    async def test_workers_cannot_pick_up_an_aborted_forced_retry(
        self,
        session: AsyncSession,
        in_process_retry: orm.FlowRun,
        work_pool: orm.WorkPool,
    ):
        run = in_process_retry
        for state in (states.Running(), states.Crashed()):
            result = await flow_runs.set_flow_run_state(
                session, run.id, state, flow_policy=CoreFlowPolicy
            )
            assert result.status == SetStateStatus.ACCEPT

        # A non-string artifact key fails validation when the state is written.
        result = await flow_runs.set_flow_run_state(
            session,
            run.id,
            states.Scheduled(data={"artifact_key": ["invalid"]}),
            force=True,
            flow_policy=CoreFlowPolicy,
        )
        assert result.status == SetStateStatus.ABORT
        assert not await workers.get_scheduled_flow_runs(
            session, work_pool_ids=[work_pool.id]
        )
        assert run.empirical_policy.retry_type == "in_process"

    @pytest.mark.parametrize("force", [True, False])
    @pytest.mark.parametrize("retry_type", ["in_process", None])
    async def test_keyed_pause_can_fire_again_after_manual_retry(
        self,
        session: AsyncSession,
        deployment: orm.Deployment,
        retry_type: str | None,
        force: bool,
    ):
        run = await flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=deployment.flow_id,
                deployment_id=deployment.id,
                empirical_policy=schemas.core.FlowRunPolicy(
                    pause_keys={"approval"}, resuming=True, retry_type=retry_type
                ),
                state=states.Crashed(),
            ),
        )
        result = await flow_runs.set_flow_run_state(
            session,
            run.id,
            states.AwaitingRetry(),
            force=force,
            flow_policy=CoreFlowPolicy,
        )
        assert result.status == SetStateStatus.ACCEPT
        assert run.empirical_policy.pause_keys == set()
        assert run.empirical_policy.resuming is False

        for state in (
            states.Running(),
            states.Paused(pause_key="approval", timeout_seconds=60),
        ):
            result = await flow_runs.set_flow_run_state(
                session, run.id, state, flow_policy=CoreFlowPolicy
            )
            assert result.status == SetStateStatus.ACCEPT

    @pytest.mark.parametrize("force", [True, False])
    async def test_workers_cannot_pick_up_a_waiting_in_process_retry(
        self,
        session: AsyncSession,
        in_process_retry: orm.FlowRun,
        work_pool: orm.WorkPool,
        force: bool,
    ):
        # Poll without a time cutoff so the delay itself cannot hide the run.
        assert not await workers.get_scheduled_flow_runs(
            session, work_pool_ids=[work_pool.id]
        )
        result = await flow_runs.set_flow_run_state(
            session,
            in_process_retry.id,
            states.AwaitingRetry(),
            force=force,
            flow_policy=CoreFlowPolicy,
        )
        assert result.status == SetStateStatus.ACCEPT
        assert not await workers.get_scheduled_flow_runs(
            session, work_pool_ids=[work_pool.id]
        )

    async def test_can_manual_retry_with_arbitrary_state_name(
        self,
        session,
        initialize_orchestration,
    ):
        manual_retry_policy = [HandleFlowTerminalStateTransitions]
        initial_state_type = states.StateType.FAILED
        proposed_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.proposed_state.name = "FooBar"
        ctx.run.run_count = 2
        ctx.run.deployment_id = uuid4()
        ctx.run_settings.retries = 1

        async with contextlib.AsyncExitStack() as stack:
            for rule in manual_retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.run_count == 2

    async def test_cannot_manual_retry_without_deployment(
        self,
        session,
        initialize_orchestration,
    ):
        manual_retry_policy = [HandleFlowTerminalStateTransitions]
        initial_state_type = states.StateType.FAILED
        proposed_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            flow_retries=1,
        )
        ctx.proposed_state.name = "AwaitingRetry"
        ctx.run.run_count = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in manual_retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.ABORT
        assert ctx.run.run_count == 2

    async def test_manual_retrying_works_even_when_exceeding_max_retries(
        self,
        session,
        initialize_orchestration,
    ):
        manual_retry_policy = [HandleFlowTerminalStateTransitions]
        initial_state_type = states.StateType.FAILED
        proposed_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            flow_retries=1,
        )
        ctx.proposed_state.name = "AwaitingRetry"
        ctx.run.deployment_id = uuid4()
        ctx.run.run_count = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in manual_retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.run_count == 2

    async def test_manual_retrying_bypasses_terminal_state_protection(
        self,
        session,
        initialize_orchestration,
    ):
        manual_retry_policy = [HandleFlowTerminalStateTransitions]
        initial_state_type = states.StateType.FAILED
        proposed_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            flow_retries=10,
        )
        ctx.proposed_state.name = "AwaitingRetry"
        ctx.run.deployment_id = uuid4()
        ctx.run.run_count = 3

        async with contextlib.AsyncExitStack() as stack:
            for rule in manual_retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.run_count == 3

    @pytest.mark.parametrize(
        "proposed_state_type",
        [states.StateType.SCHEDULED, states.StateType.FAILED],
    )
    async def test_manual_retry_updates_retry_type(
        self,
        session,
        initialize_orchestration,
        proposed_state_type,
    ):
        manual_retry_policy = [HandleFlowTerminalStateTransitions]
        initial_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.proposed_state.name = "AwaitingRetry"
        ctx.run.deployment_id = uuid4()
        ctx.run.run_count = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in manual_retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        if proposed_state_type == states.StateType.SCHEDULED:
            assert ctx.run.empirical_policy.retry_type == "reschedule"
        else:
            assert ctx.run.empirical_policy.retry_type is None


class TestUpdatingFlowRunTrackerOnTasks:
    @pytest.mark.parametrize(
        "flow_run_count,initial_state_type",
        [(5, None), (42, StateType.SCHEDULED)],
    )
    async def test_task_runs_track_corresponding_flow_runs(
        self,
        session,
        initialize_orchestration,
        flow_run_count,
        initial_state_type,
    ):
        update_policy = [
            UpdateFlowRunTrackerOnTasks,
        ]
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            flow_run_count=flow_run_count,
        )

        flow_run = await ctx.flow_run()
        assert flow_run.run_count == flow_run_count
        ctx.run.flow_run_run_count = 1

        async with contextlib.AsyncExitStack() as stack:
            for rule in update_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.run.flow_run_run_count == flow_run_count

    async def test_task_run_tracking_raises_informative_errors_on_missing_flow_runs(
        self,
        session,
        initialize_orchestration,
        monkeypatch,
    ):
        update_policy = [
            UpdateFlowRunTrackerOnTasks,
        ]
        initial_state_type = states.StateType.PENDING
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            flow_run_count=42,
        )

        flow_run = await ctx.flow_run()
        assert flow_run.run_count == 42
        ctx.run.flow_run_run_count = 1

        async def missing_flow_run(self):
            return None

        with pytest.raises(ObjectNotFoundError, match="Unable to read flow run"):
            async with contextlib.AsyncExitStack() as stack:
                for rule in update_policy:
                    ctx = await stack.enter_async_context(
                        rule(ctx, *intended_transition)
                    )
                    monkeypatch.setattr(
                        "prefect.server.orchestration.rules.TaskOrchestrationContext.flow_run",
                        missing_flow_run,
                    )

        assert ctx.run.flow_run_run_count == 1, (
            "The run count should not be updated if the flow run is missing"
        )


class TestPermitRerunningFailedTaskRuns:
    """
    Following https://github.com/PrefectHQ/prefect/pull/9152 some of these test names
    may be stale however they are retained to simplify understanding of changed
    behavior. Generally, failed task runs can just retry whenever they want now.
    """

    async def test_bypasses_terminal_state_rule_if_flow_is_retrying(
        self,
        session,
        initialize_orchestration,
    ):
        rerun_policy = [
            HandleTaskTerminalStateTransitions,
            UpdateFlowRunTrackerOnTasks,
        ]
        initial_state_type = states.StateType.FAILED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            flow_retries=10,
        )
        flow_run = await ctx.flow_run()
        flow_run.run_count = 4
        ctx.run.flow_run_run_count = 2
        ctx.run.run_count = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in rerun_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.run_count == 0
        assert ctx.proposed_state.name == "Retrying"
        assert ctx.run.flow_run_run_count == 4, (
            "Orchestration should update the flow run run count tracker"
        )

    async def test_can_run_again_even_if_exceeding_flow_runs_count(
        self,
        session,
        initialize_orchestration,
    ):
        rerun_policy = [
            HandleTaskTerminalStateTransitions,
            UpdateFlowRunTrackerOnTasks,
        ]
        initial_state_type = states.StateType.FAILED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_state_data="test",
            flow_retries=10,
        )
        flow_run = await ctx.flow_run()
        flow_run.run_count = 3
        ctx.run.flow_run_run_count = 3
        ctx.run.run_count = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in rerun_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.run_count == 0
        assert ctx.proposed_state.type == StateType.RUNNING
        assert ctx.run.flow_run_run_count == 3

    async def test_bypasses_terminal_state_rule_if_configured_automatic_retries_is_exceeded(
        self,
        session,
        initialize_orchestration,
    ):
        # this functionality enables manual retries to occur even if all automatic
        # retries have been consumed

        rerun_policy = [
            HandleTaskTerminalStateTransitions,
            UpdateFlowRunTrackerOnTasks,
        ]
        initial_state_type = states.StateType.FAILED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            flow_retries=1,
        )
        flow_run = await ctx.flow_run()
        flow_run.run_count = 4
        ctx.run.flow_run_run_count = 2
        ctx.run.run_count = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in rerun_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.run_count == 0
        assert ctx.proposed_state.name == "Retrying"
        assert ctx.run.flow_run_run_count == 4, (
            "Orchestration should update the flow run run count tracker"
        )

    async def test_cleans_up_after_invalid_transition(
        self,
        session,
        initialize_orchestration,
        fizzling_rule,
    ):
        rerun_policy = [
            HandleTaskTerminalStateTransitions,
            UpdateFlowRunTrackerOnTasks,
            fizzling_rule,
        ]
        initial_state_type = states.StateType.FAILED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            flow_retries=10,
        )
        flow_run = await ctx.flow_run()
        flow_run.run_count = 4
        ctx.run.flow_run_run_count = 2
        ctx.run.run_count = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in rerun_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.run.run_count == 2
        assert ctx.proposed_state.name == "Retrying"
        assert ctx.run.flow_run_run_count == 2


class TestTaskRetryingRule:
    async def test_retry_potential_failures(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 2
        run_settings.retries = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.SCHEDULED

    async def test_task_retry_uses_configured_delay(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 2
        run_settings.retries = 2
        run_settings.retry_delay = 10

        async with contextlib.AsyncExitStack() as stack:
            orchestration_start = now("UTC")
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        scheduled_time = ctx.validated_state.state_details.scheduled_time
        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.SCHEDULED
        assert math.isclose(
            (scheduled_time - orchestration_start).seconds, 10, rel_tol=0.1
        )

    @pytest.mark.parametrize("retry", [1, 2, 3, 4, 5])
    async def test_retry_uses_configured_delays(
        self, session, initialize_orchestration, retry
    ):
        retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = retry
        run_settings.retries = 5

        configured_retry_delays = [2, 3, 5, 7, 11]
        run_settings.retry_delay = configured_retry_delays

        async with contextlib.AsyncExitStack() as stack:
            orchestration_start = now("UTC")
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        scheduled_time = ctx.validated_state.state_details.scheduled_time
        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.SCHEDULED
        assert math.isclose(
            (scheduled_time - orchestration_start).seconds,
            configured_retry_delays[retry - 1],
            rel_tol=0.1,
        )

    async def test_retry_uses_falls_back_to_last_delay(
        self, session, initialize_orchestration
    ):
        retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 6
        run_settings.retries = 6

        configured_retry_delays = [2, 3, 5, 7]
        run_settings.retry_delay = configured_retry_delays

        async with contextlib.AsyncExitStack() as stack:
            orchestration_start = now("UTC")
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        scheduled_time = ctx.validated_state.state_details.scheduled_time
        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.SCHEDULED
        assert math.isclose(
            (scheduled_time - orchestration_start).seconds,
            configured_retry_delays[-1],
            rel_tol=0.1,
        )

    async def test_retries_can_jitter_sleeps(
        self, session, initialize_orchestration, monkeypatch
    ):
        def randomizer(average_interval, clamping_factor=0.3):
            # is not really a randomizer
            return average_interval * (1 + clamping_factor)

        monkeypatch.setattr(
            "prefect.server.orchestration.core_policy.clamped_poisson_interval",
            randomizer,
        )

        retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 2
        run_settings.retries = 2

        run_settings.retry_delay = 10
        run_settings.retry_jitter_factor = 9

        async with contextlib.AsyncExitStack() as stack:
            orchestration_start = now("UTC")
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        scheduled_time = ctx.validated_state.state_details.scheduled_time
        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.SCHEDULED
        assert math.isclose(
            (scheduled_time - orchestration_start).seconds,
            100,
            rel_tol=0.1,
        )

    async def test_jitter_with_zero_delay_does_not_raise(
        self, session, initialize_orchestration
    ):
        """Regression test: setting retry_jitter_factor without retry_delay must not
        raise ZeroDivisionError.

        clamped_poisson_interval(0, ...) divides by zero when computing the exponential
        CDF with average_interval=0.  The policy must skip jitter and fall back to
        base_delay (0) when retry_delay is None or 0.
        """
        retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 1
        run_settings.retries = 2
        # retry_delay intentionally left unset (None → base_delay=0)
        run_settings.retry_delay = None
        run_settings.retry_jitter_factor = 0.5

        # Should not raise ZeroDivisionError
        async with contextlib.AsyncExitStack() as stack:
            orchestration_start = now("UTC")
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        scheduled_time = ctx.validated_state.state_details.scheduled_time
        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.SCHEDULED
        # With base_delay=0, the scheduled time should be approximately now (no delay).
        assert abs((scheduled_time - orchestration_start).total_seconds()) < 5

    async def test_stops_retrying_eventually(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 3
        run_settings.retries = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.FAILED

    async def test_not_retriable_detail_set(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )
        ctx.run.run_count = 1
        ctx.run_settings.retries = 2
        ctx.proposed_state.state_details.retriable = False
        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.FAILED

    async def test_manual_retry_works_even_when_not_retriable(
        self,
        session,
        initialize_orchestration,
    ):
        manual_retry_policy = [RetryFailedTasks]
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.FAILED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            flow_retries=1,
        )
        ctx.proposed_state.name = "AwaitingRetry"
        ctx.run.run_count = 1
        ctx.run_settings.retries = 2
        ctx.proposed_state.state_details.retriable = False

        async with contextlib.AsyncExitStack() as stack:
            for rule in manual_retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))

        assert ctx.response_status == SetStateStatus.ACCEPT


class TestRenameRetryingStates:
    async def test_rerun_states_get_renamed(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RenameReruns]
        initial_state_type = states.StateType.SCHEDULED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 2
        run_settings.retries = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.RUNNING
        assert ctx.validated_state.name == "Rerunning"

    async def test_retried_states_get_renamed(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RenameReruns]
        initial_state_type = states.StateType.SCHEDULED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        ctx.initial_state.name = "AwaitingRetry"

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 2
        run_settings.retries = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.RUNNING
        assert ctx.validated_state.name == "Retrying"

    async def test_no_rename_on_first_run(
        self,
        session,
        initialize_orchestration,
    ):
        retry_policy = [RenameReruns]
        initial_state_type = states.StateType.SCHEDULED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
        )

        orm_run = ctx.run
        run_settings = ctx.run_settings
        orm_run.run_count = 0
        run_settings.retries = 2

        async with contextlib.AsyncExitStack() as stack:
            for rule in retry_policy:
                ctx = await stack.enter_async_context(rule(ctx, *intended_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.RUNNING
        assert ctx.validated_state.name == "Running"


@pytest.mark.parametrize("run_type", ["task", "flow"])
class TestTransitionsFromTerminalStatesRule:
    @pytest.mark.parametrize(
        "intended_transition",
        [(terminal_state, StateType.CRASHED) for terminal_state in TERMINAL_STATES],
        ids=transition_names,
    )
    async def test_transitions_from_terminal_states_to_crashed_are_aborted(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
        )

        if run_type == "task":
            protection_rule = HandleTaskTerminalStateTransitions
        elif run_type == "flow":
            protection_rule = HandleFlowTerminalStateTransitions

        state_protection = protection_rule(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ABORT

    @pytest.mark.parametrize(
        "intended_transition",
        [(terminal_state, StateType.CANCELLING) for terminal_state in TERMINAL_STATES],
        ids=transition_names,
    )
    async def test_transitions_from_terminal_states_to_cancelling_are_aborted(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
        )

        if run_type == "task":
            protection_rule = HandleTaskTerminalStateTransitions
        elif run_type == "flow":
            protection_rule = HandleFlowTerminalStateTransitions

        state_protection = protection_rule(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ABORT

    @pytest.mark.parametrize(
        "intended_transition",
        [
            (StateType.COMPLETED, state)
            for state in ALL_ORCHESTRATION_STATES
            if state
            and state not in TERMINAL_STATES
            and state
            not in {
                StateType.CANCELLING,
                StateType.PAUSED,
            }
        ],
        ids=transition_names,
    )
    async def test_transitions_from_completed_to_non_final_states_allowed_without_persisted_result(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        if run_type == "flow" and intended_transition[1] == StateType.SCHEDULED:
            pytest.skip(
                "Flow runs cannot transition back to a SCHEDULED state without a"
                " deployment"
            )

        ctx = await initialize_orchestration(
            session, run_type, *intended_transition, initial_state_data=None
        )

        if run_type == "task":
            protection_rule = HandleTaskTerminalStateTransitions
        elif run_type == "flow":
            protection_rule = HandleFlowTerminalStateTransitions

        state_protection = protection_rule(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    @pytest.mark.parametrize(
        "intended_transition",
        [
            (StateType.COMPLETED, state)
            for state in ALL_ORCHESTRATION_STATES
            if state
            and state not in TERMINAL_STATES
            and state
            not in {
                StateType.CANCELLING,
                StateType.PAUSED,
            }
        ],
        ids=transition_names,
    )
    async def test_transitions_from_completed_to_non_final_states_rejected_with_persisted_result(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_data=ResultRecordMetadata.model_construct().model_dump(),
        )

        if run_type == "task":
            protection_rule = HandleTaskTerminalStateTransitions
        elif run_type == "flow":
            protection_rule = HandleFlowTerminalStateTransitions

        state_protection = protection_rule(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT, ctx.response_details

    @pytest.mark.parametrize(
        "intended_transition",
        [
            (initial_state, StateType.CRASHED)
            for initial_state in (
                None,
                StateType.SCHEDULED,
                StateType.PENDING,
                StateType.RUNNING,
                StateType.PAUSED,
                StateType.CANCELLING,
            )
        ],
        ids=transition_names,
    )
    async def test_does_not_block_transitions_from_non_terminal_states(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
        )

        if run_type == "task":
            protection_rule = HandleTaskTerminalStateTransitions
        elif run_type == "flow":
            protection_rule = HandleFlowTerminalStateTransitions

        state_protection = protection_rule(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT


@pytest.mark.parametrize("run_type", ["flow"])
class TestPreventResultDataLoss:
    """Prevent COMPLETED → COMPLETED transitions that would discard result data.

    See https://github.com/PrefectHQ/prefect/issues/21955
    """

    async def test_rejects_completed_to_completed_when_result_data_is_lost(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        intended_transition = (StateType.COMPLETED, StateType.COMPLETED)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_data=ResultRecordMetadata.model_construct().model_dump(),
        )

        rule = PreventResultDataLoss(ctx, *intended_transition)
        async with rule as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT

    async def test_allows_completed_to_completed_without_result_data(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        intended_transition = (StateType.COMPLETED, StateType.COMPLETED)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_data=None,
        )

        rule = PreventResultDataLoss(ctx, *intended_transition)
        async with rule as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_allows_completed_to_completed_with_unpersisted_initial(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        intended_transition = (StateType.COMPLETED, StateType.COMPLETED)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_data={"type": "unpersisted"},
        )

        rule = PreventResultDataLoss(ctx, *intended_transition)
        async with rule as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_handle_flow_terminal_also_rejects_data_loss(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        """HandleFlowTerminalStateTransitions also guards against data loss."""
        intended_transition = (StateType.COMPLETED, StateType.COMPLETED)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_data=ResultRecordMetadata.model_construct().model_dump(),
        )

        rule = HandleFlowTerminalStateTransitions(ctx, *intended_transition)
        async with rule as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT

    @pytest.mark.parametrize("scalar_data", [1, "hello", True, [1, 2, 3]])
    async def test_accepts_scalar_initial_data(
        self,
        session,
        run_type,
        initialize_orchestration,
        scalar_data: object,
    ):
        """Scalar/list initial data must not trigger AttributeError."""
        intended_transition = (StateType.COMPLETED, StateType.COMPLETED)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_data=scalar_data,
        )

        rule = PreventResultDataLoss(ctx, *intended_transition)
        async with rule as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    @pytest.mark.parametrize("scalar_data", [1, "hello", True, [1, 2, 3]])
    async def test_accepts_scalar_proposed_data_with_persisted_initial(
        self,
        session,
        run_type,
        initialize_orchestration,
        scalar_data: object,
    ):
        """Persisted initial + scalar proposed must not trigger AttributeError."""
        intended_transition = (StateType.COMPLETED, StateType.COMPLETED)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_data=ResultRecordMetadata.model_construct().model_dump(),
        )
        # Manually set scalar data on the proposed state
        assert ctx.proposed_state is not None
        ctx.proposed_state.data = scalar_data

        rule = PreventResultDataLoss(ctx, *intended_transition)
        async with rule as ctx:
            await ctx.validate_proposed_state()

        # Scalar proposed data is not persisted result metadata, so the
        # transition should be rejected to prevent data loss.
        assert ctx.response_status == SetStateStatus.REJECT

    @pytest.mark.parametrize("scalar_data", [1, "hello", True, [1, 2, 3]])
    async def test_handle_flow_terminal_accepts_scalar_initial_data(
        self,
        session,
        run_type,
        initialize_orchestration,
        scalar_data: object,
    ):
        """HandleFlowTerminalStateTransitions must not AttributeError on scalar data."""
        intended_transition = (StateType.COMPLETED, StateType.COMPLETED)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_data=scalar_data,
        )

        rule = HandleFlowTerminalStateTransitions(ctx, *intended_transition)
        async with rule as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT


@pytest.mark.parametrize("run_type", ["flow"])
class TestEnsureOnlyScheduledFlowMarkedLate:
    """Ensure that only scheduled flow runs are marked late"""

    @pytest.mark.parametrize(
        "intended_transition",
        [
            (StateType.RUNNING, StateType.SCHEDULED),
            (StateType.PENDING, StateType.SCHEDULED),
            (StateType.COMPLETED, StateType.SCHEDULED),
            (StateType.FAILED, StateType.SCHEDULED),
            (StateType.CANCELLING, StateType.SCHEDULED),
        ],
        ids=transition_names,
    )
    async def test_reject_marking_states_other_than_scheduled_as_late(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session, run_type, *intended_transition, proposed_state_name="Late"
        )

        state_protection = EnsureOnlyScheduledFlowsMarkedLate(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT

    @pytest.mark.parametrize(
        "intended_transition",
        [
            (StateType.SCHEDULED, StateType.SCHEDULED),
        ],
        ids=transition_names,
    )
    async def test_scheduled_to_late_transition_is_accepted(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            proposed_state_name="Late",
        )

        state_protection = EnsureOnlyScheduledFlowsMarkedLate(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    @pytest.mark.parametrize(
        "intended_transition",
        [
            (StateType.SCHEDULED, StateType.SCHEDULED),
        ],
        ids=transition_names,
    )
    async def test_reject_marking_already_late_flow_as_late(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_name="Late",
            proposed_state_name="Late",
        )

        state_protection = EnsureOnlyScheduledFlowsMarkedLate(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT


@pytest.mark.parametrize("run_type", ["flow"])
class TestPreventPendingTransitions:
    banned_states = [
        StateType.CANCELLING,
        StateType.CANCELLED,
        StateType.RUNNING,
        StateType.PENDING,
        StateType.COMPLETED,
    ]
    banned_transitions = [(type_, StateType.PENDING) for type_ in banned_states]
    # Keep the re-run cases: they guard against regressing
    # PrefectHQ/prefect#9447 and PrefectHQ/prefect#7116.
    allowed_transitions = [
        # initial state outside `FROM_STATES`
        (StateType.SCHEDULED, StateType.PENDING),
        (StateType.FAILED, StateType.PENDING),
        (StateType.CRASHED, StateType.PENDING),
        (StateType.PAUSED, StateType.PENDING),
        # infrastructure restart (PrefectHQ/prefect#7116)
        (StateType.RUNNING, StateType.RUNNING),
        # ad-hoc re-run
        (StateType.CANCELLING, StateType.RUNNING),
        (StateType.CANCELLED, StateType.RUNNING),
        # deployed re-run
        (StateType.PENDING, StateType.SCHEDULED),
        (StateType.RUNNING, StateType.SCHEDULED),
        (StateType.CANCELLING, StateType.SCHEDULED),
        (StateType.CANCELLED, StateType.SCHEDULED),
        # terminal target
        (StateType.RUNNING, StateType.COMPLETED),
    ]

    @pytest.mark.parametrize(
        "intended_transition", banned_transitions, ids=transition_names
    )
    async def test_banned_transitions_are_aborted(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
        )

        state_protection = PreventPendingTransitions(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ABORT

    @pytest.mark.parametrize(
        "intended_transition", allowed_transitions, ids=transition_names
    )
    async def test_all_other_transitions_are_accepted(
        self,
        session,
        run_type,
        initialize_orchestration,
        intended_transition,
    ):
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
        )

        state_protection = PreventPendingTransitions(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    @pytest.mark.parametrize(
        "initial_name,proposed_name",
        [
            ("Pending", "Submitting"),
            ("Submitting", "InfrastructurePending"),
            ("Pending", "InfrastructurePending"),
        ],
    )
    async def test_pending_to_pending_with_different_name_is_accepted(
        self,
        session,
        run_type,
        initialize_orchestration,
        initial_name,
        proposed_name,
    ):
        intended_transition = (StateType.PENDING, StateType.PENDING)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_name=initial_name,
            proposed_state_name=proposed_name,
        )

        state_protection = PreventPendingTransitions(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_pending_to_pending_with_same_name_is_aborted(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        intended_transition = (StateType.PENDING, StateType.PENDING)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_name="Pending",
            proposed_state_name="Pending",
        )

        state_protection = PreventPendingTransitions(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ABORT

    @pytest.mark.parametrize(
        "initial_name",
        ["Submitting", "InfrastructurePending"],
    )
    async def test_pending_back_to_pending_is_aborted(
        self,
        session,
        run_type,
        initialize_orchestration,
        initial_name,
    ):
        """A second worker re-proposing Pending after the run has already
        advanced to a named sub-state should still be blocked."""
        intended_transition = (StateType.PENDING, StateType.PENDING)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_name=initial_name,
            proposed_state_name="Pending",
        )

        state_protection = PreventPendingTransitions(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ABORT

    async def test_pending_name_change_preserves_state_details(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        lease_id = uuid4()
        scheduled_time = now("UTC")
        intended_transition = (StateType.PENDING, StateType.PENDING)
        ctx = await initialize_orchestration(
            session,
            run_type,
            *intended_transition,
            initial_state_name="Pending",
            proposed_state_name="Submitting",
        )

        # Set details on the initial state directly since they may not
        # round-trip through the DB in the test fixture.
        ctx.initial_state.state_details.deployment_concurrency_lease_id = lease_id
        ctx.initial_state.state_details.scheduled_time = scheduled_time

        state_protection = PreventPendingTransitions(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id == lease_id
        )
        assert ctx.proposed_state.state_details.scheduled_time == scheduled_time


@pytest.mark.parametrize("run_type", ["task"])
class TestTaskConcurrencyLimits:
    async def create_concurrency_limit(self, session, tag, limit):
        cl_create = actions.ConcurrencyLimitCreate(
            tag=tag,
            concurrency_limit=limit,
        ).model_dump(mode="json")

        cl_model = schemas.core.ConcurrencyLimit(**cl_create)

        await concurrency_limits.create_concurrency_limit(
            session=session, concurrency_limit=cl_model
        )

    async def delete_concurrency_limit(self, session, tag):
        await concurrency_limits.delete_concurrency_limit_by_tag(session, tag)

    async def count_concurrency_slots(self, session, tag):
        return len(
            (
                await concurrency_limits.read_concurrency_limit_by_tag(session, tag)
            ).active_slots
        )

    async def read_concurrency_slots(self, session, tag):
        return (
            await concurrency_limits.read_concurrency_limit_by_tag(session, tag)
        ).active_slots

    async def test_basic_concurrency_limiting(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        await self.create_concurrency_limit(session, "some tag", 1)
        concurrency_policy = [SecureTaskConcurrencySlots, ReleaseTaskConcurrencySlots]
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        completed_transition = (states.StateType.RUNNING, states.StateType.COMPLETED)

        # before any runs, no active concurrency slots are in use
        assert (await self.count_concurrency_slots(session, "some tag")) == 0

        task1_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["some tag"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(task1_running_ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        # a first task run against a concurrency limited tag will be accepted
        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT

        task2_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["some tag"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_running_ctx = await stack.enter_async_context(
                    rule(task2_running_ctx, *running_transition)
                )
            await task2_running_ctx.validate_proposed_state()

        # the first task hasn't completed, so the concurrently running second task is
        # told to wait
        assert task2_running_ctx.response_status == SetStateStatus.WAIT

        # the number of slots occupied by active runs is equal to the concurrency limit
        assert (await self.count_concurrency_slots(session, "some tag")) == 1

        task1_completed_ctx = await initialize_orchestration(
            session,
            "task",
            *completed_transition,
            run_override=task1_running_ctx.run,
            run_tags=["some tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_completed_ctx = await stack.enter_async_context(
                    rule(task1_completed_ctx, *completed_transition)
                )
            await task1_completed_ctx.validate_proposed_state()

        # the first task run will transition into a completed state, yielding a
        # concurrency slot
        assert task1_completed_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "some tag")) == 0

        # the second task tries to run again, this time the transition will be accepted
        # now that a concurrency slot has been freed
        task2_run_retry_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_override=task2_running_ctx.run,
            run_tags=["some tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_run_retry_ctx = await stack.enter_async_context(
                    rule(task2_run_retry_ctx, *running_transition)
                )
            await task2_run_retry_ctx.validate_proposed_state()

        assert task2_run_retry_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "some tag")) == 1

    async def test_concurrency_limit_cancelling_transition(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        await self.create_concurrency_limit(session, "some tag", 1)
        concurrency_policy = [SecureTaskConcurrencySlots, ReleaseTaskConcurrencySlots]
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        cancelling_transition = (states.StateType.RUNNING, states.StateType.CANCELLING)
        cancelled_transition = (states.StateType.CANCELLING, states.StateType.CANCELLED)

        # before any runs, no active concurrency slots are in use
        assert (await self.count_concurrency_slots(session, "some tag")) == 0

        task1_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["some tag"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(task1_running_ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        # a first task run against a concurrency limited tag will be accepted
        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT

        task2_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["some tag"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_running_ctx = await stack.enter_async_context(
                    rule(task2_running_ctx, *running_transition)
                )
            await task2_running_ctx.validate_proposed_state()

        # the first task hasn't completed, so the concurrently running second task is
        # told to wait
        assert task2_running_ctx.response_status == SetStateStatus.WAIT

        # the number of slots occupied by active runs is equal to the concurrency limit
        assert (await self.count_concurrency_slots(session, "some tag")) == 1

        task1_cancelling_ctx = await initialize_orchestration(
            session,
            "task",
            *cancelling_transition,
            run_override=task1_running_ctx.run,
            run_tags=["some tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_cancelling_ctx = await stack.enter_async_context(
                    rule(task1_cancelling_ctx, *cancelling_transition)
                )
            await task1_cancelling_ctx.validate_proposed_state()

        # the first task run will transition into a cancelling state, but
        # maintain a hold on the concurrency slot
        assert task1_cancelling_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "some tag")) == 1

        task1_cancelled_ctx = await initialize_orchestration(
            session,
            "task",
            *cancelled_transition,
            run_override=task1_running_ctx.run,
            run_tags=["some tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_cancelled_ctx = await stack.enter_async_context(
                    rule(task1_cancelled_ctx, *cancelled_transition)
                )
            await task1_cancelled_ctx.validate_proposed_state()

        # the first task run will transition into a cancelled state, yielding a
        # concurrency slot
        assert task1_cancelled_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "some tag")) == 0

        # the second task tries to run again, this time the transition will be accepted
        # now that a concurrency slot has been freed
        task2_run_retry_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_override=task2_running_ctx.run,
            run_tags=["some tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_run_retry_ctx = await stack.enter_async_context(
                    rule(task2_run_retry_ctx, *running_transition)
                )
            await task2_run_retry_ctx.validate_proposed_state()

        assert task2_run_retry_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "some tag")) == 1

    async def test_concurrency_limiting_aborts_transitions_with_zero_limit(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        # concurrency limits of 0 will deadlock without a short-circuit
        await self.create_concurrency_limit(session, "the worst limit", 0)
        concurrency_policy = [SecureTaskConcurrencySlots, ReleaseTaskConcurrencySlots]
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["the worst limit"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        # instead of a WAIT response, Prefect should direct the client to ABORT
        assert ctx.response_status == SetStateStatus.ABORT

    async def test_returning_concurrency_slots_on_fizzle(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        class StateMutatingRule(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                mutated_state = proposed_state.model_copy()
                mutated_state.type = random.choice(
                    list(
                        set(states.StateType)
                        - {initial_state.type, proposed_state.type}
                    )
                )
                await self.reject_transition(
                    mutated_state, reason="gotta fizzle some rules, for fun"
                )

            async def after_transition(self, initial_state, validated_state, context):
                pass

            async def cleanup(self, initial_state, validated_state, context):
                pass

        await self.create_concurrency_limit(session, "a nice little limit", 1)

        concurrency_policy = [
            SecureTaskConcurrencySlots,
            ReleaseTaskConcurrencySlots,
            StateMutatingRule,
        ]

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["a nice little limit"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert (await self.count_concurrency_slots(session, "a nice little limit")) == 0

    async def test_one_run_wont_consume_multiple_slots(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        await self.create_concurrency_limit(session, "a generous limit", 10)

        concurrency_policy = [
            SecureTaskConcurrencySlots,
            ReleaseTaskConcurrencySlots,
        ]

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["a generous limit"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                ctx = await stack.enter_async_context(rule(ctx, *running_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "a generous limit")) == 1

        duplicate_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_override=ctx.run,
            run_tags=["a generous limit"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                duplicate_ctx = await stack.enter_async_context(
                    rule(duplicate_ctx, *running_transition)
                )
            await duplicate_ctx.validate_proposed_state()

        # we might want to protect against a identical transitions from the same run
        # from being accepted, but this orchestration rule is the wrong place to do it
        assert duplicate_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "a generous limit")) == 1

    async def test_task_restart_does_not_consume_multiple_slots(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        await self.create_concurrency_limit(session, "a generous limit", 10)

        concurrency_policy = [
            SecureTaskConcurrencySlots,
        ]
        # we should have no consumed slots yet
        assert (await self.count_concurrency_slots(session, "a generous limit")) == 0

        start_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session, "task", *start_transition, run_tags=["a generous limit"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                ctx = await stack.enter_async_context(rule(ctx, *start_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

        # PENDING -> RUNNING should consume a slot
        assert (await self.count_concurrency_slots(session, "a generous limit")) == 1

        running_transition = (states.StateType.RUNNING, states.StateType.RUNNING)
        restart_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_override=ctx.run,
            run_tags=["a generous limit"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                restart_ctx = await stack.enter_async_context(
                    rule(restart_ctx, *running_transition)
                )
            await restart_ctx.validate_proposed_state()

        # RUNNING -> RUNNING should not consume another slot
        assert restart_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "a generous limit")) == 1

    async def test_concurrency_race_condition_new_tags_arent_double_counted(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        await self.create_concurrency_limit(session, "primary tag", 2)

        concurrency_policy = [SecureTaskConcurrencySlots, ReleaseTaskConcurrencySlots]
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        completed_transition = (states.StateType.RUNNING, states.StateType.COMPLETED)

        task1_running_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_tags=["primary tag", "secondary tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(task1_running_ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT

        await self.create_concurrency_limit(session, "secondary tag", 1)

        # the concurrency limit on "secondary tag" was created after the first task
        # started running, so no runs against the second limit were counted
        assert (await self.count_concurrency_slots(session, "primary tag")) == 1
        assert (await self.count_concurrency_slots(session, "secondary tag")) == 0

        task2_running_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_tags=["primary tag", "secondary tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_running_ctx = await stack.enter_async_context(
                    rule(task2_running_ctx, *running_transition)
                )
            await task2_running_ctx.validate_proposed_state()

        assert task2_running_ctx.response_status == SetStateStatus.ACCEPT

        # both concurrency limits have an active slot consumed by the second task
        assert (await self.count_concurrency_slots(session, "primary tag")) == 2
        assert (await self.count_concurrency_slots(session, "secondary tag")) == 1

        task1_completed_ctx = await initialize_orchestration(
            session,
            "task",
            *completed_transition,
            run_override=task1_running_ctx.run,
            run_tags=["primary tag", "secondary tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_completed_ctx = await stack.enter_async_context(
                    rule(task1_completed_ctx, *completed_transition)
                )
            await task1_completed_ctx.validate_proposed_state()

        # the first task completes, but despite having tags associated with both
        # concurrency limits, it only releases a concurrency slot from the first tag as
        # the task entered a running state before the second limit was created
        assert task1_completed_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "primary tag")) == 1
        assert (await self.count_concurrency_slots(session, "secondary tag")) == 1

        task2_completed_ctx = await initialize_orchestration(
            session,
            "task",
            *completed_transition,
            run_override=task2_running_ctx.run,
            run_tags=["primary tag", "secondary tag"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_completed_ctx = await stack.enter_async_context(
                    rule(task2_completed_ctx, *completed_transition)
                )
            await task2_completed_ctx.validate_proposed_state()

        # after the second task completes, all concurrency slots are released
        assert task2_completed_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "primary tag")) == 0
        assert (await self.count_concurrency_slots(session, "secondary tag")) == 0

    async def test_concurrency_race_condition_deleted_tags_dont_impact_execution(
        self, session, run_type, initialize_orchestration
    ):
        await self.create_concurrency_limit(session, "big limit", 2)
        await self.create_concurrency_limit(session, "small limit", 1)

        concurrency_policy = [SecureTaskConcurrencySlots, ReleaseTaskConcurrencySlots]
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        task1_running_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_tags=["big limit", "small limit"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(task1_running_ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "small limit")) == 1

        task2_running_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_tags=["big limit", "small limit"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_running_ctx = await stack.enter_async_context(
                    rule(task2_running_ctx, *running_transition)
                )
            await task2_running_ctx.validate_proposed_state()

        # the small limit was hit, preventing the transition
        assert task2_running_ctx.response_status == SetStateStatus.WAIT

        # removing the small limit should allow runs again
        await self.delete_concurrency_limit(session, "small limit")

        task3_running_ctx = await initialize_orchestration(
            session,
            "task",
            *running_transition,
            run_tags=["big limit", "small limit"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task3_running_ctx = await stack.enter_async_context(
                    rule(task3_running_ctx, *running_transition)
                )
            await task3_running_ctx.validate_proposed_state()

        assert task3_running_ctx.response_status == SetStateStatus.ACCEPT

    async def test_concurrency_race_condition_limit_increases_dont_impact_execution(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        await self.create_concurrency_limit(session, "changing limit", 1)

        concurrency_policy = [SecureTaskConcurrencySlots, ReleaseTaskConcurrencySlots]
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        task1_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["changing limit"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(task1_running_ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT

        await self.create_concurrency_limit(session, "changing limit", 2)

        task2_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["changing limit"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_running_ctx = await stack.enter_async_context(
                    rule(task2_running_ctx, *running_transition)
                )
            await task2_running_ctx.validate_proposed_state()

        assert task2_running_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "changing limit")) == 2

    async def test_concurrency_race_condition_limit_decreases_impact_new_runs(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        await self.create_concurrency_limit(session, "shrinking limit", 2)

        concurrency_policy = [SecureTaskConcurrencySlots, ReleaseTaskConcurrencySlots]
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        task1_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["shrinking limit"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(task1_running_ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT

        # lowering the limit to 1 will prevent any more runs from being submitted
        await self.create_concurrency_limit(session, "shrinking limit", 1)

        task2_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["shrinking limit"]
        )
        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task2_running_ctx = await stack.enter_async_context(
                    rule(task2_running_ctx, *running_transition)
                )
            await task2_running_ctx.validate_proposed_state()

        assert task2_running_ctx.response_status == SetStateStatus.WAIT
        assert (await self.count_concurrency_slots(session, "shrinking limit")) == 1

    async def test_concurrency_race_condition_limit_decreases_dont_impact_existing_runs(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        await self.create_concurrency_limit(session, "shrinking limit", 2)

        concurrency_policy = [SecureTaskConcurrencySlots, ReleaseTaskConcurrencySlots]

        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        completed_transition = (states.StateType.RUNNING, states.StateType.COMPLETED)

        task1_running_ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["shrinking limit"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(task1_running_ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT

        # even if the limit is lowered to 0, the existing run can complete
        await self.create_concurrency_limit(session, "shrinking limit", 0)
        assert (await self.count_concurrency_slots(session, "shrinking limit")) == 1

        task1_completed_ctx = await initialize_orchestration(
            session,
            "task",
            *completed_transition,
            run_override=task1_running_ctx.run,
            run_tags=["shrinking limit"],
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                task1_completed_ctx = await stack.enter_async_context(
                    rule(task1_completed_ctx, *completed_transition)
                )
            await task1_completed_ctx.validate_proposed_state()

        # the concurrency slot is released as expected
        assert task1_completed_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "shrinking limit")) == 0

    async def test_returning_concurrency_slots_when_transitioning_out_of_running_even_on_fizzle(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        """Make sure that we return the concurrency slot when even on a fizzle as long as we transition
        out of running, with ReleaseTaskConcurrencySlots listed first in priority.
        """

        class StateMutatingRule(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                mutated_state = proposed_state.model_copy()
                mutated_state.type = random.choice(
                    list(
                        set(states.StateType)
                        - {
                            initial_state.type,
                            proposed_state.type,
                            states.StateType.RUNNING,
                            states.StateType.CANCELLING,
                        }
                    )
                )
                await self.reject_transition(
                    mutated_state, reason="gotta fizzle some rules, for fun"
                )

            async def after_transition(self, initial_state, validated_state, context):
                pass

            async def cleanup(self, initial_state, validated_state, context):
                pass

        accept_concurrency_policy = [
            SecureTaskConcurrencySlots,
            ReleaseTaskConcurrencySlots,
        ]

        reject_concurrency_policy = [
            ReleaseTaskConcurrencySlots,
            SecureTaskConcurrencySlots,
            StateMutatingRule,
        ]

        await self.create_concurrency_limit(session, "small", 1)

        # Fill the concurrency slot by transitioning into a running state
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["small"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in accept_concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "small")) == 1

        # Make sure that the concurrency slot is released even though the transition was
        # rejected, because the task was still moved out of a RUNNING state
        pending_transition = (states.StateType.RUNNING, states.StateType.PENDING)

        task1_pending_ctx = await initialize_orchestration(
            session,
            "task",
            *pending_transition,
            run_override=task1_running_ctx.run,
            run_tags=["small"],
        )
        async with contextlib.AsyncExitStack() as stack:
            for rule in reject_concurrency_policy:
                task1_pending_ctx = await stack.enter_async_context(
                    rule(task1_pending_ctx, *pending_transition)
                )
            await task1_pending_ctx.validate_proposed_state()

        assert task1_pending_ctx.response_status == SetStateStatus.REJECT
        assert task1_pending_ctx.validated_state.type != states.StateType.RUNNING
        assert (await self.count_concurrency_slots(session, "small")) == 0

    async def test_returning_concurrency_slots_when_transitioning_out_of_running_even_on_invalidation(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        """Make sure that we return the concurrency slot when even on a fizzle as long as we transition
        out of running, with ReleaseTaskConcurrencySlots listed last in priority.
        """

        class StateMutatingRule(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                mutated_state = proposed_state.model_copy()
                mutated_state.type = random.choice(
                    list(
                        set(states.StateType)
                        - {
                            initial_state.type,
                            proposed_state.type,
                            states.StateType.CANCELLING,
                        }
                    )
                )
                await self.reject_transition(
                    mutated_state, reason="gotta fizzle some rules, for fun"
                )

            async def after_transition(self, initial_state, validated_state, context):
                pass

            async def cleanup(self, initial_state, validated_state, context):
                pass

        accept_concurrency_policy = [
            SecureTaskConcurrencySlots,
            ReleaseTaskConcurrencySlots,
        ]

        reject_concurrency_policy = [
            StateMutatingRule,
            SecureTaskConcurrencySlots,
            ReleaseTaskConcurrencySlots,
        ]

        await self.create_concurrency_limit(session, "small", 1)

        # Fill the concurrency slot by transitioning into a running state
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["small"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in accept_concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "small")) == 1

        # Make sure that the concurrency slot is released even though the transition was
        # rejected, because the task was still moved out of a RUNNING state
        pending_transition = (states.StateType.RUNNING, states.StateType.PENDING)

        task1_pending_ctx = await initialize_orchestration(
            session,
            "task",
            *pending_transition,
            run_override=task1_running_ctx.run,
            run_tags=["small"],
        )
        async with contextlib.AsyncExitStack() as stack:
            for rule in reject_concurrency_policy:
                task1_pending_ctx = await stack.enter_async_context(
                    rule(task1_pending_ctx, *pending_transition)
                )
            await task1_pending_ctx.validate_proposed_state()

        assert task1_pending_ctx.response_status == SetStateStatus.REJECT
        assert task1_pending_ctx.validated_state.type != states.StateType.RUNNING
        assert (await self.count_concurrency_slots(session, "small")) == 0

    async def test_releasing_concurrency_slots_does_not_happen_if_nullified_with_release_first(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        """Make sure that concurrency slots are not released if the transition is nullified,
        with ReleaseTaskConcurrencySlots listed first in priority
        """

        class NullifiedTransition(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                await self.abort_transition(reason="For testing purposes")

            async def after_transition(self, initial_state, validated_state, context):
                pass

            async def cleanup(self, initial_state, validated_state, context):
                pass

        accept_concurrency_policy = [
            SecureTaskConcurrencySlots,
            ReleaseTaskConcurrencySlots,
        ]

        abort_concurrency_policy = [
            ReleaseTaskConcurrencySlots,
            SecureTaskConcurrencySlots,
            NullifiedTransition,
        ]

        await self.create_concurrency_limit(session, "small", 1)

        # Fill the concurrency slot by transitioning into a running state
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["small"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in accept_concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "small")) == 1

        # Make sure that the concurrency slot is not released because the transition
        # was aborted
        pending_transition = (states.StateType.RUNNING, states.StateType.PENDING)

        task1_pending_ctx = await initialize_orchestration(
            session,
            "task",
            *pending_transition,
            run_override=task1_running_ctx.run,
            run_tags=["small"],
        )

        async with contextlib.AsyncExitStack() as stack:  # Here
            for rule in abort_concurrency_policy:
                task1_pending_ctx = await stack.enter_async_context(
                    rule(task1_pending_ctx, *pending_transition)
                )
            await task1_pending_ctx.validate_proposed_state()

        assert task1_pending_ctx.response_status == SetStateStatus.ABORT
        assert (await self.count_concurrency_slots(session, "small")) == 1

    async def test_releasing_concurrency_slots_does_not_happen_if_nullified_with_release_last(
        self,
        session,
        run_type,
        initialize_orchestration,
    ):
        """Make sure that concurrency slots are not released if the transition is nullified,
        with ReleaseTaskConcurrencySlots listed last in priority
        """

        class NullifiedTransition(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                await self.abort_transition(reason="For testing purposes")

            async def after_transition(self, initial_state, validated_state, context):
                pass

            async def cleanup(self, initial_state, validated_state, context):
                pass

        accept_concurrency_policy = [
            SecureTaskConcurrencySlots,
            ReleaseTaskConcurrencySlots,
        ]

        abort_concurrency_policy = [
            NullifiedTransition,
            SecureTaskConcurrencySlots,
            ReleaseTaskConcurrencySlots,
        ]

        await self.create_concurrency_limit(session, "small", 1)

        # Fill the concurrency slot by transitioning into a running state
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        ctx = await initialize_orchestration(
            session, "task", *running_transition, run_tags=["small"]
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in accept_concurrency_policy:
                task1_running_ctx = await stack.enter_async_context(
                    rule(ctx, *running_transition)
                )
            await task1_running_ctx.validate_proposed_state()

        assert task1_running_ctx.response_status == SetStateStatus.ACCEPT
        assert (await self.count_concurrency_slots(session, "small")) == 1

        # Make sure that the concurrency slot is not released because the transition
        # was aborted
        pending_transition = (states.StateType.RUNNING, states.StateType.PENDING)

        task1_pending_ctx = await initialize_orchestration(
            session,
            "task",
            *pending_transition,
            run_override=task1_running_ctx.run,
            run_tags=["small"],
        )

        async with contextlib.AsyncExitStack() as stack:  # Here
            for rule in abort_concurrency_policy:
                task1_pending_ctx = await stack.enter_async_context(
                    rule(task1_pending_ctx, *pending_transition)
                )
            await task1_pending_ctx.validate_proposed_state()

        assert task1_pending_ctx.response_status == SetStateStatus.ABORT
        assert (await self.count_concurrency_slots(session, "small")) == 1


class TestPausingFlows:
    async def test_can_not_nonblocking_pause_subflows(
        self,
        session: AsyncSession,
        initialize_orchestration,
        task_run: orm.TaskRun,
    ):
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.proposed_state.state_details = states.StateDetails(pause_reschedule=True)
        ctx.run.parent_task_run_id = task_run.id

        state_protection = HandlePausingFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ABORT

    async def test_can_not_nonblocking_pause_flows_with_deployments_with_reschedule_flag(
        self,
        session,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.proposed_state.state_details = states.StateDetails(pause_reschedule=True)

        state_protection = HandlePausingFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ABORT

    async def test_can_nonblocking_pause_flows_with_deployments_with_reschedule_flag(
        self,
        session,
        initialize_orchestration,
        deployment,
    ):
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.proposed_state.state_details = states.StateDetails(pause_reschedule=True)
        ctx.run.deployment_id = deployment.id

        state_protection = HandlePausingFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_updates_pause_key_tracker(
        self,
        session,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.proposed_state = states.Paused(pause_key="hello", timeout_seconds=1000)

        async with HandlePausingFlows(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert "hello" in ctx.run.empirical_policy.pause_keys

    async def test_clears_stale_run_input_for_accepted_pause(
        self,
        session,
        initialize_orchestration,
    ):
        """If a pause key is accepted again (e.g. on a new attempt after a
        reschedule), input stored under its keyset by an earlier attempt must be
        removed so it can be saved again and isn't reused."""
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        keyset = {
            "description": "paused-1-description",
            "response": "paused-1-response",
            "schema": "paused-1-schema",
        }
        for key in [*keyset.values(), "unrelated"]:
            await flow_run_input.create_flow_run_input(
                session=session,
                flow_run_input=schemas.core.FlowRunInput(
                    flow_run_id=ctx.run.id, key=key, value='"stale"'
                ),
            )
        ctx.proposed_state = states.Paused(pause_key="1", timeout_seconds=1000)
        ctx.proposed_state.state_details.run_input_keyset = keyset

        async with HandlePausingFlows(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        for key in keyset.values():
            assert (
                await flow_run_input.read_flow_run_input(
                    session=session, flow_run_id=ctx.run.id, key=key
                )
                is None
            )
        assert await flow_run_input.read_flow_run_input(
            session=session, flow_run_id=ctx.run.id, key="unrelated"
        )

    async def test_defaults_pause_key_to_random_uuid(
        self,
        session,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.proposed_state = states.Paused(pause_key="hello", timeout_seconds=1000)

        assert len(ctx.run.empirical_policy.pause_keys) == 0

        async with HandlePausingFlows(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert len(ctx.run.empirical_policy.pause_keys) == 1

    async def test_does_not_permit_repeat_pauses(
        self,
        session,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.RUNNING
        proposed_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.proposed_state = states.Paused(pause_key="hello", timeout_seconds=1000)

        async with HandlePausingFlows(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

        ctx2 = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            run_override=ctx.run,
        )
        ctx2.proposed_state = states.Paused(pause_key="hello", timeout_seconds=1000)

        async with HandlePausingFlows(ctx2, *intended_transition) as ctx2:
            await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.REJECT
        assert ctx2.validated_state.type == states.StateType.RUNNING

    @pytest.mark.parametrize("initial_state_type", ALL_ORCHESTRATION_STATES)
    async def test_can_only_pause_running_flows(
        self,
        session,
        initial_state_type,
        initialize_orchestration,
        deployment,
    ):
        proposed_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.run.deployment_id = deployment.id

        state_protection = HandlePausingFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        if ctx.initial_state is None:
            assert ctx.response_status == SetStateStatus.ABORT
        elif ctx.initial_state.is_running():
            assert ctx.response_status == SetStateStatus.ACCEPT
        else:
            assert ctx.response_status == SetStateStatus.REJECT
            assert ctx.validated_state_type == initial_state_type


class TestResumingFlows:
    async def test_cannot_leave_nonblocking_pausing_state_without_a_deployment(
        self,
        session,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.PAUSED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        five_minutes_from_now = now("UTC") + timedelta(minutes=5)
        ctx.initial_state.state_details = states.StateDetails(
            pause_timeout=five_minutes_from_now, pause_reschedule=True
        )

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.PAUSED

    async def test_can_leave_blocking_pausing_state_without_a_deployment(
        self,
        session,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.PAUSED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        five_minutes_from_now = now("UTC") + timedelta(minutes=5)
        ctx.initial_state.state_details = states.StateDetails(
            pause_timeout=five_minutes_from_now
        )

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    @pytest.mark.parametrize("proposed_state_type", list(states.StateType))
    async def test_transitions_out_of_pausing_states_are_restricted(
        self,
        session,
        proposed_state_type,
        deployment,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.PAUSED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.run.deployment_id = deployment.id

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        permitted_resuming_states = [
            states.StateType.RUNNING,
            states.StateType.COMPLETED,
            states.StateType.SCHEDULED,
            states.StateType.FAILED,
            states.StateType.CRASHED,
            states.StateType.CANCELLED,
            states.StateType.CANCELLING,
        ]

        if proposed_state_type in permitted_resuming_states:
            assert ctx.response_status == SetStateStatus.ACCEPT
        else:
            assert ctx.response_status == SetStateStatus.REJECT
            assert ctx.validated_state_type == initial_state_type

    async def test_cannot_leave_pausing_state_if_pause_has_timed_out(
        self,
        session,
        deployment,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.PAUSED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.run.deployment_id = deployment.id
        five_minutes_ago = now("UTC") - timedelta(minutes=5)
        ctx.initial_state.state_details = states.StateDetails(
            pause_timeout=five_minutes_ago
        )

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state.type == states.StateType.FAILED

    async def test_allows_leaving_pausing_state(
        self,
        session,
        deployment,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.PAUSED
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        ctx.run.deployment_id = deployment.id
        the_future = now("UTC") + timedelta(minutes=5)
        ctx.initial_state.state_details = states.StateDetails(pause_timeout=the_future)

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_allows_cancelling_a_paused_flow_run_after_pause_has_timed_out(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
    ):
        """A blocking pause keeps the flow process alive even after its
        deadline passes, so an explicit cancel must still reach Cancelling
        rather than being rewritten to Failed."""
        initial_state_type = states.StateType.PAUSED
        proposed_state_type = states.StateType.CANCELLING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        five_minutes_ago = now("UTC") - timedelta(minutes=5)
        ctx.initial_state.state_details = states.StateDetails(
            pause_timeout=five_minutes_ago
        )

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.CANCELLING

    async def test_marks_flow_run_as_resuming_upon_leaving_paused_state(
        self,
        session,
        deployment,
        initialize_orchestration,
    ):
        initial_state_type = states.StateType.PAUSED
        proposed_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            proposed_state_name="Resuming",
        )
        ctx.run.deployment_id = deployment.id
        the_future = now("UTC") + timedelta(minutes=5)
        ctx.initial_state.state_details = states.StateDetails(
            pause_timeout=the_future, pause_reschedule=True
        )

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.empirical_policy.resuming

    async def test_does_not_mark_flow_run_as_resuming_when_blocking_pause_resumes(
        self,
        session,
        initialize_orchestration,
    ):
        # The resumed run is already running; a resuming indicator left on it
        # would make its next attempt skip the run count increment.
        intended_transition = (states.StateType.PAUSED, states.StateType.RUNNING)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )
        the_future = now("UTC") + timedelta(minutes=5)
        ctx.initial_state.state_details = states.StateDetails(pause_timeout=the_future)

        async with HandleResumingPausedFlows(ctx, *intended_transition) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert not ctx.run.empirical_policy.resuming

    async def test_resets_pause_metadata_when_blocking_pause_is_rescheduled(
        self,
        session: AsyncSession,
        deployment: orm.Deployment,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
    ):
        """A blocking pause resumes in-process, so moving to a scheduled state
        means the run restarts from the top (e.g. after SIGTERM). Pauses must
        fire again on the new attempt."""
        initial_state_type = states.StateType.PAUSED
        proposed_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            deployment_id=deployment.id,
            initial_details={
                "pause_key": "2",
                "pause_timeout": now("UTC") + timedelta(minutes=5),
            },
            proposed_state_name="AwaitingRetry",
        )
        ctx.run.empirical_policy.pause_keys = {"1", "2"}

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.empirical_policy.pause_keys == set()
        assert not ctx.run.empirical_policy.resuming
        assert ctx.run.empirical_policy.retry_type == "reschedule"

    async def test_preserves_pause_keys_when_resuming_reschedule_style_pause(
        self,
        session: AsyncSession,
        deployment: orm.Deployment,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
    ):
        """Reschedule-style pauses (e.g. suspends) resume by rerunning the flow
        from the top and rely on stored keys to skip pauses that already fired."""
        initial_state_type = states.StateType.PAUSED
        proposed_state_type = states.StateType.SCHEDULED
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            deployment_id=deployment.id,
            initial_details={
                "pause_key": "1",
                "pause_reschedule": True,
                "pause_timeout": now("UTC") + timedelta(minutes=5),
            },
            proposed_state_name="Resuming",
        )
        ctx.run.empirical_policy.pause_keys = {"1"}

        state_protection = HandleResumingPausedFlows(ctx, *intended_transition)

        async with state_protection as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.run.empirical_policy.pause_keys == {"1"}
        assert ctx.run.empirical_policy.resuming


class TestPreventRunningTasksFromStoppedFlows:
    async def test_allows_task_runs_to_run(self, session, initialize_orchestration):
        initial_state_type = states.StateType.PENDING
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_flow_run_state_type=states.StateType.RUNNING,
        )

        run_preventer = PreventRunningTasksFromStoppedFlows(ctx, *intended_transition)

        async with run_preventer as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state.is_running()

    @pytest.mark.parametrize(
        "initial_flow_run_state_type",
        sorted(list(set(states.StateType) - {states.StateType.RUNNING})),
    )
    async def test_prevents_tasks_From_running(
        self, session, initial_flow_run_state_type, initialize_orchestration
    ):
        initial_state_type = states.StateType.PENDING
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_flow_run_state_type=initial_flow_run_state_type,
        )

        run_preventer = PreventRunningTasksFromStoppedFlows(ctx, *intended_transition)

        async with run_preventer as ctx:
            await ctx.validate_proposed_state()

        if initial_flow_run_state_type == states.StateType.PAUSED:
            assert ctx.response_status == SetStateStatus.REJECT
            assert ctx.validated_state.is_paused()
        else:
            assert ctx.response_status == SetStateStatus.ABORT
            assert ctx.validated_state.is_pending()

    async def test_does_not_reuse_state_pk_from_paused_flow_run(
        self, session, initialize_orchestration
    ):
        """
        A regression test: fix a bug in version 2.14.10 where we inadvertently
        reused the state ID from the flow run's paused state for task runs when
        we paused them, leading to PK conflicts in some cases.
        """
        initial_state_type = states.StateType.PENDING
        proposed_state_type = states.StateType.RUNNING
        intended_transition = (initial_state_type, proposed_state_type)
        pause_timeout = now("UTC") + timedelta(minutes=5)
        ctx = await initialize_orchestration(
            session,
            "task",
            *intended_transition,
            initial_flow_run_state_type=states.StateType.PAUSED,
            initial_flow_run_state_details={
                "pause_timeout": pause_timeout,
                "pause_reschedule": True,
            },
        )

        flow_run = await flow_runs.read_flow_run(session, ctx.run.flow_run_id)
        run_preventer = PreventRunningTasksFromStoppedFlows(ctx, *intended_transition)

        async with run_preventer as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state.is_paused()
        assert flow_run.state.type == states.StateType.PAUSED
        assert ctx.validated_state.id != flow_run.state.id

        # Check that other values carried over from the state data
        assert ctx.validated_state.state_details.pause_timeout == pause_timeout
        assert ctx.validated_state.state_details.pause_reschedule is True


class TestHandleCancellingStateTransitions:
    @pytest.mark.parametrize(
        "proposed_state_type",
        sorted(
            list(set(ALL_ORCHESTRATION_STATES) - {states.StateType.CANCELLED, None})
        ),
    )
    async def test_rejects_cancelling_to_anything_but_cancelled(
        self,
        session,
        initialize_orchestration,
        proposed_state_type,
    ):
        initial_state_type = states.StateType.CANCELLING
        intended_transition = (initial_state_type, proposed_state_type)

        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )

        async with EnforceCancellingToCancelledTransition(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.CANCELLING

    @pytest.mark.parametrize(
        "proposed_state_type",
        sorted(
            list(set(ALL_ORCHESTRATION_STATES) - {states.StateType.CANCELLED, None})
        ),
    )
    async def test_does_not_block_cancelled_to_other_states(
        self,
        session,
        initialize_orchestration,
        proposed_state_type,
    ):
        """
        The EnforceCancellingToCancelledTransition rule should only apply to
        CANCELLING states, not CANCELLED states. CANCELLED flows should be
        allowed to transition to other states (e.g., for retry functionality).

        This is a regression test for https://github.com/PrefectHQ/prefect/issues/20271
        """
        initial_state_type = states.StateType.CANCELLED
        intended_transition = (initial_state_type, proposed_state_type)

        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )

        async with EnforceCancellingToCancelledTransition(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        # The rule should NOT reject transitions from CANCELLED state
        # because this rule is specifically for CANCELLING -> CANCELLED enforcement
        assert ctx.response_status != SetStateStatus.REJECT


class TestBypassCancellingFlowRunsWithNoInfra:
    async def test_rejects_cancelling_scheduled_flow_and_sets_to_cancelled(
        self,
        session,
        initialize_orchestration,
    ):
        """Scheduled flows should skip the cancelling state and be set immediately to cancelled
        because they don't have infra to shut down.
        """

        intended_transition = (states.StateType.SCHEDULED, states.StateType.CANCELLING)

        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )

        async with BypassCancellingFlowRunsWithNoInfra(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.CANCELLED

    async def test_rejects_cancelling_suspended_flow_and_sets_to_cancelled(
        self,
        session,
        initialize_orchestration,
    ):
        """Suspended flows should skip the cancelling state and be set immediately to cancelled
        because they don't have infra to shut down.
        """

        intended_transition = (states.StateType.PAUSED, states.StateType.CANCELLING)

        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            initial_details={"pause_reschedule": True},
        )

        async with BypassCancellingFlowRunsWithNoInfra(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.CANCELLED

    async def test_rejects_cancelling_resuming_flow_and_sets_to_cancelled(
        self,
        session,
        initialize_orchestration,
    ):
        """Suspended flows should skip the cancelling state and be set immediately to cancelled
        because they don't have infra to shut down.
        """

        intended_transition = (states.StateType.SCHEDULED, states.StateType.CANCELLING)

        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            initial_state_name="Resuming",
        )

        # Resuming flows have infra pids
        ctx.run.infrastructure_pid = "my-pid-42"

        async with BypassCancellingFlowRunsWithNoInfra(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.CANCELLED

    async def test_accepts_cancelling_flow_run_with_pid(
        self,
        session,
        initialize_orchestration,
    ):
        """Flow runs awaiting retry should still go into a cancelling state as they have an associated pid, even though they
        are technically "Scheduled".
        """
        intended_transition = (states.StateType.SCHEDULED, states.StateType.CANCELLING)

        # Make sure that the transition is rejected with the PID
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )

        async with BypassCancellingFlowRunsWithNoInfra(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT
        assert ctx.validated_state_type == states.StateType.CANCELLED

        # Check that providing the run a PID will allow the transition to continue
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )

        ctx.run.infrastructure_pid = "my-pid-42"

        async with BypassCancellingFlowRunsWithNoInfra(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.CANCELLING

    async def test_accepts_cancelling_paused_flow_run_with_no_reschedule(
        self,
        session,
        initialize_orchestration,
    ):
        """Flow runs awaiting retry should still go into a cancelling state as they have an associated pid, even though they
        are technically "Scheduled".
        """
        intended_transition = (states.StateType.PAUSED, states.StateType.CANCELLING)

        # Check that leaving pause_reschedule as False will allow the transition to continue
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )

        async with BypassCancellingFlowRunsWithNoInfra(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.CANCELLING

    @pytest.mark.parametrize(
        "initial_state_type",
        [
            s
            for s in ALL_ORCHESTRATION_STATES
            if s not in (states.StateType.SCHEDULED, states.StateType.PAUSED)
        ],
    )
    async def test_allows_all_other_transitions(
        self,
        session,
        initialize_orchestration,
        initial_state_type,
    ):
        """All other transitions should be left alone by this policy."""

        intended_transition = (initial_state_type, states.StateType.CANCELLING)

        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
        )

        async with BypassCancellingFlowRunsWithNoInfra(
            ctx, *intended_transition
        ) as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert ctx.validated_state_type == states.StateType.CANCELLING


class TestCancelledToRunningGuard:
    async def flow_run_with_history(
        self,
        session: AsyncSession,
        flow: orm.Flow,
        history: list[StateType],
        infrastructure_pid: str | None = "my-pid-42",
        deployment_id: UUID | None = None,
        work_queue_id: UUID | None = None,
    ) -> tuple[orm.FlowRun, states.State]:
        """Create a flow run whose states, oldest first, are `history`."""
        flow_run = await flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                infrastructure_pid=infrastructure_pid,
                deployment_id=deployment_id,
                work_queue_id=work_queue_id,
            ),
        )
        first_state_at = now("UTC") - timedelta(minutes=10)
        for offset, state_type in enumerate(history):
            result = await flow_runs.set_flow_run_state(
                session=session,
                flow_run_id=flow_run.id,
                state=states.State(
                    type=state_type,
                    timestamp=first_state_at + timedelta(seconds=offset),
                ),
                force=True,
            )
        await session.commit()
        assert result.state is not None
        return flow_run, result.state

    async def propose_running(
        self, session: AsyncSession, flow_run: orm.FlowRun, initial_state: states.State
    ) -> FlowOrchestrationContext:
        ctx = FlowOrchestrationContext(
            session=session,
            run=flow_run,
            initial_state=initial_state,
            proposed_state=states.Running(),
        )
        async with HandleFlowTerminalStateTransitions(
            ctx, initial_state.type, StateType.RUNNING
        ) as ctx:
            await ctx.validate_proposed_state()
        return ctx

    @pytest.mark.parametrize(
        "history",
        [
            [StateType.PENDING, StateType.CANCELLING, StateType.CANCELLED],
            # cancelled by proposing CANCELLED directly, without going through
            # CANCELLING
            [StateType.PENDING, StateType.CANCELLED],
            # a retry that was cancelled before it ran
            [
                StateType.SCHEDULED,
                StateType.PENDING,
                StateType.RUNNING,
                StateType.SCHEDULED,
                StateType.PENDING,
                StateType.CANCELLING,
                StateType.CANCELLED,
            ],
            # a new attempt forced to Pending while the previous one was still
            # running, as calling `InfrastructureBoundFlow.retry()` on it does
            [
                StateType.PENDING,
                StateType.RUNNING,
                StateType.PENDING,
                StateType.CANCELLING,
                StateType.CANCELLED,
            ],
        ],
        ids=[
            "cancelled",
            "cancelled-directly",
            "retry-cancelled",
            "forced-pending-cancelled",
        ],
    )
    async def test_aborts_starting_attempt_cancelled_before_it_ran(
        self, session: AsyncSession, flow: orm.Flow, history: list[StateType]
    ):
        flow_run, cancelled = await self.flow_run_with_history(session, flow, history)

        ctx = await self.propose_running(session, flow_run, cancelled)

        assert ctx.response_status == SetStateStatus.ABORT
        assert ctx.response_details.reason == (
            "Flow run was cancelled before it started; it cannot start without "
            "being rescheduled."
        )

    @pytest.mark.parametrize(
        "history",
        [
            [
                StateType.PENDING,
                StateType.RUNNING,
                StateType.CANCELLING,
                StateType.CANCELLED,
            ],
            # rescheduled after an attempt that ran was cancelled
            [
                StateType.SCHEDULED,
                StateType.PENDING,
                StateType.RUNNING,
                StateType.CANCELLING,
                StateType.CANCELLED,
            ],
            # final states forced over a final state, as cancellation and crash
            # handling can do, do not begin an attempt
            [
                StateType.PENDING,
                StateType.RUNNING,
                StateType.CANCELLING,
                StateType.CANCELLED,
                StateType.CANCELLED,
            ],
            [
                StateType.PENDING,
                StateType.RUNNING,
                StateType.FAILED,
                StateType.CANCELLED,
            ],
            [
                StateType.PENDING,
                StateType.RUNNING,
                StateType.CRASHED,
                StateType.CANCELLED,
            ],
            [
                StateType.PENDING,
                StateType.RUNNING,
                StateType.PAUSED,
                StateType.CANCELLING,
                StateType.CANCELLED,
            ],
            # created in a Running state, without a Scheduled or Pending state
            [StateType.RUNNING, StateType.CANCELLING, StateType.CANCELLED],
        ],
        ids=[
            "cancelled-while-running",
            "scheduled-run-cancelled-while-running",
            "cancelled-twice",
            "cancelled-after-failing",
            "cancelled-after-crashing",
            "cancelled-while-paused",
            "created-running",
        ],
    )
    async def test_accepts_starting_attempt_that_ran(
        self, session: AsyncSession, flow: orm.Flow, history: list[StateType]
    ):
        flow_run, cancelled = await self.flow_run_with_history(session, flow, history)

        ctx = await self.propose_running(session, flow_run, cancelled)

        assert ctx.response_status == SetStateStatus.ACCEPT

    @pytest.mark.parametrize(
        "history, other_history, expected",
        [
            # another flow run that ran does not make this attempt one that ran
            (
                [StateType.SCHEDULED, StateType.PENDING, StateType.CANCELLED],
                [StateType.SCHEDULED, StateType.PENDING, StateType.RUNNING],
                SetStateStatus.ABORT,
            ),
            # another flow run that was rescheduled does not begin a new attempt here
            (
                [
                    StateType.SCHEDULED,
                    StateType.PENDING,
                    StateType.RUNNING,
                    StateType.CANCELLING,
                    StateType.CANCELLED,
                ],
                [
                    StateType.SCHEDULED,
                    StateType.PENDING,
                    StateType.RUNNING,
                    StateType.FAILED,
                    StateType.SCHEDULED,
                ],
                SetStateStatus.ACCEPT,
            ),
        ],
        ids=["other-run-ran", "other-run-rescheduled"],
    )
    async def test_only_the_flow_runs_own_states_count(
        self,
        session: AsyncSession,
        flow: orm.Flow,
        history: list[StateType],
        other_history: list[StateType],
        expected: SetStateStatus,
    ):
        flow_run, cancelled = await self.flow_run_with_history(session, flow, history)
        await self.flow_run_with_history(session, flow, other_history)

        ctx = await self.propose_running(session, flow_run, cancelled)

        assert ctx.response_status == expected

    @pytest.mark.parametrize(
        "previous_final_state_type",
        [
            StateType.COMPLETED,
            StateType.FAILED,
            StateType.CRASHED,
            StateType.CANCELLED,
        ],
    )
    async def test_aborts_starting_infrastructure_bound_retry_cancelled_before_it_ran(
        self,
        session: AsyncSession,
        flow: orm.Flow,
        previous_final_state_type: StateType,
    ):
        """Retrying an infrastructure-bound flow run forces it from any final state
        to Pending."""
        flow_run, cancelled = await self.flow_run_with_history(
            session,
            flow,
            [
                StateType.PENDING,
                StateType.RUNNING,
                previous_final_state_type,
                StateType.PENDING,
                StateType.CANCELLING,
                StateType.CANCELLED,
            ],
        )

        ctx = await self.propose_running(session, flow_run, cancelled)

        assert ctx.response_status == SetStateStatus.ABORT

    async def test_aborts_starting_retry_cancelled_while_awaiting_it(
        self, session: AsyncSession, flow: orm.Flow
    ):
        """A retry is scheduled by rejecting the Failed state, so no final state
        separates the attempt that ran from the retry."""
        flow_run = await flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                infrastructure_pid="my-pid-42",
                empirical_policy=schemas.core.FlowRunPolicy(retries=1),
                state=states.Pending(),
            ),
        )
        await session.commit()

        results: list[tuple[SetStateStatus, str | None]] = []
        for make_state in (
            states.Running,
            states.Failed,
            states.Cancelling,
            states.Cancelled,
            states.Running,
        ):
            result = await flow_runs.set_flow_run_state(
                session=session,
                flow_run_id=flow_run.id,
                state=make_state(),
                flow_policy=CoreFlowPolicy,
            )
            await session.commit()
            results.append((result.status, result.state and result.state.name))

        assert results == [
            (SetStateStatus.ACCEPT, "Running"),
            (SetStateStatus.REJECT, "AwaitingRetry"),
            (SetStateStatus.ACCEPT, "Cancelling"),
            (SetStateStatus.ACCEPT, "Cancelled"),
            (SetStateStatus.ABORT, "Cancelled"),
        ]

    @pytest.mark.parametrize(
        "final_state_type",
        [StateType.FAILED, StateType.CRASHED, StateType.COMPLETED],
    )
    async def test_does_not_check_other_final_states(
        self, session: AsyncSession, flow: orm.Flow, final_state_type: StateType
    ):
        flow_run, final_state = await self.flow_run_with_history(
            session, flow, [StateType.PENDING, final_state_type]
        )

        ctx = await self.propose_running(session, flow_run, final_state)

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_rescheduling_lets_a_flow_run_cancelled_before_it_started_run(
        self, session: AsyncSession, deployment: orm.Deployment
    ):
        flow_run = await flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=deployment.flow_id,
                deployment_id=deployment.id,
                infrastructure_pid="my-pid-42",
                state=states.Pending(),
            ),
        )
        await session.commit()

        for state in (
            states.Cancelling(),
            states.Cancelled(),
            states.Scheduled(),
            states.Pending(),
            states.Running(),
        ):
            result = await flow_runs.set_flow_run_state(
                session=session,
                flow_run_id=flow_run.id,
                state=state,
                flow_policy=CoreFlowPolicy,
            )
            await session.commit()
            assert result.status == SetStateStatus.ACCEPT, (state.type, result.details)

    async def test_accepts_starting_flow_run_without_infrastructure_pid(
        self, session: AsyncSession, flow: orm.Flow
    ):
        flow_run, cancelled = await self.flow_run_with_history(
            session,
            flow,
            [StateType.PENDING, StateType.CANCELLING, StateType.CANCELLED],
            infrastructure_pid=None,
        )

        ctx = await self.propose_running(session, flow_run, cancelled)

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_aborts_starting_deployment_run_cancelled_before_pid_recorded(
        self,
        session: AsyncSession,
        flow: orm.Flow,
        deployment: orm.Deployment,
    ):
        """A worker records the infrastructure_pid only after infrastructure
        reports readiness, so a deployment run cancelled in the meantime is
        marked Cancelled with no pid. Its deployment_id still marks it
        infrastructure-bound, so the guard must apply."""
        flow_run, cancelled = await self.flow_run_with_history(
            session,
            flow,
            [StateType.PENDING, StateType.CANCELLING, StateType.CANCELLED],
            infrastructure_pid=None,
            deployment_id=deployment.id,
        )

        ctx = await self.propose_running(session, flow_run, cancelled)

        assert ctx.response_status == SetStateStatus.ABORT
        assert ctx.response_details.reason == (
            "Flow run was cancelled before it started; it cannot start without "
            "being rescheduled."
        )

    async def test_aborts_starting_queued_run_cancelled_before_pid_recorded(
        self,
        session: AsyncSession,
        flow: orm.Flow,
        deployment: orm.Deployment,
    ):
        """An ad-hoc run queued for a worker has no deployment_id, but its
        work_queue_id still marks it infrastructure-bound."""
        flow_run, cancelled = await self.flow_run_with_history(
            session,
            flow,
            [StateType.PENDING, StateType.CANCELLING, StateType.CANCELLED],
            infrastructure_pid=None,
            work_queue_id=deployment.work_queue_id,
        )

        ctx = await self.propose_running(session, flow_run, cancelled)

        assert ctx.response_status == SetStateStatus.ABORT
        assert ctx.response_details.reason == (
            "Flow run was cancelled before it started; it cannot start without "
            "being rescheduled."
        )

    async def test_accepts_starting_deployment_run_that_ran(
        self,
        session: AsyncSession,
        flow: orm.Flow,
        deployment: orm.Deployment,
    ):
        """A deployment run cancelled after its attempt ran is unaffected by the
        pid-less guard: the attempt ran, so starting it again is allowed."""
        flow_run, cancelled = await self.flow_run_with_history(
            session,
            flow,
            [
                StateType.PENDING,
                StateType.RUNNING,
                StateType.CANCELLING,
                StateType.CANCELLED,
            ],
            infrastructure_pid=None,
            deployment_id=deployment.id,
        )

        ctx = await self.propose_running(session, flow_run, cancelled)

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_rescheduling_lets_deployment_run_cancelled_before_pid_recorded_run(
        self, session: AsyncSession, deployment: orm.Deployment
    ):
        """Rescheduling a deployment run cancelled before its pid was recorded
        begins a new attempt that can run."""
        flow_run = await flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=deployment.flow_id,
                deployment_id=deployment.id,
                infrastructure_pid=None,
                state=states.Pending(),
            ),
        )
        await session.commit()

        for state in (
            states.Cancelling(),
            states.Cancelled(),
            states.Scheduled(),
            states.Pending(),
            states.Running(),
        ):
            result = await flow_runs.set_flow_run_state(
                session=session,
                flow_run_id=flow_run.id,
                state=state,
                flow_policy=CoreFlowPolicy,
            )
            await session.commit()
            assert result.status == SetStateStatus.ACCEPT, (state.type, result.details)

    async def test_forced_transitions_are_not_checked(
        self, session: AsyncSession, flow: orm.Flow
    ):
        flow_run, _ = await self.flow_run_with_history(
            session, flow, [StateType.PENDING, StateType.CANCELLED]
        )

        result = await flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run.id,
            state=states.Running(),
            force=True,
        )

        assert result.status == SetStateStatus.ACCEPT


class TestPreventDuplicateTransitions:
    async def test_no_transition_ids(
        self,
        session,
        initialize_orchestration,
    ):
        transition = (StateType.PENDING, StateType.PENDING)
        context = await initialize_orchestration(
            session, "flow", *transition, initial_details=None, proposed_details=None
        )

        async with PreventDuplicateTransitions(context, *transition) as ctx:
            await ctx.validate_proposed_state()  # type: ignore[attr-defined]

        # neither state has a transition id in the state details
        # so nothing should occur
        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_proposed_state_no_transition_id(
        self,
        session,
        initialize_orchestration,
    ):
        transition = (StateType.PENDING, StateType.PENDING)
        context = await initialize_orchestration(
            session,
            "flow",
            *transition,
            initial_details={"transition_id": uuid4()},
            proposed_details=None,
        )

        async with PreventDuplicateTransitions(context, *transition) as ctx:
            await ctx.validate_proposed_state()  # type: ignore[attr-defined]

        # proposed state is missing a transition id so
        # nothing should occur
        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_initial_state_no_transition_id(
        self,
        session,
        initialize_orchestration,
    ):
        transition = (StateType.PENDING, StateType.PENDING)
        context = await initialize_orchestration(
            session,
            "flow",
            *transition,
            initial_details=None,
            proposed_details={"transition_id": uuid4()},
        )

        async with PreventDuplicateTransitions(context, *transition) as ctx:
            await ctx.validate_proposed_state()  # type: ignore[attr-defined]

        # initial state is missing a transition id so
        # nothing should occur
        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_different_transition_ids(
        self,
        session,
        initialize_orchestration,
    ):
        transition = (StateType.PENDING, StateType.PENDING)
        context = await initialize_orchestration(
            session,
            "flow",
            *transition,
            initial_details={"transition_id": uuid4()},
            proposed_details={"transition_id": uuid4()},
        )

        async with PreventDuplicateTransitions(context, *transition) as ctx:
            await ctx.validate_proposed_state()  # type: ignore[attr-defined]

        # states have different transition ids to nothing should occur
        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_same_transition_id(
        self,
        session,
        initialize_orchestration,
    ):
        transition = (StateType.PENDING, StateType.PENDING)
        transition_id = uuid4()
        context = await initialize_orchestration(
            session,
            "flow",
            *transition,
            initial_details={"transition_id": transition_id},
            proposed_details={"transition_id": transition_id},
        )

        async with PreventDuplicateTransitions(context, *transition) as ctx:
            await ctx.validate_proposed_state()  # type: ignore[attr-defined]

        # states have the same transition id so the transition should be rejected
        assert ctx.response_status == SetStateStatus.REJECT


class TestFlowConcurrencyLimits:
    ignored_secure_transitions = [
        (StateType.PENDING, StateType.RUNNING),
        (StateType.RUNNING, StateType.COMPLETED),
        (StateType.CANCELLING, StateType.CANCELLED),
    ]

    ignored_release_transitions = [
        (StateType.SCHEDULED, StateType.PENDING),
        (StateType.PENDING, StateType.RUNNING),
        (StateType.PENDING, StateType.CANCELLING),
    ]

    async def create_deployment_with_concurrency_limit(
        self,
        session,
        limit,
        flow,
        collision_strategy: Optional[schemas.core.ConcurrencyLimitStrategy] = None,
        grace_period_seconds: Optional[int] = None,
    ):
        deployment_kwargs = {
            "name": f"test-deployment-{uuid4()}",
            "flow_id": flow.id,
            "concurrency_limit": limit,
        }
        if collision_strategy or grace_period_seconds is not None:
            deployment_kwargs["concurrency_options"] = {
                "collision_strategy": collision_strategy
                or schemas.core.ConcurrencyLimitStrategy.ENQUEUE
            }
            if grace_period_seconds is not None:
                deployment_kwargs["concurrency_options"]["grace_period_seconds"] = (
                    grace_period_seconds
                )

        deployment = await deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(**deployment_kwargs),
        )
        await session.flush()
        return deployment

    async def secure_concurrency_slot(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        deployment: orm.Deployment,
    ) -> FlowOrchestrationContext:
        """Acquire a deployment concurrency slot and lease for a new flow run."""
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert (
            ctx.validated_state.state_details.deployment_concurrency_lease_id
            is not None
        )
        return ctx

    @pytest.mark.parametrize(
        "intended_transition", ignored_secure_transitions, ids=transition_names
    )
    async def test_ignored_secure_transitions_are_accepted(
        self,
        session,
        initialize_orchestration,
        intended_transition,
        flow,
    ):
        # This is a valid transition, so we should accept it and consume a concurrency slot
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )

        ctx = await initialize_orchestration(
            session,
            "flow",
            *pending_transition,
            deployment_id=deployment.id,
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

        # Now try to transition to different combinations of ignored states.
        # The rule should ignore these transitions and not consume a concurrency slot.
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            deployment_id=deployment.id,
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *intended_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

    @pytest.mark.parametrize(
        "intended_transition", ignored_release_transitions, ids=transition_names
    )
    async def test_ignored_release_transitions_are_accepted(
        self,
        session,
        initialize_orchestration,
        intended_transition,
        flow,
    ):
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        ctx = await initialize_orchestration(
            session,
            "flow",
            *pending_transition,
            deployment_id=deployment.id,
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

        # Now try to transition to different combinations of ignored states.
        # The rule should ignore these transitions and not release a concurrency slot.
        ctx = await initialize_orchestration(
            session,
            "flow",
            *intended_transition,
            deployment_id=deployment.id,
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                ReleaseFlowConcurrencySlots(ctx, *intended_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

    async def test_secure_concurrency_slots(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )

        concurrency_policy = [SecureFlowConcurrencySlots]
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        # First run should be accepted
        ctx1 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                ctx1 = await stack.enter_async_context(rule(ctx1, *pending_transition))
            await ctx1.validate_proposed_state()

        assert ctx1.response_status == SetStateStatus.ACCEPT
        assert (
            ctx1.validated_state.state_details.deployment_concurrency_lease_id
            is not None
        )
        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.read_lease(
            lease_id=ctx1.validated_state.state_details.deployment_concurrency_lease_id
        )
        assert lease.resource_ids == [deployment.concurrency_limit_id]
        assert lease.metadata.slots == 1

        # Second run should be accepted
        ctx2 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                ctx2 = await stack.enter_async_context(rule(ctx2, *pending_transition))
                await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.ACCEPT
        assert (
            ctx2.validated_state.state_details.deployment_concurrency_lease_id
            is not None
        )
        lease_ids = await lease_storage.read_active_lease_ids()
        assert len(lease_ids) == 2

        # Third run should be delayed
        ctx3 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        with mock.patch("prefect.server.orchestration.core_policy.now") as mock_now:
            expected_now: DateTime = parse_datetime("2024-01-01T00:00:00Z")
            mock_now.return_value = expected_now
            expected_scheduled_time = mock_now.return_value + timedelta(
                seconds=PREFECT_DEPLOYMENT_CONCURRENCY_SLOT_WAIT_SECONDS.value()
            )

            async with contextlib.AsyncExitStack() as stack:
                for rule in concurrency_policy:
                    ctx3 = await stack.enter_async_context(
                        rule(ctx3, *pending_transition)
                    )
                await ctx3.validate_proposed_state()

        assert ctx3.response_status == SetStateStatus.REJECT
        assert str(ctx3.proposed_state) == str(
            states.Scheduled(
                name="AwaitingConcurrencySlot",
                scheduled_time=expected_scheduled_time,
            )
        )
        assert ctx3.response_details.reason == "Deployment concurrency limit reached."

    async def test_release_concurrency_slots(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        completed_transition = (
            states.StateType.RUNNING,
            states.StateType.COMPLETED,
        )

        # First run should be accepted
        ctx1 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx1 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx1, *pending_transition)
            )
            await ctx1.validate_proposed_state()

            assert ctx1.response_status == SetStateStatus.ACCEPT
            assert (
                ctx1.validated_state.state_details.deployment_concurrency_lease_id
                is not None
            )
            lease_storage = get_concurrency_lease_storage()
            lease = await lease_storage.read_lease(
                lease_id=ctx1.validated_state.state_details.deployment_concurrency_lease_id
            )
            assert lease.resource_ids == [deployment.concurrency_limit_id]
            assert lease.metadata.slots == 1

            # Second run should be delayed
            ctx2 = await initialize_orchestration(
                session, "flow", *pending_transition, deployment_id=deployment.id
            )

            with mock.patch("prefect.server.orchestration.core_policy.now") as mock_now:
                expected_now: DateTime = parse_datetime("2024-01-01T00:00:00Z")
                mock_now.return_value = expected_now
                expected_scheduled_time = mock_now.return_value + timedelta(
                    seconds=PREFECT_DEPLOYMENT_CONCURRENCY_SLOT_WAIT_SECONDS.value()
                )
                async with contextlib.AsyncExitStack() as stack:
                    ctx2 = await stack.enter_async_context(
                        SecureFlowConcurrencySlots(ctx2, *pending_transition)
                    )
                await ctx2.validate_proposed_state()

            assert ctx2.response_status == SetStateStatus.REJECT
            assert str(ctx2.proposed_state) == str(
                states.Scheduled(
                    name="AwaitingConcurrencySlot",
                    scheduled_time=expected_scheduled_time,
                )
            )
            assert (
                ctx2.response_details.reason == "Deployment concurrency limit reached."
            )

            # Transition first run to running
            ctx1_running = await initialize_orchestration(
                session,
                "flow",
                *running_transition,
                deployment_id=deployment.id,
                run_override=ctx1.run,
                initial_details=ctx1.validated_state.state_details,
            )

            async with contextlib.AsyncExitStack() as stack:
                ctx1_running = await stack.enter_async_context(
                    ValidateDeploymentConcurrencyAtRunning(
                        ctx1_running, *running_transition
                    )
                )
                await ctx1_running.validate_proposed_state()

            # Lease ID should be copied to the running state
            assert (
                ctx1_running.validated_state.state_details.deployment_concurrency_lease_id
                is not None
            )

            # Complete the first run
            ctx1_completed = await initialize_orchestration(
                session,
                "flow",
                *completed_transition,
                deployment_id=deployment.id,
                run_override=ctx1.run,
                initial_details=ctx1_running.validated_state.state_details,
            )

            async with contextlib.AsyncExitStack() as stack:
                ctx1_completed = await stack.enter_async_context(
                    ReleaseFlowConcurrencySlots(ctx1_completed, *completed_transition)
                )
                await ctx1_completed.validate_proposed_state()

            assert (
                ctx1_completed.validated_state.state_details.deployment_concurrency_lease_id
                is None
            )
            lease_ids = await lease_storage.read_active_lease_ids()
            assert len(lease_ids) == 0

            # Now the second run should be accepted
            ctx2_retry = await initialize_orchestration(
                session,
                "flow",
                *pending_transition,
                deployment_id=deployment.id,
                run_override=ctx2.run,
            )

            async with contextlib.AsyncExitStack() as stack:
                ctx2_retry = await stack.enter_async_context(
                    SecureFlowConcurrencySlots(ctx2_retry, *pending_transition)
                )
                await ctx2_retry.validate_proposed_state()

            assert ctx2_retry.response_status == SetStateStatus.ACCEPT

    async def test_release_concurrency_slots_with_lease_does_not_require_deployment(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert (
            ctx.validated_state.state_details.deployment_concurrency_lease_id
            is not None
        )
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

        completed_transition = (states.StateType.PENDING, states.StateType.COMPLETED)
        ctx = await initialize_orchestration(
            session,
            "flow",
            *completed_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=ctx.validated_state.state_details,
        )

        with mock.patch(
            "prefect.server.models.deployments.read_deployment",
            return_value=None,
        ):
            async with contextlib.AsyncExitStack() as stack:
                ctx = await stack.enter_async_context(
                    ReleaseFlowConcurrencySlots(ctx, *completed_transition)
                )
                await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        lease_storage = get_concurrency_lease_storage()
        lease_ids = await lease_storage.read_active_lease_ids()
        assert len(lease_ids) == 0
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=0
        )

    async def test_in_process_retry_transition_does_not_release_concurrency_slots(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id

        # A failure with retries remaining is rejected into `AwaitingRetry`.
        # The run keeps its concurrency slot and lease across the retry delay.
        failed_transition = (states.StateType.RUNNING, states.StateType.FAILED)
        retry_ctx = await initialize_orchestration(
            session,
            "flow",
            *failed_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=ctx.validated_state.state_details,
        )
        retry_ctx.run.run_count = 1
        retry_ctx.run_settings.retries = 1

        async with contextlib.AsyncExitStack() as stack:
            for rule in [RetryFailedFlows, ReleaseFlowConcurrencySlots]:
                retry_ctx = await stack.enter_async_context(
                    rule(retry_ctx, *failed_transition)
                )
            await retry_ctx.validate_proposed_state()

        assert retry_ctx.response_status == SetStateStatus.REJECT
        assert retry_ctx.validated_state.name == "AwaitingRetry"
        # The `AwaitingRetry` state must reference the lease so the next
        # attempt keeps renewing it and terminal cleanup can revoke it.
        assert (
            retry_ctx.validated_state.state_details.deployment_concurrency_lease_id
            == lease_id
        )

        lease_storage = get_concurrency_lease_storage()
        assert await lease_storage.read_lease(lease_id) is not None
        renewed = await lease_storage.renew_lease(
            lease_id, ttl=datetime.timedelta(seconds=60)
        )
        assert renewed is not False
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

        # The retry attempt returns to `Running` with the same lease.
        running_transition = (states.StateType.SCHEDULED, states.StateType.RUNNING)
        running_ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=retry_ctx.validated_state.state_details,
            initial_state_name="AwaitingRetry",
        )

        async with contextlib.AsyncExitStack() as stack:
            running_ctx = await stack.enter_async_context(
                PreserveDeploymentConcurrencyLeaseId(running_ctx, *running_transition)
            )
            await running_ctx.validate_proposed_state()

        assert running_ctx.response_status == SetStateStatus.ACCEPT
        assert (
            running_ctx.validated_state.state_details.deployment_concurrency_lease_id
            == lease_id
        )

        # Terminal cleanup revokes the lease and releases the slot.
        completed_transition = (states.StateType.RUNNING, states.StateType.COMPLETED)
        completed_ctx = await initialize_orchestration(
            session,
            "flow",
            *completed_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=running_ctx.validated_state.state_details,
        )

        async with contextlib.AsyncExitStack() as stack:
            completed_ctx = await stack.enter_async_context(
                ReleaseFlowConcurrencySlots(completed_ctx, *completed_transition)
            )
            await completed_ctx.validate_proposed_state()

        assert completed_ctx.response_status == SetStateStatus.ACCEPT
        assert await lease_storage.read_lease(lease_id) is None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=0
        )

    async def test_scheduled_transition_without_retry_releases_concurrency_slots(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id

        scheduled_transition = (states.StateType.RUNNING, states.StateType.SCHEDULED)

        # A scheduled state that is not a retry releases the slot and lease.
        scheduled_ctx = await initialize_orchestration(
            session,
            "flow",
            *scheduled_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=ctx.validated_state.state_details,
        )

        async with contextlib.AsyncExitStack() as stack:
            scheduled_ctx = await stack.enter_async_context(
                ReleaseFlowConcurrencySlots(scheduled_ctx, *scheduled_transition)
            )
            await scheduled_ctx.validate_proposed_state()

        assert scheduled_ctx.response_status == SetStateStatus.ACCEPT

        lease_storage = get_concurrency_lease_storage()
        assert await lease_storage.read_lease(lease_id) is None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=0
        )

    async def test_rescheduled_retry_transition_releases_concurrency_slots(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id

        scheduled_transition = (states.StateType.RUNNING, states.StateType.SCHEDULED)

        # An `AwaitingRetry` state proposed directly (e.g. a SIGTERM
        # reschedule) is not an in-process retry: the process exits, so the
        # slot and lease are released.
        rescheduled_ctx = await initialize_orchestration(
            session,
            "flow",
            *scheduled_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=ctx.validated_state.state_details,
            proposed_state_name="AwaitingRetry",
        )

        async with contextlib.AsyncExitStack() as stack:
            rescheduled_ctx = await stack.enter_async_context(
                ReleaseFlowConcurrencySlots(rescheduled_ctx, *scheduled_transition)
            )
            await rescheduled_ctx.validate_proposed_state()

        assert rescheduled_ctx.response_status == SetStateStatus.ACCEPT

        lease_storage = get_concurrency_lease_storage()
        assert await lease_storage.read_lease(lease_id) is None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=0
        )

    async def test_direct_reschedule_after_automatic_retry_releases_concurrency_slots(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id

        # An automatic retry sets `retry_type` to "in_process" on the run.
        failed_transition = (states.StateType.RUNNING, states.StateType.FAILED)
        retry_ctx = await initialize_orchestration(
            session,
            "flow",
            *failed_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=ctx.validated_state.state_details,
        )
        retry_ctx.run.run_count = 1
        retry_ctx.run_settings.retries = 1

        async with contextlib.AsyncExitStack() as stack:
            for rule in [RetryFailedFlows, ReleaseFlowConcurrencySlots]:
                retry_ctx = await stack.enter_async_context(
                    rule(retry_ctx, *failed_transition)
                )
            await retry_ctx.validate_proposed_state()

        assert retry_ctx.response_status == SetStateStatus.REJECT
        assert retry_ctx.validated_state.name == "AwaitingRetry"
        assert retry_ctx.run.empirical_policy.retry_type == "in_process"

        # The retry attempt returns to `Running`.
        running_transition = (states.StateType.SCHEDULED, states.StateType.RUNNING)
        running_ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=retry_ctx.validated_state.state_details,
            initial_state_name="AwaitingRetry",
        )

        async with contextlib.AsyncExitStack() as stack:
            running_ctx = await stack.enter_async_context(
                PreserveDeploymentConcurrencyLeaseId(running_ctx, *running_transition)
            )
            await running_ctx.validate_proposed_state()

        assert running_ctx.response_status == SetStateStatus.ACCEPT

        # A direct `AwaitingRetry` proposal (e.g. a SIGTERM reschedule) must
        # release the slot and lease even though the persisted `retry_type`
        # is still "in_process".
        scheduled_transition = (states.StateType.RUNNING, states.StateType.SCHEDULED)
        rescheduled_ctx = await initialize_orchestration(
            session,
            "flow",
            *scheduled_transition,
            deployment_id=deployment.id,
            run_override=ctx.run,
            initial_details=running_ctx.validated_state.state_details,
            proposed_state_name="AwaitingRetry",
        )
        assert rescheduled_ctx.run.empirical_policy.retry_type == "in_process"

        async with contextlib.AsyncExitStack() as stack:
            rescheduled_ctx = await stack.enter_async_context(
                ReleaseFlowConcurrencySlots(rescheduled_ctx, *scheduled_transition)
            )
            await rescheduled_ctx.validate_proposed_state()

        assert rescheduled_ctx.response_status == SetStateStatus.ACCEPT

        lease_storage = get_concurrency_lease_storage()
        assert await lease_storage.read_lease(lease_id) is None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=0
        )

    async def test_secure_cleanup_failure_on_fizzle_propagates(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        class StateMutatingRule(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                await self.reject_transition(
                    states.Scheduled(), reason="force deployment concurrency cleanup"
                )

        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)
        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async def flaky_decrement(*args, **kwargs):
            raise RuntimeError("storage flake during flow cleanup")

        with mock.patch(
            "prefect.server.models.concurrency_limits_v2.bulk_decrement_active_slots",
            side_effect=flaky_decrement,
        ):
            with pytest.raises(RuntimeError, match="storage flake during flow cleanup"):
                async with contextlib.AsyncExitStack() as stack:
                    for rule in [SecureFlowConcurrencySlots, StateMutatingRule]:
                        ctx = await stack.enter_async_context(
                            rule(ctx, *pending_transition)
                        )
                    await ctx.validate_proposed_state()

        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

    @pytest.mark.xfail(
        strict=True,
        raises=ExpectedDeploymentConcurrencyAcquisitionAbortRace,
        reason="An external lease can outlive a rolled-back slot acquisition",
    )
    async def test_acquisition_abort_reaper_preserves_replacement_slot(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        assert deployment.concurrency_limit_id is not None
        await session.commit()

        lease_storage = get_concurrency_lease_storage()
        original_create_lease = lease_storage.create_lease
        orphan_lease_id: UUID | None = None

        async def create_lease_then_raise(
            resource_ids: list[UUID],
            ttl: datetime.timedelta,
            metadata: ConcurrencyLimitLeaseMetadata | None = None,
        ) -> NoReturn:
            nonlocal orphan_lease_id
            assert ttl > datetime.timedelta(0)
            orphan_lease = await original_create_lease(
                resource_ids=resource_ids,
                ttl=datetime.timedelta(seconds=-1),
                metadata=metadata,
            )
            orphan_lease_id = orphan_lease.id
            raise RuntimeError("lease creation response lost")

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)
        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )
        await session.commit()

        db = provide_database_interface()
        # An explicit transaction keeps SQLite from autocommitting the slot
        # increment, which would survive the rollback below.
        async with db.database_config.begin_transaction(session) as transaction:
            with (
                mock.patch(
                    "prefect.server.orchestration.core_policy.get_concurrency_lease_storage",
                    return_value=lease_storage,
                ),
                mock.patch.object(
                    lease_storage,
                    "create_lease",
                    side_effect=create_lease_then_raise,
                ),
            ):
                async with SecureFlowConcurrencySlots(ctx, *pending_transition) as ctx:
                    await ctx.validate_proposed_state()

            assert ctx.response_status == SetStateStatus.ABORT
            assert isinstance(ctx.orchestration_error, RuntimeError)
            assert str(ctx.orchestration_error) == "lease creation response lost"

            await transaction.rollback()
        assert orphan_lease_id is not None
        assert await lease_storage.read_lease(orphan_lease_id) is not None
        await session.refresh(flow)
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=0
        )

        replacement_ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        replacement_lease_id = replacement_ctx.validated_state.state_details.deployment_concurrency_lease_id
        assert replacement_lease_id is not None
        await session.commit()

        await revoke_expired_lease(
            orphan_lease_id,
            db=provide_database_interface(),
            lease_storage=lease_storage,
        )

        assert await lease_storage.read_lease(orphan_lease_id) is None
        assert await lease_storage.read_lease(replacement_lease_id) is not None
        assert set(await lease_storage.read_active_lease_ids()) == {
            replacement_lease_id
        }
        await session.refresh(deployment)
        limit = deployment.global_concurrency_limit
        assert limit is not None
        await session.refresh(limit)
        if limit.active_slots != 1:
            raise ExpectedDeploymentConcurrencyAcquisitionAbortRace

    async def test_cancel_new_collision_strategy(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow, schemas.core.ConcurrencyLimitStrategy.CANCEL_NEW
        )
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        # First run should be accepted
        ctx1 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx1 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx1, *pending_transition)
            )
            await ctx1.validate_proposed_state()

        assert ctx1.response_status == SetStateStatus.ACCEPT

        # Second run should be cancelled
        ctx2 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx2 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx2, *pending_transition)
            )
            await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.REJECT
        assert str(ctx2.proposed_state) == str(
            states.Cancelled(
                message="Deployment concurrency limit reached.",
            )
        )
        assert ctx2.response_details.reason == "Deployment concurrency limit reached."

    async def test_enqueue_collision_strategy(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow, schemas.core.ConcurrencyLimitStrategy.ENQUEUE
        )
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)
        completed_transition = (
            states.StateType.RUNNING,
            states.StateType.COMPLETED,
        )

        # First run should be accepted
        ctx1 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx1 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx1, *pending_transition)
            )
            await ctx1.validate_proposed_state()

        assert ctx1.response_status == SetStateStatus.ACCEPT

        # Second run should be enqueued
        ctx2 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        with mock.patch("prefect.server.orchestration.core_policy.now") as mock_now:
            expected_now: DateTime = parse_datetime("2024-01-01T00:00:00Z")
            mock_now.return_value = expected_now
            expected_scheduled_time = mock_now.return_value + timedelta(
                seconds=PREFECT_DEPLOYMENT_CONCURRENCY_SLOT_WAIT_SECONDS.value()
            )
        async with contextlib.AsyncExitStack() as stack:
            ctx2 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx2, *pending_transition)
            )
            await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.REJECT
        assert str(ctx2.proposed_state) == str(
            states.Scheduled(
                name="AwaitingConcurrencySlot",
                scheduled_time=expected_scheduled_time,
            )
        )
        assert ctx2.response_details.reason == "Deployment concurrency limit reached."

        # Complete the first run
        ctx1_completed = await initialize_orchestration(
            session,
            "flow",
            *completed_transition,
            deployment_id=deployment.id,
            run_override=ctx1.run,
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx1_completed = await stack.enter_async_context(
                ReleaseFlowConcurrencySlots(ctx1_completed, *completed_transition)
            )
            await ctx1_completed.validate_proposed_state()

            # Now the second run should be accepted
            ctx2_retry = await initialize_orchestration(
                session,
                "flow",
                *pending_transition,
                deployment_id=deployment.id,
                run_override=ctx2.run,
            )

        async with contextlib.AsyncExitStack() as stack:
            ctx2_retry = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx2_retry, *pending_transition)
            )
            await ctx2_retry.validate_proposed_state()

        assert ctx2_retry.response_status == SetStateStatus.ACCEPT

    async def test_uses_enqueue_collision_strategy_by_default(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        # First run should be accepted
        ctx1 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx1 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx1, *pending_transition)
            )
            await ctx1.validate_proposed_state()

        assert ctx1.response_status == SetStateStatus.ACCEPT

        # Second run should be enqueued
        ctx2 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        with mock.patch("prefect.server.orchestration.core_policy.now") as mock_now:
            expected_now: DateTime = parse_datetime("2024-01-01T00:00:00Z")
            mock_now.return_value = expected_now
            expected_scheduled_time = mock_now.return_value + timedelta(
                seconds=PREFECT_DEPLOYMENT_CONCURRENCY_SLOT_WAIT_SECONDS.value()
            )
            async with contextlib.AsyncExitStack() as stack:
                ctx2 = await stack.enter_async_context(
                    SecureFlowConcurrencySlots(ctx2, *pending_transition)
                )
            await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.REJECT
        assert str(ctx2.proposed_state) == str(
            states.Scheduled(
                name="AwaitingConcurrencySlot",
                scheduled_time=expected_scheduled_time,
            )
        )
        assert ctx2.response_details.reason == "Deployment concurrency limit reached."

    async def test_zero_concurrency_limit(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="test-deployment",
                flow_id=flow.id,
            ),
        )
        concurrency_limit = await concurrency_limits_v2.create_concurrency_limit(
            session=session,
            concurrency_limit=schemas.core.ConcurrencyLimitV2(
                active=True,
                name="test-concurrency-limit",
                limit=0,
            ),
        )
        update_stmt = (
            sa.update(orm.Deployment)
            .where(orm.Deployment.id == deployment.id)
            .values(concurrency_limit_id=concurrency_limit.id)
        )
        result = await session.execute(update_stmt)
        assert result.rowcount == 1
        await session.flush()
        await session.refresh(deployment)
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

            assert ctx.response_status == SetStateStatus.ABORT
            assert (
                ctx.response_details.reason
                == "The deployment concurrency limit is 0. The flow will deadlock if submitted again."
            )

    async def test_no_concurrency_limit(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        concurrency_policy = [
            SecureFlowConcurrencySlots,
            ReleaseFlowConcurrencySlots,
        ]
        deployment = await deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="test-deployment",
                flow_id=flow.id,
            ),
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in concurrency_policy:
                ctx = await stack.enter_async_context(rule(ctx, *pending_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

    async def test_release_concurrency_slots_nullified_transition_last(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        class NullifiedTransition(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                await self.abort_transition(reason="For testing purposes")

            async def after_transition(self, initial_state, validated_state, context):
                pass

            async def cleanup(self, initial_state, validated_state, context):
                pass

        abort_concurrency_policy = [
            NullifiedTransition,
            SecureFlowConcurrencySlots,
            ReleaseFlowConcurrencySlots,
        ]

        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        # Fill the concurrency slot by transitioning into a running state
        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT

        await assert_deployment_concurrency_limit(session, deployment, 1, 1)

        completed_transition = (
            states.StateType.RUNNING,
            states.StateType.COMPLETED,
        )

        ctx = await initialize_orchestration(
            session, "flow", *completed_transition, deployment_id=deployment.id
        )

        # Nullify the transition. The release rule will fire but detect that
        # the transition is nullified and not release the concurrency slot.
        async with contextlib.AsyncExitStack() as stack:
            for rule in abort_concurrency_policy:
                ctx2 = await stack.enter_async_context(
                    rule(ctx, *completed_transition)  # type: ignore
                )
                await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.ABORT
        assert ctx2.response_details.reason == "For testing purposes"

        # The concurrency slot should not be released because the transition was nullified
        await assert_deployment_concurrency_limit(session, deployment, 1, 1)

    async def test_multiple_deployments_with_different_concurrency_limits(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment1 = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        deployment2 = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        # Deployment 1 should only allow one run
        ctx1 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment1.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx1 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx1, *pending_transition)
            )
            await ctx1.validate_proposed_state()
        assert ctx1.response_status == SetStateStatus.ACCEPT

        ctx2 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment1.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx2 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx2, *pending_transition)
            )
            await ctx2.validate_proposed_state()

        assert ctx2.response_status == SetStateStatus.REJECT
        assert ctx2.response_details.reason == "Deployment concurrency limit reached."

        await assert_deployment_concurrency_limit(session, deployment1, 1, 1)

        # Deployment 2 should allow two runs
        ctx3 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment2.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx3 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx3, *pending_transition)
            )
            await ctx3.validate_proposed_state()
        assert ctx3.response_status == SetStateStatus.ACCEPT

        ctx4 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment2.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx4 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx4, *pending_transition)
            )
            await ctx4.validate_proposed_state()
        assert ctx4.response_status == SetStateStatus.ACCEPT

        ctx5 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment2.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx5 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx5, *pending_transition)
            )
            await ctx5.validate_proposed_state()
        assert ctx5.response_status == SetStateStatus.REJECT

        await assert_deployment_concurrency_limit(session, deployment2, 2, 2)

    async def test_flow_run_cancellation(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)
        cancelling_transition = (
            states.StateType.RUNNING,
            states.StateType.CANCELLING,
        )
        cancelled_transition = (
            states.StateType.CANCELLING,
            states.StateType.CANCELLED,
        )

        # Secure a concurrency slot
        ctx1 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx1 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx1, *pending_transition)
            )
            await ctx1.validate_proposed_state()
        assert ctx1.response_status == SetStateStatus.ACCEPT

        # Move to Cancelling state (should still hold the slot)
        ctx2 = await initialize_orchestration(
            session, "flow", *cancelling_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx2 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx2, *cancelling_transition)
            )
            await ctx2.validate_proposed_state()
        assert ctx2.response_status == SetStateStatus.ACCEPT

        await assert_deployment_concurrency_limit(
            session, deployment, 1, 1
        )  # Concurrency slot still held

        # Move to Cancelled state (should release the slot)
        ctx3 = await initialize_orchestration(
            session, "flow", *cancelled_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx3 = await stack.enter_async_context(
                ReleaseFlowConcurrencySlots(ctx3, *cancelled_transition)
            )
            await ctx3.validate_proposed_state()

        await assert_deployment_concurrency_limit(session, deployment, 1, 0)

        # Verify that the concurrency slot can be secured again
        ctx4 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx4 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx4, *pending_transition)
            )
            await ctx4.validate_proposed_state()
        assert ctx4.response_status == SetStateStatus.ACCEPT

        await assert_deployment_concurrency_limit(session, deployment, 1, 1)

    async def test_pending_running_completed_releases_concurrency_slot(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)
        completed_transition = (
            states.StateType.RUNNING,
            states.StateType.COMPLETED,
        )

        # Secure a concurrency slot
        ctx1 = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx1 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx1, *pending_transition)
            )
            await ctx1.validate_proposed_state()
        assert ctx1.response_status == SetStateStatus.ACCEPT
        await session.refresh(deployment)
        await assert_deployment_concurrency_limit(session, deployment, 1, 1)

        # Move to running state
        ctx2 = await initialize_orchestration(
            session, "flow", *running_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx2 = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx2, *running_transition)
            )
            await ctx2.validate_proposed_state()
        assert ctx2.response_status == SetStateStatus.ACCEPT

        # Still holds the concurrency slot
        await assert_deployment_concurrency_limit(session, deployment, 1, 1)

        # Now move to completed
        ctx2 = await initialize_orchestration(
            session, "flow", *completed_transition, deployment_id=deployment.id
        )
        async with contextlib.AsyncExitStack() as stack:
            ctx2 = await stack.enter_async_context(
                ReleaseFlowConcurrencySlots(ctx2, *completed_transition)
            )
            await ctx2.validate_proposed_state()

        # Slot is released
        await assert_deployment_concurrency_limit(session, deployment, 1, 0)

    async def test_error_handling(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async def mock_read_deployment_concurrency_limit(*args, **kwargs):
            raise Exception("Simulated error")

        with mock.patch(
            "prefect.server.models.deployments.read_deployment",
            mock_read_deployment_concurrency_limit,
        ):
            async with contextlib.AsyncExitStack() as stack:
                ctx = await stack.enter_async_context(
                    SecureFlowConcurrencySlots(ctx, *pending_transition)
                )
                await ctx.validate_proposed_state()

        # The orchestration rule should handle the error gracefully
        assert ctx.response_status == SetStateStatus.ABORT

        await assert_deployment_concurrency_limit(session, deployment, 1, 0)

    async def test_secure_cleanup_on_fizzle(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        class StateMutatingRule(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                mutated_state = proposed_state.model_copy()
                mutated_state.type = random.choice(
                    list(
                        set(states.StateType)
                        - {
                            states.StateType.PENDING,
                            states.StateType.RUNNING,
                            states.StateType.CANCELLING,
                        }
                    )
                )
                await self.reject_transition(
                    mutated_state, reason="gotta fizzle some rules, for fun"
                )

            async def after_transition(self, initial_state, validated_state, context):
                pass

            async def cleanup(self, initial_state, validated_state, context):
                pass

        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        policy = [
            SecureFlowConcurrencySlots,
            StateMutatingRule,
            ReleaseFlowConcurrencySlots,
        ]

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in policy:
                ctx = await stack.enter_async_context(rule(ctx, *pending_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT

        # The fizzled rule should have caused cleanup to revert the concurrency slot

        await assert_deployment_concurrency_limit(session, deployment, 1, 0)

    async def test_lease_cleanup_on_fizzle(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        class StateMutatingRule(BaseOrchestrationRule):
            FROM_STATES = ALL_ORCHESTRATION_STATES
            TO_STATES = ALL_ORCHESTRATION_STATES

            async def before_transition(self, initial_state, proposed_state, context):
                mutated_state = proposed_state.model_copy()
                mutated_state.type = random.choice(
                    list(
                        set(states.StateType)
                        - {
                            states.StateType.PENDING,
                            states.StateType.RUNNING,
                            states.StateType.CANCELLING,
                        }
                    )
                )
                await self.reject_transition(
                    mutated_state, reason="gotta fizzle some rules, for fun"
                )

            async def after_transition(self, initial_state, validated_state, context):
                pass

            async def cleanup(self, initial_state, validated_state, context):
                pass

        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        policy = [
            SecureFlowConcurrencySlots,
            StateMutatingRule,
            ReleaseFlowConcurrencySlots,
        ]

        ctx = await initialize_orchestration(
            session,
            "flow",
            *pending_transition,
            deployment_id=deployment.id,
            client_version="3.4.11",
        )

        async with contextlib.AsyncExitStack() as stack:
            for rule in policy:
                ctx = await stack.enter_async_context(rule(ctx, *pending_transition))
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.REJECT

        # The fizzled rule should have caused cleanup to revert the concurrency slot

        await assert_deployment_concurrency_limit(session, deployment, 1, 0)

        # There should be no active leases

        lease_storage = get_concurrency_lease_storage()
        lease_ids = await lease_storage.read_active_lease_ids()
        assert len(lease_ids) == 0

    async def test_clear_lease_id_on_for_old_client_versions(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            metadata=dict(slots=1),
            ttl=timedelta(seconds=60),
        )

        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details=dict(deployment_concurrency_lease_id=lease.id),
            client_version="3.4.10",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                RemoveDeploymentConcurrencyLeaseForOldClientVersions(
                    ctx, *running_transition
                )
            )
            await ctx.validate_proposed_state()

        lease_ids = await lease_storage.read_active_lease_ids()
        assert len(lease_ids) == 0

    async def test_dont_clear_lease_id_on_for_new_client_versions(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        running_transition = (states.StateType.PENDING, states.StateType.RUNNING)

        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[deployment.concurrency_limit_id],
            metadata=dict(slots=1),
            ttl=timedelta(seconds=60),
        )

        ctx = await initialize_orchestration(
            session,
            "flow",
            *running_transition,
            deployment_id=deployment.id,
            initial_details=dict(deployment_concurrency_lease_id=lease.id),
            client_version="3.4.11",
        )

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                RemoveDeploymentConcurrencyLeaseForOldClientVersions(
                    ctx, *running_transition
                )
            )
            await ctx.validate_proposed_state()

        lease_ids = await lease_storage.read_active_lease_ids()
        assert len(lease_ids) == 1

    async def test_configurable_initial_lease_duration(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        """Test that SecureFlowConcurrencySlots uses configurable initial lease timeout."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        # Use temporary_settings to set custom initial lease timeout
        with temporary_settings(
            updates={
                PREFECT_SERVER_CONCURRENCY_INITIAL_DEPLOYMENT_LEASE_DURATION: 123.0
            }
        ):
            ctx = await initialize_orchestration(
                session, "flow", *pending_transition, deployment_id=deployment.id
            )

            created_at = datetime.datetime.now(timezone.utc)

            async with contextlib.AsyncExitStack() as stack:
                ctx = await stack.enter_async_context(
                    SecureFlowConcurrencySlots(ctx, *pending_transition)
                )
                await ctx.validate_proposed_state()

            assert ctx.response_status == SetStateStatus.ACCEPT
            lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
            assert lease_id is not None

            # Verify the lease was created with updated TTL
            lease_storage = get_concurrency_lease_storage()
            lease = await lease_storage.read_lease(lease_id=lease_id)
            assert lease is not None

            actual_ttl_seconds = (lease.expiration - created_at).total_seconds()
            assert abs(actual_ttl_seconds - 123.0) < 1  # Within 1 second

    async def test_uses_server_setting_when_concurrency_options_not_set(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        """Test that server setting is used when concurrency_options is not set."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        created_at = datetime.datetime.now(timezone.utc)

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
        assert lease_id is not None

        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.read_lease(lease_id=lease_id)
        assert lease is not None

        expected_seconds = (
            get_current_settings().server.concurrency.initial_deployment_lease_duration
        )
        actual_ttl_seconds = (lease.expiration - created_at).total_seconds()
        assert abs(actual_ttl_seconds - expected_seconds) < 5

    async def test_uses_server_setting_when_grace_period_seconds_not_set(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        """Test that server setting is used when concurrency_options exists but grace_period_seconds is not set."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session,
            1,
            flow,
            collision_strategy=schemas.core.ConcurrencyLimitStrategy.ENQUEUE,
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        created_at = datetime.datetime.now(timezone.utc)

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
        assert lease_id is not None

        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.read_lease(lease_id=lease_id)
        assert lease is not None

        # Should use server setting (300s by default) when grace_period_seconds is not explicitly set
        expected_seconds = (
            get_current_settings().server.concurrency.initial_deployment_lease_duration
        )
        actual_ttl_seconds = (lease.expiration - created_at).total_seconds()
        assert abs(actual_ttl_seconds - expected_seconds) < 5

    async def test_uses_custom_grace_period_when_configured(
        self,
        session,
        initialize_orchestration,
        flow,
    ):
        """Test that custom grace period is used when configured."""
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow, grace_period_seconds=720
        )

        pending_transition = (states.StateType.SCHEDULED, states.StateType.PENDING)

        ctx = await initialize_orchestration(
            session, "flow", *pending_transition, deployment_id=deployment.id
        )

        created_at = datetime.datetime.now(timezone.utc)

        async with contextlib.AsyncExitStack() as stack:
            ctx = await stack.enter_async_context(
                SecureFlowConcurrencySlots(ctx, *pending_transition)
            )
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
        assert lease_id is not None

        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.read_lease(lease_id=lease_id)
        assert lease is not None

        actual_ttl_seconds = (lease.expiration - created_at).total_seconds()
        assert abs(actual_ttl_seconds - 720.0) < 5

    async def apply_flow_policy(
        self,
        policy: type[CoreFlowPolicy] | type[MinimalFlowPolicy],
        ctx: FlowOrchestrationContext,
    ) -> FlowOrchestrationContext:
        transition = (ctx.initial_state_type, ctx.proposed_state_type)
        async with contextlib.AsyncExitStack() as stack:
            for rule in policy.compile_transition_rules(*transition):
                ctx = await stack.enter_async_context(rule(ctx, *transition))
            await ctx.validate_proposed_state()
        return ctx

    async def test_blocking_pause_keeps_concurrency_slot_until_run_finishes(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        other_ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
        other_lease_id = (
            other_ctx.validated_state.state_details.deployment_concurrency_lease_id
        )
        lease_storage = get_concurrency_lease_storage()

        # A blocking pause keeps the process alive, so the run keeps its slot
        # and the engine can keep renewing its lease.
        paused_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.RUNNING,
                states.StateType.PAUSED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=ctx.validated_state.state_details,
                proposed_details={"pause_reschedule": False},
            ),
        )

        assert paused_ctx.response_status == SetStateStatus.ACCEPT
        assert (
            paused_ctx.validated_state.state_details.deployment_concurrency_lease_id
            == lease_id
        )
        renewed = await lease_storage.renew_lease(
            lease_id, ttl=datetime.timedelta(seconds=60)
        )
        assert renewed is not False
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=2
        )

        # Resuming keeps the same lease.
        resumed_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.PAUSED,
                states.StateType.RUNNING,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=paused_ctx.validated_state.state_details,
            ),
        )

        assert resumed_ctx.response_status == SetStateStatus.ACCEPT
        assert (
            resumed_ctx.validated_state.state_details.deployment_concurrency_lease_id
            == lease_id
        )
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=2
        )

        # Terminal cleanup releases only this run's slot.
        completed_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.RUNNING,
                states.StateType.COMPLETED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=resumed_ctx.validated_state.state_details,
            ),
        )

        assert completed_ctx.response_status == SetStateStatus.ACCEPT
        assert await lease_storage.read_lease(lease_id) is None
        assert await lease_storage.read_lease(other_lease_id) is not None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=1
        )

    @pytest.mark.parametrize("policy", [CoreFlowPolicy, MinimalFlowPolicy])
    @pytest.mark.parametrize(
        "proposed_state_type, proposed_state_name",
        [
            (states.StateType.FAILED, None),
            (states.StateType.CRASHED, None),
            (states.StateType.CANCELLED, None),
            (states.StateType.COMPLETED, None),
            (states.StateType.SCHEDULED, "AwaitingRetry"),
        ],
    )
    async def test_leaving_blocking_pause_releases_concurrency_slot(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
        policy: type[CoreFlowPolicy] | type[MinimalFlowPolicy],
        proposed_state_type: states.StateType,
        proposed_state_name: str | None,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id

        exit_ctx = await self.apply_flow_policy(
            policy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.PAUSED,
                proposed_state_type,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details={
                    "deployment_concurrency_lease_id": lease_id,
                    "pause_reschedule": False,
                },
                proposed_state_name=proposed_state_name,
            ),
        )

        assert exit_ctx.response_status == SetStateStatus.ACCEPT
        assert exit_ctx.validated_state.type == proposed_state_type
        await commit_and_assert_lease_revoked(session, lease_id)
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=1
        )

    async def test_rolled_back_exit_from_blocking_pause_can_be_retried(
        self,
        session: AsyncSession,
        db: PrefectDBInterface,
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        concurrency_limit_id = deployment.concurrency_limit_id
        assert concurrency_limit_id is not None
        await concurrency_limits_v2.bulk_increment_active_slots(
            session=session, concurrency_limit_ids=[concurrency_limit_id], slots=1
        )
        lease_storage = get_concurrency_lease_storage()
        lease = await lease_storage.create_lease(
            resource_ids=[concurrency_limit_id],
            ttl=timedelta(seconds=60),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        flow_run = await flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Paused(
                    reschedule=False,
                    state_details={"deployment_concurrency_lease_id": lease.id},
                ),
            ),
        )
        flow_run_id = flow_run.id
        await session.commit()

        class TransitionFailed(Exception):
            pass

        async def complete_paused_run(transition_session: AsyncSession) -> None:
            result = await flow_runs.set_flow_run_state(
                session=transition_session,
                flow_run_id=flow_run_id,
                state=states.Completed(),
            )
            assert result.status == SetStateStatus.ACCEPT

        async def read_active_slots() -> int:
            async with db.session_context() as read_session:
                limit = await concurrency_limits_v2.read_concurrency_limit(
                    session=read_session, concurrency_limit_id=concurrency_limit_id
                )
                assert limit is not None
                return limit.active_slots

        with pytest.raises(TransitionFailed):
            async with db.session_context(begin_transaction=True) as failed_session:
                await complete_paused_run(failed_session)
                raise TransitionFailed

        assert await lease_storage.read_lease(lease.id) is not None
        assert await read_active_slots() == 1

        async with db.session_context(begin_transaction=True) as retry_session:
            await complete_paused_run(retry_session)

        assert await read_active_slots() == 0
        async for attempt in retry_asserts(max_attempts=10, delay=0.05):
            with attempt:
                assert await lease_storage.read_lease(lease.id) is None

    async def test_blocking_pause_without_live_lease_releases_slot_once(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        other_ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
        other_lease_id = (
            other_ctx.validated_state.state_details.deployment_concurrency_lease_id
        )
        lease_storage = get_concurrency_lease_storage()
        # `RemoveDeploymentConcurrencyLeaseForOldClientVersions` revokes the
        # lease of an old client and leaves the slot occupied.
        await lease_storage.revoke_lease(lease_id)

        paused_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.RUNNING,
                states.StateType.PAUSED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=ctx.validated_state.state_details,
                proposed_details={"pause_reschedule": False},
            ),
        )

        assert paused_ctx.response_status == SetStateStatus.ACCEPT
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=1
        )

        completed_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.PAUSED,
                states.StateType.COMPLETED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=paused_ctx.validated_state.state_details,
            ),
        )

        assert completed_ctx.response_status == SetStateStatus.ACCEPT
        assert await lease_storage.read_lease(other_lease_id) is not None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=1
        )

    async def test_leaving_blocking_pause_after_lease_expiry_keeps_other_slots(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
        assert lease_id is not None
        assert deployment.concurrency_limit_id is not None

        paused_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.RUNNING,
                states.StateType.PAUSED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=ctx.validated_state.state_details,
                proposed_details={"pause_reschedule": False},
            ),
        )
        assert paused_ctx.response_status == SetStateStatus.ACCEPT

        # The paused process dies, the repossessor releases the slot of its
        # expired lease, and another run takes the slot.
        await concurrency_limits_v2.bulk_decrement_active_slots(
            session=session,
            concurrency_limit_ids=[deployment.concurrency_limit_id],
            slots=1,
        )
        await get_concurrency_lease_storage().revoke_lease(lease_id)
        await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=2
        )

        exit_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.PAUSED,
                states.StateType.FAILED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=paused_ctx.validated_state.state_details,
            ),
        )

        assert exit_ctx.response_status == SetStateStatus.ACCEPT
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=2
        )

    async def test_blocking_pause_timeout_releases_concurrency_slot(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id

        resume_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.PAUSED,
                states.StateType.RUNNING,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details={
                    "deployment_concurrency_lease_id": lease_id,
                    "pause_reschedule": False,
                    "pause_timeout": now("UTC") - timedelta(seconds=1),
                },
            ),
        )

        assert resume_ctx.response_status == SetStateStatus.REJECT
        assert resume_ctx.validated_state.type == states.StateType.FAILED
        await commit_and_assert_lease_revoked(session, lease_id)
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=0
        )

    async def test_cancelling_blocking_pause_releases_slot_once_cancelled(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id
        lease_storage = get_concurrency_lease_storage()

        # The paused process is still running until it observes the cancellation.
        cancelling_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.PAUSED,
                states.StateType.CANCELLING,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details={
                    "deployment_concurrency_lease_id": lease_id,
                    "pause_reschedule": False,
                },
            ),
        )

        assert cancelling_ctx.response_status == SetStateStatus.ACCEPT
        assert cancelling_ctx.validated_state.type == states.StateType.CANCELLING
        assert await lease_storage.read_lease(lease_id) is not None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

        cancelled_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.CANCELLING,
                states.StateType.CANCELLED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=cancelling_ctx.validated_state.state_details,
            ),
        )

        assert cancelled_ctx.response_status == SetStateStatus.ACCEPT
        assert await lease_storage.read_lease(lease_id) is None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=0
        )

    async def test_pending_proposal_from_blocking_pause_keeps_concurrency_slot(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 1, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id

        # The run already holds the only slot, so it must not be queued
        # for a new one.
        pending_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.PAUSED,
                states.StateType.PENDING,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details={
                    "deployment_concurrency_lease_id": lease_id,
                    "pause_reschedule": False,
                },
            ),
        )

        assert pending_ctx.response_status == SetStateStatus.REJECT
        assert pending_ctx.validated_state.type == states.StateType.PAUSED
        assert (
            pending_ctx.validated_state.state_details.deployment_concurrency_lease_id
            == lease_id
        )
        lease_storage = get_concurrency_lease_storage()
        assert await lease_storage.read_lease(lease_id) is not None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=1, expected_active_slots=1
        )

    async def test_suspend_releases_concurrency_slot(
        self,
        session: AsyncSession,
        initialize_orchestration: Callable[..., Awaitable[FlowOrchestrationContext]],
        flow: orm.Flow,
    ):
        deployment = await self.create_deployment_with_concurrency_limit(
            session, 2, flow
        )
        ctx = await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        await self.secure_concurrency_slot(
            session, initialize_orchestration, deployment
        )
        lease_id = ctx.validated_state.state_details.deployment_concurrency_lease_id

        # A reschedule-style pause exits the process, so the slot is released.
        suspended_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.RUNNING,
                states.StateType.PAUSED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=ctx.validated_state.state_details,
                proposed_details={"pause_reschedule": True},
                proposed_state_name="Suspended",
            ),
        )

        assert suspended_ctx.response_status == SetStateStatus.ACCEPT
        lease_storage = get_concurrency_lease_storage()
        assert await lease_storage.read_lease(lease_id) is None
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=1
        )

        # Leaving the suspension does not release the slot again.
        resuming_ctx = await self.apply_flow_policy(
            CoreFlowPolicy,
            await initialize_orchestration(
                session,
                "flow",
                states.StateType.PAUSED,
                states.StateType.SCHEDULED,
                deployment_id=deployment.id,
                run_override=ctx.run,
                initial_details=suspended_ctx.validated_state.state_details,
                proposed_state_name="Resuming",
            ),
        )

        assert resuming_ctx.response_status == SetStateStatus.ACCEPT
        await assert_deployment_concurrency_limit(
            session, deployment, expected_limit=2, expected_active_slots=1
        )


class TestPreserveDeploymentConcurrencyLeaseId:
    """Tests for PreserveDeploymentConcurrencyLeaseId transform."""

    async def test_lease_id_copied_when_proposed_is_null(
        self,
        session,
        initialize_orchestration,
    ):
        """Main bug fix: copy lease ID when proposed state has null."""
        lease_id = uuid4()
        ctx = await initialize_orchestration(
            session,
            "flow",
            StateType.PENDING,
            StateType.PENDING,
            initial_state_name="Pending",
            proposed_state_name="Submitting",
        )
        ctx.initial_state.state_details.deployment_concurrency_lease_id = lease_id
        ctx.proposed_state.state_details.deployment_concurrency_lease_id = None

        transform = PreserveDeploymentConcurrencyLeaseId(
            ctx, StateType.PENDING, StateType.PENDING
        )
        async with transform as ctx:
            pass

        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id == lease_id
        )

    async def test_lease_id_not_overwritten_when_proposed_has_value(
        self,
        session,
        initialize_orchestration,
    ):
        """Don't override if proposed state already has a lease ID."""
        initial_lease = uuid4()
        proposed_lease = uuid4()
        ctx = await initialize_orchestration(
            session,
            "flow",
            StateType.PENDING,
            StateType.PENDING,
            initial_state_name="Pending",
            proposed_state_name="Submitting",
        )
        ctx.initial_state.state_details.deployment_concurrency_lease_id = initial_lease
        ctx.proposed_state.state_details.deployment_concurrency_lease_id = (
            proposed_lease
        )

        transform = PreserveDeploymentConcurrencyLeaseId(
            ctx, StateType.PENDING, StateType.PENDING
        )
        async with transform as ctx:
            pass

        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id
            == proposed_lease
        )

    async def test_handles_none_states(
        self,
        session,
        initialize_orchestration,
    ):
        """Guard condition: handle initial_state or proposed_state being None."""
        lease_id = uuid4()

        # Test with initial_state = None
        ctx = await initialize_orchestration(session, "flow", None, StateType.PENDING)
        assert ctx.initial_state is None
        transform = PreserveDeploymentConcurrencyLeaseId(ctx, None, StateType.PENDING)
        async with transform as ctx:
            pass
        assert ctx.proposed_state is not None

        # Test with proposed_state = None
        ctx = await initialize_orchestration(session, "flow", StateType.PENDING, None)
        ctx.initial_state.state_details.deployment_concurrency_lease_id = lease_id
        assert ctx.proposed_state is None
        transform = PreserveDeploymentConcurrencyLeaseId(ctx, StateType.PENDING, None)
        async with transform as ctx:
            pass
        assert ctx.proposed_state is None

    async def test_preserves_across_all_transition_types(
        self,
        session,
        initialize_orchestration,
    ):
        """Universal transform: preserve across any transition type."""
        lease_id = uuid4()

        # Test PENDING → RUNNING
        ctx = await initialize_orchestration(
            session, "flow", StateType.PENDING, StateType.RUNNING
        )
        ctx.initial_state.state_details.deployment_concurrency_lease_id = lease_id
        ctx.proposed_state.state_details.deployment_concurrency_lease_id = None

        transform = PreserveDeploymentConcurrencyLeaseId(
            ctx, StateType.PENDING, StateType.RUNNING
        )
        async with transform as ctx:
            pass

        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id == lease_id
        )

    async def test_preserves_before_other_transforms(
        self,
        session,
        initialize_orchestration,
    ):
        """Policy ordering: preserve before other rules see state."""
        lease_id = uuid4()
        ctx = await initialize_orchestration(
            session,
            "flow",
            StateType.PENDING,
            StateType.PENDING,
            initial_state_name="Pending",
            proposed_state_name="Submitting",
        )
        ctx.initial_state.state_details.deployment_concurrency_lease_id = lease_id
        ctx.proposed_state.state_details.deployment_concurrency_lease_id = None

        # Preserve runs first
        preserve = PreserveDeploymentConcurrencyLeaseId(
            ctx, StateType.PENDING, StateType.PENDING
        )
        async with preserve as ctx:
            pass

        # Then PreventPendingTransitions should see the preserved lease
        prevent = PreventPendingTransitions(ctx, StateType.PENDING, StateType.PENDING)
        async with prevent as ctx:
            await ctx.validate_proposed_state()

        assert ctx.response_status == SetStateStatus.ACCEPT
        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id == lease_id
        )

    async def test_works_with_old_client_versions(
        self,
        session,
        initialize_orchestration,
    ):
        """Old client compatibility: preserve works with old client versions."""
        lease_id = uuid4()
        ctx = await initialize_orchestration(
            session,
            "flow",
            StateType.PENDING,
            StateType.RUNNING,
            client_version="0.1.0",  # Old client
        )
        ctx.initial_state.state_details.deployment_concurrency_lease_id = lease_id
        ctx.proposed_state.state_details.deployment_concurrency_lease_id = None

        transform = PreserveDeploymentConcurrencyLeaseId(
            ctx, StateType.PENDING, StateType.RUNNING
        )
        async with transform as ctx:
            pass

        assert (
            ctx.proposed_state.state_details.deployment_concurrency_lease_id == lease_id
        )
