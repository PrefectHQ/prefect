import asyncio
from contextlib import asynccontextmanager
from logging import Logger
from types import TracebackType
from typing import Any, AsyncGenerator, Callable, Protocol

from docket import Docket, Worker

from prefect.logging import get_logger
from prefect.server.api.flow_runs import delete_flow_run_logs
from prefect.server.api.task_runs import delete_task_run_logs
from prefect.server.events.services import triggers as _triggers_module  # noqa: F401
from prefect.server.models.deployments import mark_deployments_ready
from prefect.server.models.work_queues import mark_work_queues_ready
from prefect.server.services.cancellation_cleanup import (
    cancel_child_task_runs,
    cancel_subflow_run,
    handle_cancelling_timeout,
)
from prefect.server.services.db_vacuum import (
    vacuum_events_with_retention_overrides,
    vacuum_old_events,
    vacuum_old_flow_runs,
    vacuum_orphaned_artifacts,
    vacuum_orphaned_logs,
    vacuum_stale_artifact_collections,
)
from prefect.server.services.late_runs import mark_flow_run_late
from prefect.server.services.pause_expirations import fail_expired_pause
from prefect.server.services.perpetual_services import (
    register_and_schedule_perpetual_services,
)
from prefect.server.services.repossessor import revoke_expired_lease

logger: Logger = get_logger(__name__)


class _ServicesContext(Protocol):
    """The event-consuming services context (e.g. `Service.running()`)."""

    async def __aenter__(self) -> Any: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


# Task functions to register with docket for background processing
task_functions: list[Callable[..., Any]] = [
    # Simple background tasks (from Alex's PR #19377)
    mark_work_queues_ready,
    mark_deployments_ready,
    delete_task_run_logs,
    delete_flow_run_logs,
    # Find-and-flood pattern tasks used by perpetual services
    handle_cancelling_timeout,
    cancel_child_task_runs,
    cancel_subflow_run,
    fail_expired_pause,
    mark_flow_run_late,
    revoke_expired_lease,
    vacuum_orphaned_logs,
    vacuum_orphaned_artifacts,
    vacuum_stale_artifact_collections,
    vacuum_old_flow_runs,
    vacuum_events_with_retention_overrides,
    vacuum_old_events,
]


@asynccontextmanager
async def background_worker(
    docket: Docket,
    ephemeral: bool = False,
    webserver_only: bool = False,
) -> AsyncGenerator[None, None]:
    worker_task: asyncio.Task[None] | None = None
    try:
        async with Worker(docket) as worker:
            # Register background task functions
            docket.register_collection(
                "prefect.server.api.background_workers:task_functions"
            )

            # Register and schedule enabled perpetual services
            await register_and_schedule_perpetual_services(
                docket, ephemeral=ephemeral, webserver_only=webserver_only
            )

            worker_started = False

            async def run_worker() -> None:
                nonlocal worker_started
                # Set synchronously before `run_forever` first suspends:
                # its prologue clears the worker's stopping/done events
                # before awaiting, so once this flag is set the graceful
                # `Worker` exit below is safe.
                worker_started = True
                await worker.run_forever()

            worker_task = asyncio.create_task(run_worker())
            try:
                yield
            finally:
                if not worker_started:
                    # Immediate exit: the task has not entered
                    # `run_forever` yet, so exiting the `Worker` context
                    # would tear down its stopping event and the task
                    # would then fail with `AttributeError` when it
                    # finally starts. Cancel it before it touches the
                    # worker instead; no jobs can be running yet.
                    worker_task.cancel()
                    await asyncio.gather(worker_task, return_exceptions=True)
            # Exiting the `Worker` context signals the loop to stop picking
            # up new jobs and waits for in-flight jobs to finish, so a job
            # that commits during shutdown (e.g. marking a run Late) still
            # completes instead of being cancelled mid-flight. Cancelling
            # a started `worker_task` first would race that drain.
    finally:
        if worker_task:
            try:
                await worker_task
            except asyncio.CancelledError:
                pass


@asynccontextmanager
async def background_worker_with_services(
    docket: Docket,
    services: _ServicesContext,
    ephemeral: bool = False,
    webserver_only: bool = False,
) -> AsyncGenerator[None, None]:
    """Run background jobs alongside the event-consuming services.

    Shutdown order matters: the background worker stops first and finishes
    its in-flight jobs, then any flow run state events those jobs deferred
    to after commit are published, and only then do the services that
    consume those events stop. Stopping the consumers first (or draining
    events before the jobs finish) loses events such as a `Late` transition
    committed by a job that completes during shutdown.

    Both the API server lifespan and `prefect server services start` run
    through here so the ordering cannot drift between them.
    """
    # Deferred to avoid a circular import at module load.
    from prefect.server.orchestration.instrumentation_policies import (
        drain_pending_flow_run_state_events,
    )

    async with services:
        try:
            async with background_worker(
                docket, ephemeral=ephemeral, webserver_only=webserver_only
            ):
                yield
        finally:
            # In a `finally` so an exceptional or cancelled exit still
            # publishes committed events after the worker stops but
            # before the consuming services exit.
            await drain_pending_flow_run_state_events()
