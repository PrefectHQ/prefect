"""
Orchestration logic that fires on state transitions.

`CoreFlowPolicy` and `CoreTaskPolicy` contain all default orchestration rules that
Prefect enforces on a state transition.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import math
from typing import Any, Union, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from packaging.version import Version
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from prefect.logging import get_logger
from prefect.server import models
from prefect.server.concurrency.lease_storage import (
    ConcurrencyLeaseHolder,
    ConcurrencyLimitLeaseMetadata,
    get_concurrency_lease_storage,
)
from prefect.server.database import PrefectDBInterface, orm_models
from prefect.server.database.dependencies import db_injector, provide_database_interface
from prefect.server.exceptions import ObjectNotFoundError
from prefect.server.models import concurrency_limits, concurrency_limits_v2, deployments
from prefect.server.orchestration.dependencies import (
    MIN_CLIENT_VERSION_FOR_CONCURRENCY_LIMIT_LEASING,
    WORKER_VERSIONS_THAT_MANAGE_DEPLOYMENT_CONCURRENCY,
)
from prefect.server.orchestration.policies import (
    FlowRunOrchestrationPolicy,
    TaskRunOrchestrationPolicy,
)
from prefect.server.orchestration.rules import (
    ALL_ORCHESTRATION_STATES,
    TERMINAL_STATES,
    BaseOrchestrationRule,
    BaseUniversalTransform,
    FlowOrchestrationContext,
    FlowRunOrchestrationRule,
    FlowRunUniversalTransform,
    GenericOrchestrationRule,
    OrchestrationContext,
    TaskRunOrchestrationRule,
    TaskRunUniversalTransform,
)
from prefect.server.schemas import core, filters, states
from prefect.server.schemas.responses import SetStateStatus, StateRejectDetails
from prefect.server.schemas.states import StateType
from prefect.server.task_queue import TaskQueue
from prefect.server.utilities.leasing import ResourceLease
from prefect.settings import (
    get_current_settings,
)
from prefect.types._datetime import now
from prefect.utilities.asyncutils import create_task, run_coro_as_sync
from prefect.utilities.math import clamped_poisson_interval

from .instrumentation_policies import InstrumentFlowRunStateTransitions

logger: logging.Logger = get_logger(__name__)


def _has_persisted_result(data: Any) -> bool:
    """Return True if *data* looks like persisted Prefect result metadata.

    `StateCreate.data` accepts `Any`, so callers must never assume
    dict-like access.  This helper centralises the check so that both
    `HandleFlowTerminalStateTransitions` and `PreventResultDataLoss`
    use the same logic.
    """
    return isinstance(data, dict) and data.get("type") != "unpersisted"


def _is_leased_blocking_pause(state: states.State[Any] | None) -> bool:
    """
    Whether `state` is a blocking pause of a run that holds a deployment
    concurrency lease.

    A blocking pause keeps the flow run process alive, and the engine keeps
    renewing its lease while it waits, so the run keeps its slot until it
    leaves the pause.
    """
    return (
        state is not None
        and state.type == states.StateType.PAUSED
        and not state.state_details.pause_reschedule
        and state.state_details.deployment_concurrency_lease_id is not None
    )


async def _is_dedicated_deployment_limit(
    session: AsyncSession,
    deployment: orm_models.Deployment,
    limit_name: str,
) -> bool:
    """
    Return whether `deployment` exclusively owns its `ConcurrencyLimitV2` row.

    Shared limits attached via `global_concurrency_limit_id` can have unleased
    slots held by public `/v2/concurrency_limits/increment` callers or other
    deployments, which cannot be safely distinguished from an orphaned slot.
    """
    if (
        deployment.concurrency_limit_id is None
        or limit_name != f"deployment:{deployment.id}"
    ):
        return False

    db = provide_database_interface()
    other_deployment = await session.scalar(
        sa.select(db.Deployment.id)
        .where(
            db.Deployment.concurrency_limit_id == deployment.concurrency_limit_id,
            db.Deployment.id != deployment.id,
        )
        .limit(1)
    )
    return other_deployment is None


async def _drain_pending_lease_revocations(limit_id: UUID | None = None) -> None:
    current_loop = asyncio.get_running_loop()
    for task in list(_PENDING_REVOCATION_TASKS):
        if task.done() or task.get_loop().is_closed():
            _PENDING_REVOCATION_TASKS.pop(task, None)
    pending_tasks = [
        task
        for task, limit_ids in list(_PENDING_REVOCATION_TASKS.items())
        if not task.done()
        and task.get_loop() is current_loop
        and (limit_id is None or limit_id in limit_ids)
    ]
    if pending_tasks:
        await asyncio.gather(
            *(asyncio.shield(task) for task in pending_tasks),
            return_exceptions=True,
        )


def _released_lease_ids(session: AsyncSession) -> set[UUID]:
    pending: dict[UUID, frozenset[UUID]] = session.sync_session.info.get(
        _PENDING_LEASE_REVOCATIONS, {}
    )
    return set(_COMMITTED_UNREVOKED_LEASES) | set(pending)


async def _count_unleased_slot_holders(
    session: AsyncSession,
    limit_id: UUID,
    run_ids: set[UUID],
) -> int:
    """
    Count unleased candidate runs that hold a slot on `limit_id`.

    An unleased active run only holds a deployment concurrency slot if its
    current active execution episode includes a `PENDING` state with an
    acquired `deployment_concurrency_lease_id` created at or after `limit_id`
    (i.e. a pre-3.4.11 client whose lease was removed upon entering `RUNNING`
    or `CANCELLING`). Runs that started before the limit existed or bypassed
    `PENDING` lease acquisition never incremented `active_slots`.
    """
    if not run_ids:
        return 0

    db = provide_database_interface()
    limit_created = await session.scalar(
        sa.select(db.ConcurrencyLimitV2.created).where(
            db.ConcurrencyLimitV2.id == limit_id
        )
    )
    state_rows = await session.execute(
        sa.select(
            db.FlowRunState.flow_run_id,
            db.FlowRunState.type,
            db.FlowRunState.name,
            db.FlowRunState.state_details,
            db.FlowRunState.created,
        )
        .where(db.FlowRunState.flow_run_id.in_(run_ids))
        .order_by(
            db.FlowRunState.flow_run_id,
            db.FlowRunState.timestamp.desc(),
            db.FlowRunState.created.desc(),
        )
    )

    counted = 0
    decided_run_ids: set[UUID] = set()
    for flow_run_id, state_type, state_name, state_details, state_created in state_rows:
        if flow_run_id in decided_run_ids:
            continue

        in_active_episode = state_type in {
            StateType.PENDING,
            StateType.RUNNING,
            StateType.CANCELLING,
        } or (state_type == StateType.SCHEDULED and state_name == "AwaitingRetry")
        if not in_active_episode:
            decided_run_ids.add(flow_run_id)
            continue

        if state_details.deployment_concurrency_lease_id is not None and (
            limit_created is None or state_created >= limit_created
        ):
            counted += 1
            decided_run_ids.add(flow_run_id)

    return counted


async def _count_accounted_slots(
    session: AsyncSession,
    limit_id: UUID,
    excluded_run_id: UUID,
) -> int:
    """
    Count slots held by leases in storage or legacy unleased holders.

    Includes all active and expired leases for `limit_id` as well as other
    legacy unleased holders (`deployment_concurrency_lease_id is None`) in
    `RUNNING`, `CANCELLING`, or in-process `AwaitingRetry` that previously
    acquired a lease on `limit_id` during their current active episode. Runs
    whose lease ID is non-null but absent from storage were already reaped (or
    lost in storage) and are excluded so an already-reaped run cannot mask
    another run's orphaned slot. Leases whose SQL decrement has already been
    issued via `_release_concurrency_lease_on_commit` are drained and excluded
    even if their asynchronous storage revocation has not completed yet.
    """
    await _drain_pending_lease_revocations(limit_id)
    released_lease_ids = _released_lease_ids(session)

    lease_storage = get_concurrency_lease_storage()
    leases_by_id: dict[UUID, ResourceLease[ConcurrencyLimitLeaseMetadata]] = {}
    missing_lease_ids: set[UUID] = set()

    read_leases_for_limit = getattr(lease_storage, "read_leases_for_limit", None)
    if callable(read_leases_for_limit):
        for lease in await read_leases_for_limit(limit_id=limit_id):
            if lease.id not in released_lease_ids and limit_id in lease.resource_ids:
                leases_by_id[lease.id] = lease
    else:
        for holder_lease_id, _ in await lease_storage.list_holders_for_limit(
            limit_id=limit_id
        ):
            if holder_lease_id not in released_lease_ids:
                missing_lease_ids.add(holder_lease_id)

    db = provide_database_interface()
    active_runs = await session.execute(
        sa.select(
            db.FlowRun.id,
            db.FlowRunState,
            db.FlowRun.state_type,
            db.FlowRun.empirical_policy,
        )
        .join(db.FlowRun, db.FlowRun.state_id == db.FlowRunState.id)
        .join(db.Deployment, db.Deployment.id == db.FlowRun.deployment_id)
        .where(
            db.Deployment.concurrency_limit_id == limit_id,
            db.FlowRun.id != excluded_run_id,
            sa.or_(
                db.FlowRun.state_type.in_(
                    [
                        StateType.PENDING,
                        StateType.RUNNING,
                        StateType.CANCELLING,
                        StateType.PAUSED,
                    ]
                ),
                sa.and_(
                    db.FlowRun.state_type == StateType.SCHEDULED,
                    db.FlowRunState.name == "AwaitingRetry",
                ),
            ),
        )
    )
    unleased_candidate_run_ids: set[UUID] = set()
    for run_id, run_state, state_type, empirical_policy in active_runs:
        if run_lease_id := run_state.state_details.deployment_concurrency_lease_id:
            if (
                run_lease_id not in leases_by_id
                and run_lease_id not in released_lease_ids
            ):
                missing_lease_ids.add(run_lease_id)
            continue
        if state_type in {StateType.PAUSED, StateType.PENDING}:
            continue
        if state_type == StateType.SCHEDULED and (
            empirical_policy is None or empirical_policy.retry_type != "in_process"
        ):
            continue
        unleased_candidate_run_ids.add(run_id)

    accounted_slots = await _count_unleased_slot_holders(
        session=session,
        limit_id=limit_id,
        run_ids=unleased_candidate_run_ids,
    )

    if missing_lease_ids:
        read_leases = getattr(lease_storage, "read_leases", None)
        if callable(read_leases):
            for lease in await read_leases(lease_ids=list(missing_lease_ids)):
                if (
                    lease.id not in released_lease_ids
                    and limit_id in lease.resource_ids
                ):
                    leases_by_id[lease.id] = lease
        else:
            for known_lease_id in missing_lease_ids:
                lease = await lease_storage.read_lease(lease_id=known_lease_id)
                if (
                    lease is not None
                    and lease.id not in released_lease_ids
                    and limit_id in lease.resource_ids
                ):
                    leases_by_id[lease.id] = lease

    released_lease_ids = _released_lease_ids(session)
    for lease in leases_by_id.values():
        if lease.id not in released_lease_ids:
            accounted_slots += lease.metadata.slots if lease.metadata else 1

    return accounted_slots


async def _release_concurrency_lease(
    session: AsyncSession,
    lease_id: UUID,
    fallback_concurrency_limit_ids: list[UUID] | None = None,
    fallback_slots: int = 1,
) -> None:
    lease_storage = get_concurrency_lease_storage()
    lease = await lease_storage.read_lease(lease_id=lease_id)
    if not lease:
        logger.warning(f"Lease {lease_id} not found during release")
        if fallback_concurrency_limit_ids:
            slots_released = await concurrency_limits_v2.bulk_decrement_active_slots(
                session=session,
                concurrency_limit_ids=fallback_concurrency_limit_ids,
                slots=fallback_slots,
            )
            if not slots_released:
                raise RuntimeError(
                    f"Failed to release concurrency slots for lease {lease_id}"
                )
        return

    slots_released = await concurrency_limits_v2.bulk_decrement_active_slots(
        session=session,
        concurrency_limit_ids=lease.resource_ids,
        slots=lease.metadata.slots if lease.metadata else 1,
    )
    if not slots_released:
        raise RuntimeError(f"Failed to release concurrency slots for lease {lease_id}")

    await lease_storage.revoke_lease(lease_id=lease.id)


_PENDING_LEASE_REVOCATIONS = "prefect_pending_concurrency_lease_revocations"
_COMMITTED_UNREVOKED_LEASES: dict[UUID, int] = {}
_PENDING_REVOCATION_TASKS: dict[asyncio.Task[None], frozenset[UUID]] = {}


async def _release_concurrency_lease_on_commit(
    session: AsyncSession, lease_id: UUID
) -> None:
    """
    Release the slots of a lease in the session's transaction and revoke the
    lease once that transaction commits.

    A rollback restores the slots and leaves the lease in place, so a retry can
    release them through the lease again. Use this where a missing lease must
    not fall back to decrementing the deployment limit.
    """
    sync_session = session.sync_session
    pending: dict[UUID, frozenset[UUID]] | None = sync_session.info.get(
        _PENDING_LEASE_REVOCATIONS
    )
    if pending is not None and lease_id in pending:
        return

    lease = await get_concurrency_lease_storage().read_lease(lease_id=lease_id)
    if not lease:
        logger.warning(f"Lease {lease_id} not found during release")
        return

    slots_released = await concurrency_limits_v2.bulk_decrement_active_slots(
        session=session,
        concurrency_limit_ids=lease.resource_ids,
        slots=lease.metadata.slots if lease.metadata else 1,
    )
    if not slots_released:
        raise RuntimeError(f"Failed to release concurrency slots for lease {lease_id}")

    if pending is None:
        pending = sync_session.info[_PENDING_LEASE_REVOCATIONS] = {}
        event.listen(sync_session, "after_commit", _revoke_pending_leases)
        event.listen(sync_session, "after_soft_rollback", _discard_pending_leases)
    pending[lease.id] = frozenset(lease.resource_ids)


def _release_committed_lease_tracking(lease_ids: list[UUID]) -> None:
    for lease_id in lease_ids:
        remaining = _COMMITTED_UNREVOKED_LEASES.get(lease_id, 0) - 1
        if remaining > 0:
            _COMMITTED_UNREVOKED_LEASES[lease_id] = remaining
        else:
            _COMMITTED_UNREVOKED_LEASES.pop(lease_id, None)


def _revoke_pending_leases(sync_session: Session) -> None:
    pending: dict[UUID, frozenset[UUID]] = sync_session.info.get(
        _PENDING_LEASE_REVOCATIONS, {}
    )
    if not pending:
        return
    lease_ids = list(pending.keys())
    limit_ids = frozenset().union(*pending.values())
    pending.clear()
    for lease_id in lease_ids:
        _COMMITTED_UNREVOKED_LEASES[lease_id] = (
            _COMMITTED_UNREVOKED_LEASES.get(lease_id, 0) + 1
        )

    cleaned_up = False

    def _cleanup_tracking() -> None:
        nonlocal cleaned_up
        if not cleaned_up:
            cleaned_up = True
            _release_committed_lease_tracking(lease_ids)

    async def revoke() -> None:
        lease_storage = get_concurrency_lease_storage()
        try:
            for lease_id in lease_ids:
                try:
                    await lease_storage.revoke_lease(lease_id=lease_id)
                except Exception:
                    logger.warning(
                        f"Failed to revoke lease {lease_id} after commit", exc_info=True
                    )
        finally:
            _cleanup_tracking()

    # This listener runs inside `session.commit()`, so the revocation is
    # scheduled on the running loop rather than awaited here.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            run_coro_as_sync(revoke())
        finally:
            _cleanup_tracking()
    else:
        task = create_task(revoke())
        _PENDING_REVOCATION_TASKS[task] = limit_ids

        def _on_done(done_task: asyncio.Task[None]) -> None:
            _PENDING_REVOCATION_TASKS.pop(done_task, None)
            _cleanup_tracking()

        task.add_done_callback(_on_done)


def _discard_pending_leases(
    sync_session: Session, previous_transaction: SessionTransaction
) -> None:
    pending: dict[UUID, frozenset[UUID]] = sync_session.info.get(
        _PENDING_LEASE_REVOCATIONS, {}
    )
    pending.clear()


class CoreFlowPolicy(FlowRunOrchestrationPolicy):
    """
    Orchestration rules that run against flow-run-state transitions in priority order.
    """

    @staticmethod
    def priority() -> list[
        Union[
            type[BaseUniversalTransform[orm_models.FlowRun, core.FlowRunPolicy]],
            type[BaseOrchestrationRule[orm_models.FlowRun, core.FlowRunPolicy]],
        ]
    ]:
        return cast(
            list[
                Union[
                    type[
                        BaseUniversalTransform[orm_models.FlowRun, core.FlowRunPolicy]
                    ],
                    type[BaseOrchestrationRule[orm_models.FlowRun, core.FlowRunPolicy]],
                ]
            ],
            [
                PreserveDeploymentConcurrencyLeaseId,
                PreventDuplicateTransitions,
                HandleFlowTerminalStateTransitions,
                EnforceCancellingToCancelledTransition,
                BypassCancellingFlowRunsWithNoInfra,
                PreventPendingTransitions,
                ValidateDeploymentConcurrencyAtRunning,
                SecureFlowConcurrencySlots,
                RemoveDeploymentConcurrencyLeaseForOldClientVersions,
                EnsureOnlyScheduledFlowsMarkedLate,
                HandlePausingFlows,
                HandleResumingPausedFlows,
                CopyScheduledTime,
                WaitForScheduledTime,
                RetryFailedFlows,
                InstrumentFlowRunStateTransitions,
                ReleaseFlowConcurrencySlots,
            ],
        )


class CoreTaskPolicy(TaskRunOrchestrationPolicy):
    """
    Orchestration rules that run against task-run-state transitions in priority order.
    """

    @staticmethod
    def priority() -> list[
        Union[
            type[BaseUniversalTransform[orm_models.TaskRun, core.TaskRunPolicy]],
            type[BaseOrchestrationRule[orm_models.TaskRun, core.TaskRunPolicy]],
        ]
    ]:
        return cast(
            list[
                Union[
                    type[
                        BaseUniversalTransform[orm_models.TaskRun, core.TaskRunPolicy]
                    ],
                    type[BaseOrchestrationRule[orm_models.TaskRun, core.TaskRunPolicy]],
                ]
            ],
            [
                CacheRetrieval,
                HandleTaskTerminalStateTransitions,
                PreventRunningTasksFromStoppedFlows,
                SecureTaskConcurrencySlots,  # retrieve cached states even if slots are full
                CopyScheduledTime,
                WaitForScheduledTime,
                RetryFailedTasks,
                RenameReruns,
                UpdateFlowRunTrackerOnTasks,
                CacheInsertion,
                ReleaseTaskConcurrencySlots,
            ],
        )


class ClientSideTaskOrchestrationPolicy(TaskRunOrchestrationPolicy):
    """
    Orchestration rules that run against task-run-state transitions in priority order,
    specifically for clients doing client-side orchestration.
    """

    @staticmethod
    def priority() -> list[
        Union[
            type[BaseUniversalTransform[orm_models.TaskRun, core.TaskRunPolicy]],
            type[BaseOrchestrationRule[orm_models.TaskRun, core.TaskRunPolicy]],
        ]
    ]:
        return cast(
            list[
                Union[
                    type[
                        BaseUniversalTransform[orm_models.TaskRun, core.TaskRunPolicy]
                    ],
                    type[BaseOrchestrationRule[orm_models.TaskRun, core.TaskRunPolicy]],
                ]
            ],
            [
                CacheRetrieval,
                HandleTaskTerminalStateTransitions,
                PreventRunningTasksFromStoppedFlows,
                CopyScheduledTime,
                WaitForScheduledTime,
                RetryFailedTasks,
                RenameReruns,
                UpdateFlowRunTrackerOnTasks,
                CacheInsertion,
                ReleaseTaskConcurrencySlots,
            ],
        )


class BackgroundTaskPolicy(TaskRunOrchestrationPolicy):
    """
    Orchestration rules that run against task-run-state transitions in priority order.
    """

    @staticmethod
    def priority() -> list[
        type[BaseUniversalTransform[orm_models.TaskRun, core.TaskRunPolicy]]
        | type[BaseOrchestrationRule[orm_models.TaskRun, core.TaskRunPolicy]]
    ]:
        return cast(
            list[
                Union[
                    type[
                        BaseUniversalTransform[orm_models.TaskRun, core.TaskRunPolicy]
                    ],
                    type[BaseOrchestrationRule[orm_models.TaskRun, core.TaskRunPolicy]],
                ]
            ],
            [
                PreventPendingTransitions,
                CacheRetrieval,
                HandleTaskTerminalStateTransitions,
                # SecureTaskConcurrencySlots,  # retrieve cached states even if slots are full
                CopyScheduledTime,
                CopyTaskParametersID,
                WaitForScheduledTime,
                RetryFailedTasks,
                RenameReruns,
                UpdateFlowRunTrackerOnTasks,
                CacheInsertion,
                ReleaseTaskConcurrencySlots,
                EnqueueScheduledTasks,
            ],
        )


class MinimalFlowPolicy(FlowRunOrchestrationPolicy):
    @staticmethod
    def priority() -> list[
        Union[
            type[BaseUniversalTransform[orm_models.FlowRun, core.FlowRunPolicy]],
            type[BaseOrchestrationRule[orm_models.FlowRun, core.FlowRunPolicy]],
        ]
    ]:
        return [
            PreserveDeploymentConcurrencyLeaseId,
            PreventResultDataLoss,
            RescheduleManualRetries,
            BypassCancellingFlowRunsWithNoInfra,  # cancel scheduled or suspended runs from the UI
            InstrumentFlowRunStateTransitions,
            ReleaseFlowConcurrencySlots,
        ]


class MarkLateRunsPolicy(FlowRunOrchestrationPolicy):
    @staticmethod
    def priority() -> list[
        Union[
            type[BaseUniversalTransform[orm_models.FlowRun, core.FlowRunPolicy]],
            type[BaseOrchestrationRule[orm_models.FlowRun, core.FlowRunPolicy]],
        ]
    ]:
        return [
            EnsureOnlyScheduledFlowsMarkedLate,
            EnforceDeploymentConcurrencyOnLate,
            InstrumentFlowRunStateTransitions,
        ]


class MinimalTaskPolicy(TaskRunOrchestrationPolicy):
    @staticmethod
    def priority() -> list[
        Union[
            type[BaseUniversalTransform[orm_models.TaskRun, core.TaskRunPolicy]],
            type[BaseOrchestrationRule[orm_models.TaskRun, core.TaskRunPolicy]],
        ]
    ]:
        return [
            ReleaseTaskConcurrencySlots,  # always release concurrency slots
        ]


class SecureTaskConcurrencySlots(TaskRunOrchestrationRule):
    """
    Checks relevant concurrency slots are available before entering a Running state.

    This rule checks if concurrency limits have been set on the tags associated with a
    TaskRun. If so, a concurrency slot will be secured against each concurrency limit
    before being allowed to transition into a running state. If a concurrency limit has
    been reached, the client will be instructed to delay the transition for the duration
    specified by the "PREFECT_SERVER_TASKS_TAG_CONCURRENCY_SLOT_WAIT_SECONDS" setting
    before trying again. If the concurrency limit set on a tag is 0, the transition will
    be aborted to prevent deadlocks.
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.RUNNING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        settings = get_current_settings()
        self._applied_limits: list[str] = []
        self._acquired_v2_lease_ids: list[UUID] = []
        v1_limits = (
            await concurrency_limits.filter_concurrency_limits_for_orchestration(
                context.session, tags=context.run.tags
            )
        )
        v2_names = [f"tag:{tag}" for tag in context.run.tags]
        v2_limits = await concurrency_limits_v2.bulk_read_concurrency_limits(
            context.session, names=v2_names
        )

        # Handle V2 limits first (if they exist)
        v2_tags: set[str] = set()  # Track which tags have V2 limits
        if v2_limits:
            lease_storage = get_concurrency_lease_storage()
            # Track which tags have V2 limits to exclude from V1 processing
            v2_tags = {
                limit.name.removeprefix("tag:") for limit in v2_limits if limit.active
            }

            # Check for zero limits that would deadlock
            for limit in v2_limits:
                if limit.active and limit.limit == 0:
                    # Clean up any already acquired V2 leases
                    for lease_id in self._acquired_v2_lease_ids:
                        try:
                            await _release_concurrency_lease(
                                session=context.session, lease_id=lease_id
                            )
                        except Exception:
                            logger.warning(
                                f"Failed to clean up lease {lease_id} during abort",
                                exc_info=True,
                            )
                            raise

                    await self.abort_transition(
                        reason=f'The concurrency limit on tag "{limit.name.removeprefix("tag:")}" is 0 and will deadlock if the task tries to run again.',
                    )

            # Try to acquire V2 slots with lease (exclude zero limits as they're handled above)
            active_v2_limits = [
                limit for limit in v2_limits if limit.active and limit.limit > 0
            ]
            if active_v2_limits:
                # Attempt to acquire slots
                async with provide_database_interface().session_context(
                    begin_transaction=True
                ) as session:
                    acquired = await concurrency_limits_v2.bulk_increment_active_slots(
                        session=session,
                        concurrency_limit_ids=[limit.id for limit in active_v2_limits],
                        slots=1,
                    )
                    if not acquired:
                        await session.rollback()
                        # Use avg_slot_occupancy_seconds from the most
                        # contended limit, capped at the configured max, to
                        # avoid fixed-delay batching where all waiting tasks
                        # wake up simultaneously.
                        max_wait = (
                            settings.server.tasks.tag_concurrency_slot_wait_seconds
                        )
                        blocking_limit = max(
                            active_v2_limits,
                            key=lambda lim: lim.active_slots / lim.limit,
                        )
                        average_interval = min(
                            blocking_limit.avg_slot_occupancy_seconds or max_wait,
                            max_wait,
                        )
                        delay_seconds = clamped_poisson_interval(
                            average_interval=average_interval,
                        )
                        await self.delay_transition(
                            delay_seconds=round(delay_seconds),
                            reason=f"Concurrency limit reached for tags: {', '.join([limit.name.removeprefix('tag:') for limit in active_v2_limits])}",
                        )
                        return

                # Create lease for acquired slots with minimal metadata first
                lease = await lease_storage.create_lease(
                    resource_ids=[limit.id for limit in active_v2_limits],
                    ttl=concurrency_limits.V1_LEASE_TTL,
                    metadata=ConcurrencyLimitLeaseMetadata(
                        slots=1,
                        holder=ConcurrencyLeaseHolder(
                            type="task_run",
                            id=context.run.id,
                        ),
                    ),
                )

                self._acquired_v2_lease_ids.append(lease.id)

        remaining_v1_limits = [limit for limit in v1_limits if limit.tag not in v2_tags]
        if remaining_v1_limits:
            run_limits = {limit.tag: limit for limit in v1_limits}
            for tag, cl in run_limits.items():
                limit = cl.concurrency_limit
                if limit == 0:
                    # limits of 0 will deadlock, and the transition needs to abort
                    for stale_tag in self._applied_limits:
                        stale_limit = run_limits.get(stale_tag, None)
                        if stale_limit:
                            active_slots: set[str] = set(stale_limit.active_slots)
                            active_slots.discard(str(context.run.id))
                            stale_limit.active_slots = list(active_slots)

                    await self.abort_transition(
                        reason=(
                            f'The concurrency limit on tag "{tag}" is 0 and will deadlock'
                            " if the task tries to run again."
                        ),
                    )
                elif len(cl.active_slots) >= limit:
                    # if the limit has already been reached, delay the transition
                    for stale_tag in self._applied_limits:
                        stale_limit = run_limits.get(stale_tag, None)
                        if stale_limit:
                            active_slots = set(stale_limit.active_slots)
                            active_slots.discard(str(context.run.id))
                            stale_limit.active_slots = list(active_slots)

                    await self.delay_transition(
                        delay_seconds=int(
                            settings.server.tasks.tag_concurrency_slot_wait_seconds
                        ),
                        # PREFECT_SERVER_TASKS_TAG_CONCURRENCY_SLOT_WAIT_SECONDS.value(),
                        reason=f"Concurrency limit for the {tag} tag has been reached",
                    )
                else:
                    # log the TaskRun ID to active_slots
                    self._applied_limits.append(tag)
                    active_slots = set(cl.active_slots)
                    active_slots.add(str(context.run.id))
                    cl.active_slots = list(active_slots)

    async def cleanup(
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        # Clean up V2 leases
        for lease_id in self._acquired_v2_lease_ids:
            try:
                await _release_concurrency_lease(
                    session=context.session, lease_id=lease_id
                )
            except Exception:
                logger.warning(f"Failed to clean up lease {lease_id}", exc_info=True)
                raise

        for tag in self._applied_limits:
            cl = await concurrency_limits.read_concurrency_limit_by_tag(
                context.session, tag
            )
            if cl:
                active_slots = set(cl.active_slots)
                active_slots.discard(str(context.run.id))
                cl.active_slots = list(active_slots)


class ReleaseTaskConcurrencySlots(TaskRunUniversalTransform):
    """
    Releases any concurrency slots held by a run upon exiting a Running or
    Cancelling state.
    """

    async def after_transition(
        self,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if self.nullified_transition():
            return

        if context.validated_state and context.validated_state.type not in [
            states.StateType.RUNNING,
            states.StateType.CANCELLING,
        ]:
            v2_names = [f"tag:{tag}" for tag in context.run.tags]
            v2_limits = await concurrency_limits_v2.bulk_read_concurrency_limits(
                context.session, names=v2_names
            )
            # Release V2 leases for this task run
            if v2_limits:
                lease_storage = get_concurrency_lease_storage()
                lease_ids_to_reconcile: set[UUID] = set()
                for v2_limit in v2_limits:
                    # Find holders for this limit
                    holders_with_leases: list[
                        tuple[UUID, ConcurrencyLeaseHolder]
                    ] = await lease_storage.list_holders_for_limit(
                        limit_id=v2_limit.id,
                    )
                    # Find leases that belong to this task run
                    for lease_id, holder in holders_with_leases:
                        if holder.id == context.run.id:
                            lease_ids_to_reconcile.add(lease_id)

                # Reconcile all found leases
                for lease_id in lease_ids_to_reconcile:
                    try:
                        await _release_concurrency_lease(
                            session=context.session, lease_id=lease_id
                        )
                    except Exception:
                        logger.warning(
                            f"Failed to reconcile lease {lease_id} during release",
                            exc_info=True,
                        )
                        raise

            v1_limits = (
                await concurrency_limits.filter_concurrency_limits_for_orchestration(
                    context.session, tags=context.run.tags
                )
            )
            for cl in v1_limits:
                active_slots = set(cl.active_slots)
                active_slots.discard(str(context.run.id))
                cl.active_slots = list(active_slots)


class SecureFlowConcurrencySlots(FlowRunOrchestrationRule):
    """
    Enforce deployment concurrency limits.

    This rule enforces concurrency limits on deployments. If a deployment has a concurrency limit,
    this rule will prevent more than that number of flow runs from being submitted concurrently
    based on the concurrency limit behavior configured for the deployment.

    We use the PENDING state as the target transition because this allows workers to secure a slot
    before provisioning dynamic infrastructure to run a flow. If a slot isn't available, the worker
    won't provision infrastructure.

    A lease is created for the concurrency limit. The client will be responsible for maintaining the lease.
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES - {
        states.StateType.PENDING,
        states.StateType.RUNNING,
        states.StateType.CANCELLING,
    }
    TO_STATES = {states.StateType.PENDING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: FlowOrchestrationContext,
    ) -> None:
        self._acquired_deployment_concurrency_limit_id: UUID | None = None
        self._acquired_deployment_concurrency_lease_id: UUID | None = None

        if (
            not context.session
            or not context.run.deployment_id
            or not proposed_state
            or context.client_version
            in WORKER_VERSIONS_THAT_MANAGE_DEPLOYMENT_CONCURRENCY
            # The run already holds a slot; `HandleResumingPausedFlows`
            # governs whether it can leave the pause.
            or _is_leased_blocking_pause(initial_state)
        ):
            return

        deployment = await deployments.read_deployment(
            session=context.session,
            deployment_id=context.run.deployment_id,
        )
        if not deployment:
            await self.abort_transition("Deployment not found.")
            return

        if (
            not deployment.global_concurrency_limit
            or not deployment.concurrency_limit_id
        ):
            return

        if deployment.global_concurrency_limit.limit == 0:
            await self.abort_transition(
                "The deployment concurrency limit is 0. The flow will deadlock if submitted again."
            )
            return

        acquired = await concurrency_limits_v2.bulk_increment_active_slots(
            session=context.session,
            concurrency_limit_ids=[deployment.concurrency_limit_id],
            slots=1,
        )
        if acquired:
            lease_storage = get_concurrency_lease_storage()
            settings = get_current_settings()

            concurrency_options = deployment.concurrency_options
            grace_period = None
            if concurrency_options is not None:
                if isinstance(concurrency_options, dict):
                    concurrency_options = core.ConcurrencyOptions.model_validate(
                        concurrency_options
                    )
                grace_period = concurrency_options.grace_period_seconds
            # Fall back to server setting if grace_period_seconds is not explicitly set
            if grace_period is None:
                grace_period = (
                    settings.server.concurrency.initial_deployment_lease_duration
                )

            lease = await lease_storage.create_lease(
                resource_ids=[deployment.concurrency_limit_id],
                metadata=ConcurrencyLimitLeaseMetadata(
                    slots=1,
                ),
                ttl=datetime.timedelta(seconds=grace_period),
            )
            proposed_state.state_details.deployment_concurrency_lease_id = lease.id
            self._acquired_deployment_concurrency_limit_id = (
                deployment.concurrency_limit_id
            )
            self._acquired_deployment_concurrency_lease_id = lease.id

        else:
            concurrency_options = (
                deployment.concurrency_options
                or core.ConcurrencyOptions(
                    collision_strategy=core.ConcurrencyLimitStrategy.ENQUEUE
                )
            )

            if (
                concurrency_options.collision_strategy
                == core.ConcurrencyLimitStrategy.ENQUEUE
            ):
                settings = get_current_settings()
                await self.reject_transition(
                    state=states.Scheduled(
                        name="AwaitingConcurrencySlot",
                        scheduled_time=now("UTC")
                        + datetime.timedelta(
                            seconds=settings.server.deployments.concurrency_slot_wait_seconds
                        ),
                    ),
                    reason="Deployment concurrency limit reached.",
                )
            elif (
                concurrency_options.collision_strategy
                == core.ConcurrencyLimitStrategy.CANCEL_NEW
            ):
                await self.reject_transition(
                    state=states.Cancelled(
                        message="Deployment concurrency limit reached."
                    ),
                    reason="Deployment concurrency limit reached.",
                )

    async def cleanup(  # type: ignore
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: FlowOrchestrationContext,
    ) -> None:
        concurrency_limit_id = self._acquired_deployment_concurrency_limit_id
        lease_id = self._acquired_deployment_concurrency_lease_id
        if not context.session or not concurrency_limit_id:
            return

        if lease_id:
            await _release_concurrency_lease(
                session=context.session,
                lease_id=lease_id,
                fallback_concurrency_limit_ids=[concurrency_limit_id],
            )
            if validated_state:
                validated_state.state_details.deployment_concurrency_lease_id = None
        else:
            slots_released = await concurrency_limits_v2.bulk_decrement_active_slots(
                session=context.session,
                concurrency_limit_ids=[concurrency_limit_id],
                slots=1,
            )
            if not slots_released:
                raise RuntimeError(
                    "Failed to release deployment concurrency slots during cleanup"
                )


_LEASE_EXPIRY_REJECTION_REASON = (
    "Deployment concurrency limit reached after lease expiry."
)
_RUNTIME_DEPLOYMENT_LEASE_DURATION = 300


class ValidateDeploymentConcurrencyAtRunning(FlowRunOrchestrationRule):
    """
    Validates and renews deployment concurrency leases at the PENDING→RUNNING
    and RUNNING→RUNNING transitions.

    This prevents concurrency violations that occur when the lease reaper reclaims slots
    from PENDING flows and allows restarted RUNNING flows to renew or reacquire leases.
    Without this validation, a flow can lose its slot while provisioning
    infrastructure and still transition to RUNNING, violating the concurrency limit.
    """

    FROM_STATES = {states.StateType.PENDING, states.StateType.RUNNING}
    TO_STATES = {states.StateType.RUNNING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        # Copy lease ID to proposed state to maintain it through the transition
        lease_id = initial_state.state_details.deployment_concurrency_lease_id
        proposed_state.state_details.deployment_concurrency_lease_id = lease_id

        if not lease_id:
            return

        # Only validate leases for clients that can maintain them (3.4.11+)
        # Older clients don't renew leases, so validating would cause false failures
        client_version = context.client_version or Version("2.0.0")
        if isinstance(client_version, str):
            client_version = Version(client_version)
        if client_version < MIN_CLIENT_VERSION_FOR_CONCURRENCY_LIMIT_LEASING:
            return

        # Need deployment context to validate and potentially re-acquire slots
        if (
            not context.session
            or not isinstance(context, FlowOrchestrationContext)
            or not context.run.deployment_id
        ):
            return

        deployment = await deployments.read_deployment(
            session=context.session,
            deployment_id=context.run.deployment_id,
        )

        if not deployment or not deployment.global_concurrency_limit:
            return

        concurrency_options = deployment.concurrency_options
        if concurrency_options is not None:
            if isinstance(concurrency_options, dict):
                concurrency_options = core.ConcurrencyOptions.model_validate(
                    concurrency_options
                )
            grace_period = concurrency_options.grace_period_seconds
        else:
            grace_period = None

        # Fall back to server setting if grace_period_seconds is not explicitly set
        if grace_period is None:
            settings = get_current_settings()
            grace_period = settings.server.concurrency.initial_deployment_lease_duration

        # Attempt atomic renewal to prevent race conditions where the lease
        # exists but hasn't expired yet. Ensure RUNNING -> RUNNING transitions
        # renew to at least the engine's 300s runtime lease duration so an
        # external state update racing an engine renewal cannot shorten the
        # lease deadline via a stale read_lease snapshot.
        lease_ttl_seconds = grace_period
        if initial_state.type == states.StateType.RUNNING:
            lease_ttl_seconds = max(
                lease_ttl_seconds, _RUNTIME_DEPLOYMENT_LEASE_DURATION
            )
        lease_ttl = datetime.timedelta(seconds=lease_ttl_seconds)
        lease_storage = get_concurrency_lease_storage()
        if initial_state.type == states.StateType.RUNNING:
            existing_lease = await lease_storage.read_lease(lease_id=lease_id)
            if existing_lease is not None:
                expiration = existing_lease.expiration
                if expiration.tzinfo is None:
                    expiration = expiration.replace(tzinfo=datetime.timezone.utc)
                remaining = expiration - now("UTC")
                if remaining > lease_ttl:
                    lease_ttl = remaining

        renewed = await lease_storage.renew_lease(
            lease_id=lease_id,
            ttl=lease_ttl,
        )

        if renewed:
            return

        # Lease was reaped or lost - attempt re-acquisition for resilience.
        # On RUNNING -> RUNNING for a dedicated deployment limit, reuse an
        # orphaned SQL slot retained by this run before incrementing
        # active_slots so lost-lease restarts do not leak capacity. Shared
        # global limits can hold unleased public API slots, so they must go
        # through normal atomic increment.
        reused_retained_slot = False
        slots_acquired = False
        if initial_state.type == states.StateType.RUNNING:
            db = provide_database_interface()
            limit_row = (
                await context.session.execute(
                    sa.select(
                        db.ConcurrencyLimitV2.active,
                        db.ConcurrencyLimitV2.limit,
                        db.ConcurrencyLimitV2.name,
                        concurrency_limits_v2.active_slots_after_decay(db).label(
                            "effective_active_slots"
                        ),
                    )
                    .where(db.ConcurrencyLimitV2.id == deployment.concurrency_limit_id)
                    .with_for_update()
                )
            ).one_or_none()
            if (
                limit_row is not None
                and limit_row.active
                and await _is_dedicated_deployment_limit(
                    session=context.session,
                    deployment=deployment,
                    limit_name=limit_row.name,
                )
            ):
                accounted_slots = await _count_accounted_slots(
                    session=context.session,
                    limit_id=deployment.concurrency_limit_id,
                    excluded_run_id=context.run.id,
                )
                if (
                    limit_row.effective_active_slots > accounted_slots
                    and accounted_slots < limit_row.limit
                ):
                    reused_retained_slot = True
                    slots_acquired = True

        if not slots_acquired:
            slots_acquired = await concurrency_limits_v2.bulk_increment_active_slots(
                session=context.session,
                concurrency_limit_ids=[deployment.concurrency_limit_id],
                slots=1,
            )

        if slots_acquired:
            # Slot available - create new lease and continue. This provides
            # resilience when a flow's lease expires but no other flows are competing
            await (
                context.session.flush()
            )  # Ensure DB update is visible before creating lease
            try:
                new_lease = await lease_storage.create_lease(
                    resource_ids=[deployment.concurrency_limit_id],
                    ttl=datetime.timedelta(seconds=grace_period),
                    metadata=ConcurrencyLimitLeaseMetadata(
                        slots=1,
                        holder=ConcurrencyLeaseHolder(
                            type="flow_run", id=str(context.run.id)
                        ),
                    ),
                )
                proposed_state.state_details.deployment_concurrency_lease_id = (
                    new_lease.id
                )
                return
            except Exception:
                # Lease creation failed - release the slot only if we incremented it
                if not reused_retained_slot:
                    await concurrency_limits_v2.bulk_decrement_active_slots(
                        session=context.session,
                        concurrency_limit_ids=[deployment.concurrency_limit_id],
                        slots=1,
                    )
                raise

        # No slots available. Must cancel because infrastructure is already
        # provisioned and we cannot reschedule at this point
        await self.reject_transition(
            state=states.Cancelled(
                message="Deployment concurrency slot lost during provisioning - "
                "no slots available to continue execution"
            ),
            reason=_LEASE_EXPIRY_REJECTION_REASON,
        )


class RemoveDeploymentConcurrencyLeaseForOldClientVersions(FlowRunOrchestrationRule):
    """
    Removes a deployment concurrency lease if the client version is less than the minimum version for leasing.
    """

    FROM_STATES = {states.StateType.PENDING}
    TO_STATES = {states.StateType.RUNNING, states.StateType.CANCELLING}

    async def after_transition(
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if not initial_state or (
            context.client_version
            and Version(context.client_version)
            >= MIN_CLIENT_VERSION_FOR_CONCURRENCY_LIMIT_LEASING
        ):
            return

        if lease_id := initial_state.state_details.deployment_concurrency_lease_id:
            if context.session is not None and context.run.deployment_id is not None:
                deployment = await deployments.read_deployment(
                    session=context.session,
                    deployment_id=context.run.deployment_id,
                )
                if (
                    deployment is not None
                    and deployment.concurrency_limit_id is not None
                ):
                    db = provide_database_interface()
                    await context.session.execute(
                        sa.select(db.ConcurrencyLimitV2.id)
                        .where(
                            db.ConcurrencyLimitV2.id == deployment.concurrency_limit_id
                        )
                        .with_for_update()
                    )
            lease_storage = get_concurrency_lease_storage()
            await lease_storage.revoke_lease(
                lease_id=lease_id,
            )
            if context.run.state is not None:
                context.run.state.state_details = (
                    context.run.state.state_details.model_copy(
                        update={"deployment_concurrency_lease_id": None}
                    )
                )
                if context.session is not None:
                    await context.session.flush()
            if validated_state is not None:
                validated_state.state_details = (
                    validated_state.state_details.model_copy(
                        update={"deployment_concurrency_lease_id": None}
                    )
                )


class ReleaseFlowConcurrencySlots(FlowRunUniversalTransform):
    """
    Releases deployment concurrency slots held by a flow run.

    This rule releases a concurrency slot for a deployment when a flow run
    transitions out of the Pending, Running or Cancelling state, or out of a
    blocking pause that holds a deployment concurrency lease.
    """

    async def after_transition(
        self,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if self.nullified_transition():
            return

        initial_state_type = (
            context.initial_state.type if context.initial_state else None
        )
        proposed_state_type = (
            context.proposed_state.type if context.proposed_state else None
        )

        # Check if the transition is valid for releasing concurrency slots.
        # This should happen within `after_transition` because BaseUniversalTransforms
        # don't know how to "fizzle" themselves if they encounter a transition that
        # shouldn't apply to them, even if they use FROM_STATES and TO_STATES.
        if not (
            (
                initial_state_type
                in {
                    states.StateType.RUNNING,
                    states.StateType.CANCELLING,
                    states.StateType.PENDING,
                }
                or _is_leased_blocking_pause(context.initial_state)
            )
            and proposed_state_type
            not in {
                states.StateType.PENDING,
                states.StateType.RUNNING,
                states.StateType.CANCELLING,
            }
        ):
            return

        # `RetryFailedFlows` rejects a failed transition into `AwaitingRetry`
        # when the run retries in the same process: the engine keeps renewing
        # its concurrency lease across the retry delay, so the run keeps its
        # slot. Revoking the lease here would fail the engine's next renewal
        # and cancel the run mid-retry. An `AwaitingRetry` state proposed
        # directly (for example a SIGTERM reschedule) leaves the process, so
        # its slot is still released.
        if (
            proposed_state_type == states.StateType.SCHEDULED
            and context.proposed_state
            and context.proposed_state.name == "AwaitingRetry"
            and context.response_status == SetStateStatus.REJECT
        ):
            return

        # A blocking pause keeps the process alive and the engine keeps
        # renewing its lease while it waits for the run to resume, so the run
        # keeps its slot. Revoking the lease here would fail the engine's next
        # renewal and cancel the paused run. A reschedule-style pause
        # (`suspend_flow_run`) exits the process, so its slot is released. So
        # is the slot of a run whose lease is already gone (for example, one
        # revoked for an old client), so that a paused run holds its slot only
        # through a live lease.
        if (
            proposed_state_type == states.StateType.PAUSED
            and context.proposed_state
            and not context.proposed_state.state_details.pause_reschedule
            and context.initial_state
            and (
                lease_id
                := context.initial_state.state_details.deployment_concurrency_lease_id
            )
            and await get_concurrency_lease_storage().read_lease(lease_id=lease_id)
        ):
            return

        # `ValidateDeploymentConcurrencyAtRunning` rejects to `CANCELLED`
        # after finding the lease missing and no free capacity. Skip the
        # missing-lease fallback when existing leases and other unleased active
        # runs already account for `active_slots`, while still releasing
        # orphaned slots left behind if lease storage lost records across a
        # restart.
        if (
            context.response_status == SetStateStatus.REJECT
            and isinstance(context.response_details, StateRejectDetails)
            and context.response_details.reason == _LEASE_EXPIRY_REJECTION_REASON
        ):
            if not context.session or not context.run.deployment_id:
                return
            deployment = await deployments.read_deployment(
                session=context.session,
                deployment_id=context.run.deployment_id,
            )
            if not deployment or not deployment.concurrency_limit_id:
                return
            db = provide_database_interface()
            limit_row = (
                await context.session.execute(
                    sa.select(
                        db.ConcurrencyLimitV2.name,
                        db.ConcurrencyLimitV2.active_slots,
                    )
                    .where(db.ConcurrencyLimitV2.id == deployment.concurrency_limit_id)
                    .with_for_update()
                )
            ).one_or_none()
            if limit_row is None:
                return
            if not await _is_dedicated_deployment_limit(
                session=context.session,
                deployment=deployment,
                limit_name=limit_row.name,
            ):
                return
            accounted_slots = await _count_accounted_slots(
                session=context.session,
                limit_id=deployment.concurrency_limit_id,
                excluded_run_id=context.run.id,
            )
            if accounted_slots >= limit_row.active_slots:
                return

        if not context.session or not context.run.deployment_id:
            return

        if (
            context.run.empirical_policy is not None
            and context.run.empirical_policy.retry_type == "in_process"
        ):
            updated_policy = context.run.empirical_policy.model_dump()
            updated_policy["retry_type"] = (
                "reschedule"
                if proposed_state_type == states.StateType.SCHEDULED
                else None
            )
            context.run.empirical_policy = core.FlowRunPolicy(**updated_policy)
            await context.session.flush()

        if (
            context.initial_state
            and context.initial_state.state_details.deployment_concurrency_lease_id
        ):
            # A paused run holds its slot only through a live lease. A missing
            # lease was released when the run paused or when the lease expired.
            if _is_leased_blocking_pause(context.initial_state):
                await _release_concurrency_lease_on_commit(
                    session=context.session,
                    lease_id=context.initial_state.state_details.deployment_concurrency_lease_id,
                )
                return

            fallback_concurrency_limit_ids = None
            deployment = await deployments.read_deployment(
                session=context.session,
                deployment_id=context.run.deployment_id,
            )
            if deployment and deployment.concurrency_limit_id:
                fallback_concurrency_limit_ids = [deployment.concurrency_limit_id]

            await _release_concurrency_lease(
                session=context.session,
                lease_id=context.initial_state.state_details.deployment_concurrency_lease_id,
                fallback_concurrency_limit_ids=fallback_concurrency_limit_ids,
            )
            return

        deployment = await deployments.read_deployment(
            session=context.session,
            deployment_id=context.run.deployment_id,
        )
        if not deployment or not deployment.concurrency_limit_id:
            return

        slots_released = await concurrency_limits_v2.bulk_decrement_active_slots(
            session=context.session,
            concurrency_limit_ids=[deployment.concurrency_limit_id],
            slots=1,
        )
        if not slots_released:
            raise RuntimeError("Failed to release deployment concurrency slots")


class CacheInsertion(TaskRunOrchestrationRule):
    """
    Caches completed states with cache keys after they are validated.
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.COMPLETED}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if proposed_state is None:
            return

        settings = get_current_settings()
        cache_key = proposed_state.state_details.cache_key
        if cache_key and len(cache_key) > settings.server.tasks.max_cache_key_length:
            await self.reject_transition(
                state=proposed_state,
                reason=f"Cache key exceeded maximum allowed length of {settings.server.tasks.max_cache_key_length} characters.",
            )
            return

    @db_injector
    async def after_transition(
        self,
        db: PrefectDBInterface,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if not validated_state or not context.session:
            return

        cache_key = validated_state.state_details.cache_key
        if cache_key:
            new_cache_item = db.TaskRunStateCache(
                cache_key=cache_key,
                cache_expiration=validated_state.state_details.cache_expiration,
                task_run_state_id=validated_state.id,
            )
            context.session.add(new_cache_item)


class CacheRetrieval(TaskRunOrchestrationRule):
    """
    Rejects running states if a completed state has been cached.

    This rule rejects transitions into a running state with a cache key if the key
    has already been associated with a completed state in the cache table. The client
    will be instructed to transition into the cached completed state instead.
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.RUNNING}

    @db_injector
    async def before_transition(
        self,
        db: PrefectDBInterface,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if not proposed_state:
            return

        cache_key = proposed_state.state_details.cache_key
        if cache_key and not proposed_state.state_details.refresh_cache:
            # Check for cached states matching the cache key
            cached_state_id = (
                select(db.TaskRunStateCache.task_run_state_id)
                .where(
                    sa.and_(
                        db.TaskRunStateCache.cache_key == cache_key,
                        sa.or_(
                            db.TaskRunStateCache.cache_expiration.is_(None),
                            db.TaskRunStateCache.cache_expiration > now("UTC"),
                        ),
                    ),
                )
                .order_by(db.TaskRunStateCache.created.desc())
                .limit(1)
            ).scalar_subquery()
            query = select(db.TaskRunState).where(db.TaskRunState.id == cached_state_id)
            cached_state = (await context.session.execute(query)).scalar()
            if cached_state:
                new_state = cached_state.as_state().fresh_copy()
                new_state.name = "Cached"
                await self.reject_transition(
                    state=new_state, reason="Retrieved state from cache"
                )


class RetryFailedFlows(FlowRunOrchestrationRule):
    """
    Rejects failed states and schedules a retry if the retry limit has not been reached.

    This rule rejects transitions into a failed state if `retries` has been
    set and the run count has not reached the specified limit. The client will be
    instructed to transition into a scheduled state to retry flow execution.
    """

    FROM_STATES = {StateType.RUNNING}
    TO_STATES = {StateType.FAILED}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        run_settings = context.run_settings
        run_count = context.run.run_count

        if run_settings.retries is None or run_count > run_settings.retries:
            # Clear retry type to allow for future infrastructure level retries (e.g. via the UI)
            updated_policy = context.run.empirical_policy.model_dump()
            updated_policy["retry_type"] = None
            context.run.empirical_policy = core.FlowRunPolicy(**updated_policy)

            return  # Retry count exceeded, allow transition to failed

        scheduled_start_time = now("UTC") + datetime.timedelta(
            seconds=run_settings.retry_delay or 0
        )

        # support old-style flow run retries for older clients
        # older flow retries require us to loop over failed tasks to update their state
        # this is not required after API version 0.8.3
        api_version = context.parameters.get("api-version", None)
        if api_version and api_version < Version("0.8.3"):
            failed_task_runs = await models.task_runs.read_task_runs(
                context.session,
                flow_run_filter=filters.FlowRunFilter(
                    id=filters.FlowRunFilterId(any_=[context.run.id])
                ),
                task_run_filter=filters.TaskRunFilter(
                    state=filters.TaskRunFilterState(
                        type=filters.TaskRunFilterStateType(any_=[StateType.FAILED])
                    )
                ),
            )
            for run in failed_task_runs:
                await models.task_runs.set_task_run_state(
                    context.session,
                    run.id,
                    state=states.AwaitingRetry(scheduled_time=scheduled_start_time),
                    force=True,
                )
                # Reset the run count so that the task run retries still work correctly
                run.run_count = 0

        # Reset pause metadata on retry
        # Pauses as a concept only exist after API version 0.8.4
        api_version = context.parameters.get("api-version", None)
        if api_version is None or api_version >= Version("0.8.4"):
            updated_policy = context.run.empirical_policy.model_dump()
            updated_policy["resuming"] = False
            updated_policy["pause_keys"] = set()
            updated_policy["retry_type"] = "in_process"
            context.run.empirical_policy = core.FlowRunPolicy(**updated_policy)

        # Generate a new state for the flow
        retry_state = states.AwaitingRetry(
            scheduled_time=scheduled_start_time,
            message=proposed_state.message,
            data=proposed_state.data,
        )
        # Carry the deployment concurrency lease forward so the run keeps
        # renewing and eventually releasing it across the in-process retry.
        retry_state.state_details.deployment_concurrency_lease_id = (
            initial_state.state_details.deployment_concurrency_lease_id
        )
        await self.reject_transition(state=retry_state, reason="Retrying")


class RetryFailedTasks(TaskRunOrchestrationRule):
    """
    Rejects failed states and schedules a retry if the retry limit has not been reached.

    This rule rejects transitions into a failed state if `retries` has been
    set, the run count has not reached the specified limit, and the client
    asserts it is a retriable task run. The client will be instructed to
    transition into a scheduled state to retry task execution.
    """

    FROM_STATES = {StateType.RUNNING}
    TO_STATES = {StateType.FAILED}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        run_settings = context.run_settings
        run_count = context.run.run_count
        delay = run_settings.retry_delay

        if isinstance(delay, list):
            base_delay = delay[min(run_count - 1, len(delay) - 1)]
        else:
            base_delay = delay or 0

        # guard against negative relative jitter inputs; also guard against
        # base_delay == 0: clamped_poisson_interval(0, ...) divides by zero.
        if run_settings.retry_jitter_factor and base_delay > 0:
            delay = clamped_poisson_interval(
                base_delay, clamping_factor=run_settings.retry_jitter_factor
            )
        else:
            delay = base_delay

        # set by user to conditionally retry a task using @task(retry_condition_fn=...)
        if getattr(proposed_state.state_details, "retriable", True) is False:
            return

        if run_settings.retries is not None and run_count <= run_settings.retries:
            retry_state = states.AwaitingRetry(
                scheduled_time=now("UTC") + datetime.timedelta(seconds=delay),
                message=proposed_state.message,
                data=proposed_state.data,
            )
            await self.reject_transition(state=retry_state, reason="Retrying")


class EnqueueScheduledTasks(TaskRunOrchestrationRule):
    """
    Enqueues background task runs when they are scheduled
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.SCHEDULED}

    async def after_transition(
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if not validated_state:
            # Only if the transition was valid
            return

        if not validated_state.state_details.deferred:
            # Only for tasks that are deferred
            return

        task_run: core.TaskRun = core.TaskRun.model_validate(context.run)
        queue: TaskQueue = TaskQueue.for_key(task_run.task_key)

        if validated_state.name == "AwaitingRetry":
            await queue.retry(task_run)
        else:
            await queue.enqueue(task_run)


class RenameReruns(GenericOrchestrationRule):
    """
    Name the states if they have run more than once.

    In the special case where the initial state is an "AwaitingRetry" scheduled state,
    the proposed state will be renamed to "Retrying" instead.
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.RUNNING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[
            orm_models.Run, core.TaskRunPolicy | core.FlowRunPolicy
        ],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        run_count = context.run.run_count
        if run_count > 0:
            if initial_state.name == "AwaitingRetry":
                await self.rename_state("Retrying")
            else:
                await self.rename_state("Rerunning")


class CopyScheduledTime(
    BaseOrchestrationRule[orm_models.Run, Union[core.TaskRunPolicy, core.FlowRunPolicy]]
):
    """
    Ensures scheduled time is copied from scheduled states to pending states.

    If a new scheduled time has been proposed on the pending state, the scheduled time
    on the scheduled state will be ignored.
    """

    FROM_STATES = {StateType.SCHEDULED}
    TO_STATES = {StateType.PENDING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[
            orm_models.Run, core.TaskRunPolicy | core.FlowRunPolicy
        ],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        if not proposed_state.state_details.scheduled_time:
            proposed_state.state_details.scheduled_time = (
                initial_state.state_details.scheduled_time
            )


class WaitForScheduledTime(
    BaseOrchestrationRule[orm_models.Run, Union[core.TaskRunPolicy, core.FlowRunPolicy]]
):
    """
    Prevents transitions to running states from happening too early.

    This rule enforces that all scheduled states will only start with the machine clock
    used by the Prefect REST API instance. This rule will identify transitions from scheduled
    states that are too early and nullify them. Instead, no state will be written to the
    database and the client will be sent an instruction to wait for `delay_seconds`
    before attempting the transition again.
    """

    FROM_STATES = {StateType.SCHEDULED, StateType.PENDING}
    TO_STATES = {StateType.RUNNING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[
            orm_models.Run, core.TaskRunPolicy | core.FlowRunPolicy
        ],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        scheduled_time = initial_state.state_details.scheduled_time
        if not scheduled_time:
            return

        # At this moment, we round delay to the nearest second as the API schema
        # specifies an integer return value.
        delay = scheduled_time - now("UTC")
        delay_seconds = math.floor(delay.total_seconds())
        delay_seconds += round(delay.microseconds / 1e6)
        if delay_seconds > 0:
            await self.delay_transition(
                delay_seconds, reason="Scheduled time is in the future"
            )


class CopyTaskParametersID(TaskRunOrchestrationRule):
    """
    Ensures a task's parameters ID is copied from Scheduled to Pending and from
    Pending to Running states.

    If a parameters ID has been included on the proposed state, the parameters ID
    on the initial state will be ignored.
    """

    FROM_STATES = {StateType.SCHEDULED, StateType.PENDING}
    TO_STATES = {StateType.PENDING, StateType.RUNNING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        if not proposed_state.state_details.task_parameters_id:
            proposed_state.state_details.task_parameters_id = (
                initial_state.state_details.task_parameters_id
            )


class HandlePausingFlows(FlowRunOrchestrationRule):
    """
    Governs runs attempting to enter a Paused/Suspended state
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.PAUSED}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if proposed_state is None:
            return

        verb = "suspend" if proposed_state.name == "Suspended" else "pause"

        if initial_state is None:
            await self.abort_transition(f"Cannot {verb} flows with no state.")
            return

        if not initial_state.is_running():
            await self.reject_transition(
                state=None,
                reason=f"Cannot {verb} flows that are not currently running.",
            )
            return

        self.key = proposed_state.state_details.pause_key
        if self.key is None:
            # if no pause key is provided, default to a UUID
            self.key = str(uuid4())

        pause_keys = context.run.empirical_policy.pause_keys or set()
        if self.key in pause_keys:
            await self.reject_transition(
                state=None, reason=f"This {verb} has already fired."
            )
            return

        if proposed_state.state_details.pause_reschedule:
            if context.run.parent_task_run_id:
                await self.abort_transition(
                    reason=f"Cannot {verb} subflows.",
                )
                return

            if context.run.deployment_id is None:
                await self.abort_transition(
                    reason=f"Cannot {verb} flows without a deployment.",
                )
                return

    async def after_transition(
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        updated_policy = context.run.empirical_policy.model_dump()
        updated_policy["pause_keys"].add(self.key)
        context.run.empirical_policy = core.FlowRunPolicy(**updated_policy)

        # The pause key has not fired on this attempt, so any input stored under
        # its keyset belongs to an earlier attempt and must not be reused.
        run_input_keyset = (
            validated_state.state_details.run_input_keyset
            if validated_state is not None
            else None
        )
        if run_input_keyset:
            for key in run_input_keyset.values():
                await models.flow_run_input.delete_flow_run_input(
                    session=context.session, flow_run_id=context.run.id, key=key
                )


class HandleResumingPausedFlows(FlowRunOrchestrationRule):
    """
    Governs runs attempting to leave a Paused state.
    """

    FROM_STATES = {StateType.PAUSED}
    TO_STATES = ALL_ORCHESTRATION_STATES

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        if not (
            proposed_state
            and (
                proposed_state.is_running()
                or proposed_state.is_scheduled()
                or proposed_state.is_cancelling()
                or proposed_state.is_final()
            )
        ):
            await self.reject_transition(
                state=None,
                reason=(
                    f"This run cannot transition to the {proposed_state.type} state"
                    f" from the {initial_state.type} state."
                ),
            )
            return

        verb = "suspend" if proposed_state.name == "Suspended" else "pause"

        display_state_name = (
            proposed_state.name.lower()
            if proposed_state.name
            else proposed_state.type.value.lower()
        )

        if initial_state.state_details.pause_reschedule:
            if not context.run.deployment_id:
                await self.reject_transition(
                    state=None,
                    reason=(
                        f"Cannot reschedule a {display_state_name} flow run"
                        " without a deployment."
                    ),
                )
                return

        if proposed_state.is_cancelling():
            # A blocking pause keeps the process alive; cancellation must still
            # reach the worker even after the pause deadline has elapsed.
            return

        pause_timeout = initial_state.state_details.pause_timeout
        if pause_timeout and pause_timeout < now("UTC"):
            pause_timeout_failure = states.Failed(
                message=(f"The flow was {display_state_name} and never resumed."),
            )
            await self.reject_transition(
                state=pause_timeout_failure,
                reason=f"The flow run {verb} has timed out and can no longer resume.",
            )
            return

    async def after_transition(
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        updated_policy = context.run.empirical_policy.model_dump()

        api_version = context.parameters.get("api-version", None)
        if (
            initial_state is not None
            and not initial_state.state_details.pause_reschedule
            and validated_state is not None
            and validated_state.is_scheduled()
            and (api_version is None or api_version >= Version("0.8.4"))
        ):
            # A blocking pause is resumed in-process, so leaving it for a
            # scheduled state means the run will start a new attempt from the
            # beginning (e.g. the process was terminated and rescheduled).
            # Reset pause metadata so that pauses fire again on the new attempt.
            # Reschedule-style pauses keep their keys so already-fired pauses
            # are skipped when the run resumes from the top.
            updated_policy["resuming"] = False
            updated_policy["pause_keys"] = set()
            updated_policy["retry_type"] = "reschedule"
        elif validated_state is not None and validated_state.is_scheduled():
            # The run resumes from the top in a new process; the flag tells
            # `IncrementFlowRunCount` that its next `Running` state continues
            # the current attempt. A blocking pause resumed with `Running` is
            # handled there directly, and leaving the flag set on any other
            # state would make the next attempt skip its run count increment.
            updated_policy["resuming"] = True

        context.run.empirical_policy = core.FlowRunPolicy(**updated_policy)


class UpdateFlowRunTrackerOnTasks(TaskRunOrchestrationRule):
    """
    Tracks the flow run attempt a task run state is associated with.
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.RUNNING}

    async def after_transition(
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if context.run.flow_run_id is not None:
            self.flow_run: orm_models.FlowRun | None = await context.flow_run()
            if self.flow_run:
                context.run.flow_run_run_count = self.flow_run.run_count
            else:
                raise ObjectNotFoundError(
                    (
                        "Unable to read flow run associated with task run:"
                        f" {context.run.id}, this flow run might have been deleted"
                    ),
                )


class HandleTaskTerminalStateTransitions(TaskRunOrchestrationRule):
    """
    We do not allow tasks to leave terminal states if:
    - The task is completed and has a persisted result
    - The task is going to CANCELLING / PAUSED / CRASHED

    We reset the run count when a task leaves a terminal state for a non-terminal state
    which resets task run retries; this is particularly relevant for flow run retries.
    """

    FROM_STATES: set[states.StateType | None] = TERMINAL_STATES  # pyright: ignore[reportAssignmentType] technically TERMINAL_STATES doesn't contain None
    TO_STATES: set[states.StateType | None] = ALL_ORCHESTRATION_STATES

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        self.original_run_count: int = context.run.run_count

        # Do not allow runs to be marked as crashed, paused, or cancelling if already terminal
        if proposed_state.type in {
            StateType.CANCELLING,
            StateType.PAUSED,
            StateType.CRASHED,
        }:
            await self.abort_transition(f"Run is already {initial_state.type.value}.")
            return

        # Only allow departure from a happily completed state if the result is not persisted
        if (
            initial_state.is_completed()
            and initial_state.data
            and initial_state.data.get("type") != "unpersisted"
        ):
            await self.reject_transition(None, "This run is already completed.")
            return

        if not proposed_state.is_final():
            # Reset run count to reset retries
            context.run.run_count = 0

        # Change the name of the state to retrying if its a flow run retry
        if proposed_state.is_running() and context.run.flow_run_id is not None:
            self.flow_run: orm_models.FlowRun | None = await context.flow_run()
            if self.flow_run is not None:
                flow_retrying = context.run.flow_run_run_count < self.flow_run.run_count
                if flow_retrying:
                    await self.rename_state("Retrying")

    async def cleanup(
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        # reset run count
        context.run.run_count = self.original_run_count


class HandleFlowTerminalStateTransitions(FlowRunOrchestrationRule):
    """
    We do not allow flows to leave terminal states if:
    - The flow is completed and has a persisted result
    - The flow is going to CANCELLING / PAUSED / CRASHED
    - The flow is going to scheduled and has no deployment

    We reset the pause metadata when a flow leaves a terminal state for a non-terminal
    state. This resets pause behavior during manual flow run retries.
    """

    FROM_STATES: set[states.StateType | None] = TERMINAL_STATES  # pyright: ignore[reportAssignmentType] technically TERMINAL_STATES doesn't contain None
    TO_STATES: set[states.StateType | None] = ALL_ORCHESTRATION_STATES

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        self.original_flow_policy: dict[str, Any] = (
            context.run.empirical_policy.model_dump()
        )

        # Do not allow runs to be marked as crashed, paused, or cancelling if already terminal
        if proposed_state.type in {
            StateType.CANCELLING,
            StateType.PAUSED,
            StateType.CRASHED,
        }:
            await self.abort_transition(
                f"Run is already in terminal state {initial_state.type.value}."
            )
            return

        # Only allow departure from a happily completed state if the result is not
        # persisted and the a rerun is being proposed
        if (
            initial_state.is_completed()
            and not proposed_state.is_final()
            and initial_state.data
            and _has_persisted_result(initial_state.data)
        ):
            await self.reject_transition(None, "Run is already COMPLETED.")
            return

        # Prevent COMPLETED → COMPLETED transitions that would discard result data.
        # See https://github.com/PrefectHQ/prefect/issues/21955
        if (
            initial_state.is_completed()
            and proposed_state.is_completed()
            and initial_state.data
            and _has_persisted_result(initial_state.data)
            and not _has_persisted_result(proposed_state.data)
        ):
            await self.reject_transition(
                None,
                "Cannot overwrite a COMPLETED state that carries persisted result "
                "data with one that does not.",
            )
            return

        # Do not allows runs to be rescheduled without a deployment
        if proposed_state.is_scheduled() and not context.run.deployment_id:
            await self.abort_transition(
                "Cannot reschedule a run without an associated deployment."
            )
            return

        if not proposed_state.is_final():
            # Reset pause metadata when leaving a terminal state
            api_version = context.parameters.get("api-version", None)
            if api_version is None or api_version >= Version("0.8.4"):
                updated_policy = context.run.empirical_policy.model_dump()
                updated_policy["resuming"] = False
                updated_policy["pause_keys"] = set()
                if proposed_state.is_scheduled():
                    updated_policy["retry_type"] = "reschedule"
                else:
                    updated_policy["retry_type"] = None
                context.run.empirical_policy = core.FlowRunPolicy(**updated_policy)

    async def cleanup(
        self,
        initial_state: states.State[Any] | None,
        validated_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        context.run.empirical_policy = core.FlowRunPolicy(**self.original_flow_policy)


class RescheduleManualRetries(FlowRunUniversalTransform):
    """Let workers pick up forced retries after an in-process attempt has ended.

    Forced retries skip `HandleFlowTerminalStateTransitions`, so the pause metadata
    is also reset here. Only do this when leaving a terminal state since a scheduled
    run may still be waiting to retry in its original process.
    """

    async def after_transition(
        self,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if (
            context.initial_state_type in TERMINAL_STATES
            and context.validated_state_type == StateType.SCHEDULED
        ):
            updated_policy = context.run.empirical_policy.model_dump()
            updated_policy["resuming"] = False
            updated_policy["pause_keys"] = set()
            # A retry via --entrypoint can run locally even if it has a work queue.
            if (
                context.run.deployment_id is not None
                and updated_policy["retry_type"] == "in_process"
            ):
                updated_policy["retry_type"] = "reschedule"
            context.run.empirical_policy = core.FlowRunPolicy(**updated_policy)


class PreventResultDataLoss(FlowRunOrchestrationRule):
    """Reject terminal-to-terminal transitions that would discard persisted result data.

    This is intentionally lightweight so it can be included in MinimalFlowPolicy
    (used by force=True transitions) without pulling in the full
    HandleFlowTerminalStateTransitions rule.

    See https://github.com/PrefectHQ/prefect/issues/21955
    """

    FROM_STATES: set[states.StateType | None] = TERMINAL_STATES  # pyright: ignore[reportAssignmentType]
    TO_STATES: set[states.StateType | None] = TERMINAL_STATES  # pyright: ignore[reportAssignmentType]

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        if (
            initial_state.is_completed()
            and proposed_state.is_completed()
            and initial_state.data
            and _has_persisted_result(initial_state.data)
            and not _has_persisted_result(proposed_state.data)
        ):
            await self.reject_transition(
                None,
                "Cannot overwrite a COMPLETED state that carries persisted result "
                "data with one that does not.",
            )
            return


class PreventPendingTransitions(GenericOrchestrationRule):
    """
    Prevents transitions to PENDING.

    This rule is only used for flow runs.

    This is intended to prevent race conditions during duplicate submissions of runs.
    Before a run is submitted to its execution environment, it should be placed in a
    PENDING state. If two workers attempt to submit the same run, one of them should
    encounter a PENDING -> PENDING transition and abort orchestration of the run.

    Similarly, if the execution environment starts quickly the run may be in a RUNNING
    state when the second worker attempts the PENDING transition. We deny these state
    changes as well to prevent duplicate submission. If a run has transitioned to a
    RUNNING state a worker should not attempt to submit it again unless it has moved
    into a terminal state.

    COMPLETED, CANCELLING, and CANCELLED runs should not be allowed to transition to
    PENDING. Otherwise, a worker with a stale copy of a run could submit a run that
    has already finished. For re-runs of deployed runs, they should transition to
    SCHEDULED first. For re-runs of ad-hoc runs, they should transition directly to
    RUNNING.
    """

    FROM_STATES = {
        StateType.PENDING,
        StateType.CANCELLING,
        StateType.RUNNING,
        StateType.CANCELLED,
        StateType.COMPLETED,
    }
    TO_STATES = {StateType.PENDING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[
            orm_models.Run, Union[core.FlowRunPolicy, core.TaskRunPolicy]
        ],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        # Allow PENDING→PENDING transitions when the state name changes and
        # the proposed state is not the default "Pending" name. This enables
        # progression through named sub-states (e.g. Pending → Submitting →
        # InfrastructurePending) while still blocking a second worker from
        # re-proposing Pending after the run has already advanced.
        if (
            initial_state.type == StateType.PENDING
            and proposed_state.type == StateType.PENDING
            and initial_state.name != proposed_state.name
            and proposed_state.name != "Pending"
        ):
            # Carry forward state_details that were set by earlier
            # orchestration rules on the initial PENDING state.
            proposed_state.state_details.scheduled_time = (
                initial_state.state_details.scheduled_time
            )
            proposed_state.state_details.deployment_concurrency_lease_id = (
                initial_state.state_details.deployment_concurrency_lease_id
            )
            return

        await self.abort_transition(
            reason=(
                f"This run is in a {initial_state.type.name} state and cannot"
                " transition to a PENDING state."
            )
        )


class EnsureOnlyScheduledFlowsMarkedLate(FlowRunOrchestrationRule):
    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.SCHEDULED}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        marking_flow_late = (
            proposed_state.is_scheduled() and proposed_state.name == "Late"
        )
        if marking_flow_late:
            if not initial_state.is_scheduled():
                await self.reject_transition(
                    state=None, reason="Only scheduled flows can be marked late."
                )
            elif initial_state.name == "Late":
                await self.reject_transition(
                    state=None, reason="This flow run is already marked late."
                )


class EnforceDeploymentConcurrencyOnLate(FlowRunOrchestrationRule):
    """Enforce the CANCEL_NEW deployment concurrency strategy when marking runs late.

    When a flow run would be marked Late and its deployment uses the CANCEL_NEW
    collision strategy with a fully occupied concurrency limit, this rule rejects
    the Late transition and replaces it with a Cancelled state.

    This closes the gap where CANCEL_NEW is normally enforced at the * -> PENDING
    transition (by SecureFlowConcurrencySlots), but runs that never reach PENDING
    because they go late would accumulate in a Late state instead of being cancelled.
    """

    FROM_STATES = {StateType.SCHEDULED}
    TO_STATES = {StateType.SCHEDULED}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        if not (proposed_state.is_scheduled() and proposed_state.name == "Late"):
            return

        if not context.run.deployment_id:
            return

        deployment = await deployments.read_deployment(
            session=context.session,
            deployment_id=context.run.deployment_id,
        )
        if not deployment or not deployment.concurrency_limit_id:
            return

        concurrency_options = deployment.concurrency_options
        if isinstance(concurrency_options, dict):
            concurrency_options = core.ConcurrencyOptions.model_validate(
                concurrency_options
            )
        if (
            not concurrency_options
            or concurrency_options.collision_strategy
            != core.ConcurrencyLimitStrategy.CANCEL_NEW
        ):
            return

        limit = deployment.global_concurrency_limit
        if not limit:
            return

        if limit.active_slots >= limit.limit:
            await self.reject_transition(
                state=states.Cancelled(message="Deployment concurrency limit reached."),
                reason=(
                    "Deployment concurrency limit is full and uses the"
                    " CANCEL_NEW strategy."
                ),
            )


class PreventRunningTasksFromStoppedFlows(TaskRunOrchestrationRule):
    """
    Prevents running tasks from stopped flows.

    A running state implies execution, but also the converse. This rule ensures that a
    flow's tasks cannot be run unless the flow is also running.
    """

    FROM_STATES = ALL_ORCHESTRATION_STATES
    TO_STATES = {StateType.RUNNING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        flow_run = await context.flow_run()
        if flow_run is not None:
            if flow_run.state is None:
                await self.abort_transition(
                    reason="The enclosing flow must be running to begin task execution."
                )
            elif flow_run.state.type == StateType.PAUSED:
                # Use the flow run's Paused state details to preserve data like
                # timeouts.
                paused_state = states.Paused(
                    name="NotReady",
                    pause_expiration_time=flow_run.state.state_details.pause_timeout,
                    reschedule=flow_run.state.state_details.pause_reschedule,
                )
                await self.reject_transition(
                    state=paused_state,
                    reason=(
                        "The flow is paused, new tasks can execute after resuming flow"
                        f" run: {flow_run.id}."
                    ),
                )
            elif not flow_run.state.type == StateType.RUNNING:
                # task runners should abort task run execution
                await self.abort_transition(
                    reason=(
                        "The enclosing flow must be running to begin task execution."
                    ),
                )


class EnforceCancellingToCancelledTransition(TaskRunOrchestrationRule):
    """
    Rejects transitions from Cancelling to any terminal state except for Cancelled.
    """

    FROM_STATES = {StateType.CANCELLING}
    TO_STATES = ALL_ORCHESTRATION_STATES - {StateType.CANCELLED}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.TaskRun, core.TaskRunPolicy],
    ) -> None:
        await self.reject_transition(
            state=None,
            reason=(
                "Cannot transition flows that are cancelling to a state other "
                "than Cancelled."
            ),
        )
        return


class BypassCancellingFlowRunsWithNoInfra(FlowRunOrchestrationRule):
    """Rejects transitions from Scheduled to Cancelling, and instead sets the state to Cancelled,
    if the flow run has no associated infrastructure process ID. Also Rejects transitions from
    Paused to Cancelling if the Paused state's details indicates the flow run has been suspended,
    exiting the flow and tearing down infra.

    The `Cancelling` state is used to clean up infrastructure. If there is not infrastructure
    to clean up, we can transition directly to `Cancelled`. Runs that are `Resuming` are in a
    `Scheduled` state that were previously `Suspended` and do not yet have infrastructure.

    Runs that are `AwaitingRetry` are a `Scheduled` state that may have associated infrastructure.
    """

    FROM_STATES = {StateType.SCHEDULED, StateType.PAUSED}
    TO_STATES = {StateType.CANCELLING}

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        if (
            initial_state.type == states.StateType.SCHEDULED
            and not context.run.infrastructure_pid
            or initial_state.name == "Resuming"
        ):
            await self.reject_transition(
                state=states.Cancelled(),
                reason="Scheduled flow run has no infrastructure to terminate.",
            )
        elif (
            initial_state.type == states.StateType.PAUSED
            and initial_state.state_details.pause_reschedule
        ):
            await self.reject_transition(
                state=states.Cancelled(),
                reason="Suspended flow run has no infrastructure to terminate.",
            )


class PreserveDeploymentConcurrencyLeaseId(FlowRunUniversalTransform):
    """
    Preserves the deployment concurrency lease ID across state transitions.

    Workers send deployment_concurrency_lease_id: null in the proposed state JSON
    body (e.g., for PENDING→PENDING(Submitting)). Pydantic v2 treats null JSON
    fields as explicitly set, so the lease ID would otherwise be silently dropped.
    This transform copies the lease ID forward whenever the initial state has one
    and the proposed state does not.
    """

    async def before_transition(
        self,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if context.initial_state is None or context.proposed_state is None:
            return
        lease_id = context.initial_state.state_details.deployment_concurrency_lease_id
        if (
            lease_id is not None
            and context.proposed_state.state_details.deployment_concurrency_lease_id
            is None
        ):
            context.proposed_state.state_details.deployment_concurrency_lease_id = (
                lease_id
            )


class PreventDuplicateTransitions(FlowRunOrchestrationRule):
    """
    Prevent duplicate transitions from being made right after one another.

    This rule allows for clients to set an optional transition_id on a state. If the
    run's next transition has the same transition_id, the transition will be
    rejected and the existing state will be returned.

    This allows for clients to make state transition requests without worrying about
    the following case:
    - A client making a state transition request
    - The server accepts transition and commits the transition
    - The client is unable to receive the response and retries the request
    """

    FROM_STATES: set[states.StateType | None] = ALL_ORCHESTRATION_STATES
    TO_STATES: set[states.StateType | None] = ALL_ORCHESTRATION_STATES

    async def before_transition(
        self,
        initial_state: states.State[Any] | None,
        proposed_state: states.State[Any] | None,
        context: OrchestrationContext[orm_models.FlowRun, core.FlowRunPolicy],
    ) -> None:
        if initial_state is None or proposed_state is None:
            return

        initial_transition_id = getattr(
            initial_state.state_details, "transition_id", None
        )
        proposed_transition_id = getattr(
            proposed_state.state_details, "transition_id", None
        )
        if (
            initial_transition_id is not None
            and proposed_transition_id is not None
            and initial_transition_id == proposed_transition_id
        ):
            await self.reject_transition(
                # state=None will return the initial (current) state
                state=None,
                reason="This run has already made this state transition.",
            )
