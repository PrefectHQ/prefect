"""Tests for the database vacuum docket task functions."""

from __future__ import annotations

import asyncio
import datetime
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from docket import Docket, Worker
from docket.dependencies import current_execution
from docket.execution import ExecutionState
from sqlalchemy.ext.asyncio import AsyncSession

from prefect._internal.testing import retry_asserts
from prefect.server import models, schemas
from prefect.server.database import (
    PrefectDBInterface,
    orm_models,
    provide_database_interface,
)
from prefect.server.database.configurations import (
    AioSqliteConfiguration,
    AsyncPostgresConfiguration,
)
from prefect.server.events.schemas.events import ReceivedEvent, Resource
from prefect.server.events.storage.database import write_events
from prefect.server.schemas.actions import LogCreate
from prefect.server.services import db_vacuum
from prefect.server.services.db_vacuum import (
    _maintenance_database_config,
    _maintenance_session,
    schedule_event_vacuum_tasks,
    schedule_orphan_vacuum_tasks,
    schedule_vacuum_tasks,
    vacuum_events_with_retention_overrides,
    vacuum_old_events,
    vacuum_old_flow_runs,
    vacuum_orphaned_artifacts,
    vacuum_orphaned_logs,
    vacuum_stale_artifact_collections,
)
from prefect.settings.context import get_current_settings
from prefect.types._datetime import now

pytestmark = pytest.mark.clear_db


@pytest.fixture(autouse=True)
def enable_db_vacuum(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable the vacuum service and set short retention for testing."""
    settings = get_current_settings()
    monkeypatch.setattr(
        settings.server.services.db_vacuum, "enabled", {"events", "flow_runs"}
    )
    monkeypatch.setattr(
        settings.server.services.db_vacuum,
        "retention_period",
        timedelta(days=1),
    )
    monkeypatch.setattr(settings.server.services.db_vacuum, "batch_size", 100)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

OLD = now("UTC") - timedelta(days=30)
RECENT = now("UTC") - timedelta(hours=1)


async def _create_flow_run(
    session,
    flow,
    *,
    state=None,
    end_time=None,
    parent_task_run_id=None,
):
    if state is None:
        state = schemas.states.Completed()
    flow_run = await models.flow_runs.create_flow_run(
        session=session,
        flow_run=schemas.core.FlowRun(
            flow_id=flow.id,
            state=state,
            end_time=end_time,
            parent_task_run_id=parent_task_run_id,
        ),
    )
    await session.commit()
    return flow_run


async def _clear_end_time(
    session, db: PrefectDBInterface, flow_run_id, *, state_timestamp
):
    """Simulate a terminal run that never ran on a server before 3.6.14."""
    await session.execute(
        sa.update(db.FlowRun)
        .where(db.FlowRun.id == flow_run_id)
        .values(start_time=None, end_time=None, state_timestamp=state_timestamp)
    )
    await session.commit()


async def _create_task_run(session, flow_run):
    task_run = await models.task_runs.create_task_run(
        session=session,
        task_run=schemas.actions.TaskRunCreate(
            flow_run_id=flow_run.id,
            task_key=f"task-{uuid.uuid4()}",
            dynamic_key="0",
        ),
    )
    await session.commit()
    return task_run


async def _create_log(session, flow_run_id=None, task_run_id=None):
    await models.logs.create_logs(
        session=session,
        logs=[
            LogCreate(
                name="prefect.test",
                level=20,
                message="test log",
                timestamp=now("UTC"),
                flow_run_id=flow_run_id,
                task_run_id=task_run_id,
            ),
        ],
    )
    await session.commit()


async def _create_artifact(session, flow_run_id=None, key=None):
    artifact = await models.artifacts.create_artifact(
        session=session,
        artifact=schemas.core.Artifact(
            key=key,
            data=1,
            flow_run_id=flow_run_id,
        ),
    )
    await session.commit()
    return artifact


async def _count(session, db: PrefectDBInterface, model) -> int:
    result = await session.execute(sa.select(sa.func.count(model.id)))
    return result.scalar_one()


async def _create_event(
    db: PrefectDBInterface,
    event_type: str,
    occurred: datetime.datetime,
) -> ReceivedEvent:
    """Create an event + its resource row in the database."""
    event = ReceivedEvent(
        occurred=occurred,
        event=event_type,
        resource=Resource.model_validate(
            {"prefect.resource.id": f"prefect.flow-run.{uuid.uuid4()}"}
        ),
        payload={},
        id=uuid.uuid4(),
    )
    async with db.session_context(begin_transaction=True) as session:
        await write_events(session, [event])
    return event


async def _count_events(db: PrefectDBInterface) -> int:
    async with db.session_context() as session:
        result = await session.execute(sa.select(sa.func.count(db.Event.id)))
        return result.scalar_one()


async def _count_event_resources(db: PrefectDBInterface) -> int:
    async with db.session_context() as session:
        result = await session.execute(sa.select(sa.func.count(db.EventResource.id)))
        return result.scalar_one()


# ---------------------------------------------------------------------------
# Test classes
# ---------------------------------------------------------------------------


class TestVacuumOldFlowRuns:
    async def test_deletes_old_completed_flow_runs(self, session, flow):
        """Old terminal flow runs should be deleted."""
        db = provide_database_interface()
        await _create_flow_run(session, flow, end_time=OLD)

        assert await _count(session, db, db.FlowRun) == 1
        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0

    async def test_preserves_recent_flow_runs(self, session, flow):
        """Flow runs within the retention period should not be deleted."""
        db = provide_database_interface()
        await _create_flow_run(session, flow, end_time=RECENT)

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 1

    async def test_preserves_running_flow_runs(self, session, flow):
        """Non-terminal flow runs should never be deleted."""
        db = provide_database_interface()
        await _create_flow_run(
            session,
            flow,
            state=schemas.states.Running(),
            end_time=None,
        )

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 1

    async def test_cascade_deletes_task_runs(self, session, flow):
        """Task runs belonging to a deleted flow run should be cascade-deleted."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=OLD)
        await _create_task_run(session, flow_run)

        assert await _count(session, db, db.TaskRun) == 1
        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0
            assert await _count(new_session, db, db.TaskRun) == 0

    async def test_subflow_cleaned_up_with_parent(self, session, flow):
        """Old subflows are cleaned up when their parent is deleted (same vacuum run)."""
        db = provide_database_interface()
        parent = await _create_flow_run(session, flow, end_time=OLD)
        parent_task = await _create_task_run(session, parent)

        # Subflow: old, terminal, has parent_task_run_id
        await _create_flow_run(
            session,
            flow,
            end_time=OLD,
            parent_task_run_id=parent_task.id,
        )

        assert await _count(session, db, db.FlowRun) == 2

        # Parent deletion cascades SET NULL on subflow's parent_task_run_id,
        # making it top-level. The batch loop's next iteration picks it up.
        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0

    async def test_recent_subflow_survives_parent_deletion(self, session, flow):
        """A recent subflow survives even after its parent is deleted."""
        db = provide_database_interface()
        parent = await _create_flow_run(session, flow, end_time=OLD)
        parent_task = await _create_task_run(session, parent)

        # Subflow: recent end_time, so not eligible for deletion
        subflow = await _create_flow_run(
            session,
            flow,
            end_time=RECENT,
            parent_task_run_id=parent_task.id,
        )

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            # Parent deleted, but subflow survives (too recent)
            result = await new_session.execute(
                sa.select(db.FlowRun).where(db.FlowRun.id == subflow.id)
            )
            remaining = result.scalar_one_or_none()
            assert remaining is not None
            assert remaining.parent_task_run_id is None  # SET NULL by cascade

    async def test_deletes_all_terminal_states(self, session, flow):
        """All terminal state types should be eligible for deletion."""
        db = provide_database_interface()
        for state_cls in (
            schemas.states.Completed,
            schemas.states.Failed,
            schemas.states.Cancelled,
            schemas.states.Crashed,
        ):
            await _create_flow_run(session, flow, state=state_cls(), end_time=OLD)

        assert await _count(session, db, db.FlowRun) == 4
        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0

    @pytest.mark.parametrize(
        "state_cls",
        [
            schemas.states.Completed,
            schemas.states.Failed,
            schemas.states.Cancelled,
            schemas.states.Crashed,
        ],
    )
    async def test_deletes_old_terminal_run_without_end_time(
        self, session, flow, state_cls
    ):
        """Terminal runs written before 3.6.14 without ever running have no
        `end_time` and are aged by when they entered their terminal state."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, state=state_cls())
        await _clear_end_time(session, db, flow_run.id, state_timestamp=OLD)
        await _create_log(session, flow_run_id=flow_run.id)

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0
            assert await _count(new_session, db, db.Log) == 0

    async def test_preserves_recent_terminal_run_without_end_time(self, session, flow):
        db = provide_database_interface()
        flow_run = await _create_flow_run(
            session, flow, state=schemas.states.Cancelled()
        )
        await _clear_end_time(session, db, flow_run.id, state_timestamp=RECENT)

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 1

    async def test_preserves_scheduled_flow_runs(self, session, flow):
        """Scheduled (non-terminal) flow runs should not be deleted."""
        db = provide_database_interface()
        await _create_flow_run(
            session, flow, state=schemas.states.Scheduled(), end_time=None
        )

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 1

    async def test_preserves_cancelling_flow_runs(self, session, flow):
        """CANCELLING is non-terminal and should not be deleted."""
        db = provide_database_interface()
        await _create_flow_run(
            session, flow, state=schemas.states.Cancelling(), end_time=OLD
        )

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 1

    async def test_deletes_logs_and_artifacts_with_the_run(self, session, flow):
        """Logs and artifacts are deleted by flow_run_id in the same batch."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=OLD)
        task_run = await _create_task_run(session, flow_run)
        await _create_log(session, flow_run_id=flow_run.id)
        await _create_log(session, flow_run_id=flow_run.id, task_run_id=task_run.id)
        await _create_artifact(session, flow_run_id=flow_run.id)

        assert await _count(session, db, db.Log) == 2
        assert await _count(session, db, db.Artifact) == 1

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0
            assert await _count(new_session, db, db.Log) == 0
            assert await _count(new_session, db, db.Artifact) == 0

    async def test_preserves_children_of_surviving_runs(self, session, flow):
        """Logs and artifacts of runs within the retention period survive."""
        db = provide_database_interface()
        old_run = await _create_flow_run(session, flow, end_time=OLD)
        recent_run = await _create_flow_run(session, flow, end_time=RECENT)
        await _create_log(session, flow_run_id=old_run.id)
        await _create_log(session, flow_run_id=recent_run.id)
        await _create_log(session, flow_run_id=None)
        await _create_artifact(session, flow_run_id=recent_run.id)

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 1
            # The recent run's log and the log with no flow_run_id remain
            assert await _count(new_session, db, db.Log) == 2
            assert await _count(new_session, db, db.Artifact) == 1

    async def test_children_are_deleted_in_bounded_batches(
        self, session, flow, monkeypatch
    ):
        """A run with more children than `batch_size` still loses all of them."""
        settings = get_current_settings()
        monkeypatch.setattr(settings.server.services.db_vacuum, "batch_size", 2)

        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=OLD)
        for _ in range(5):
            await _create_log(session, flow_run_id=flow_run.id)
        for index in range(3):
            await _create_artifact(
                session, flow_run_id=flow_run.id, key=f"report-{index}"
            )

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0
            assert await _count(new_session, db, db.Log) == 0
            assert await _count(new_session, db, db.Artifact) == 0

    async def test_batching_deletes_children_across_batches(
        self, session, flow, monkeypatch
    ):
        """Every batch cleans up its own runs' logs, not just the first."""
        settings = get_current_settings()
        monkeypatch.setattr(settings.server.services.db_vacuum, "batch_size", 2)

        db = provide_database_interface()
        for _ in range(5):
            flow_run = await _create_flow_run(session, flow, end_time=OLD)
            await _create_log(session, flow_run_id=flow_run.id)

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0
            assert await _count(new_session, db, db.Log) == 0

    @pytest.mark.postgres_only(reason="Row-level locking is PostgreSQL-only")
    async def test_locked_run_is_skipped(self, session, flow):
        """A locked state change prevents vacuum from selecting the run."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=OLD)
        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as update_session:
            await models.flow_runs.set_flow_run_state(
                session=update_session,
                flow_run_id=flow_run.id,
                state=schemas.states.Running(),
                force=True,
            )
            await asyncio.wait_for(vacuum_old_flow_runs(db=db), timeout=5)

        async with db.session_context() as read_session:
            surviving_run = await read_session.get(db.FlowRun, flow_run.id)
            assert surviving_run is not None
            assert surviving_run.state_type == schemas.states.StateType.RUNNING

    async def test_deletes_run_before_starting_child_cleanup(
        self, session, flow, monkeypatch
    ):
        """Child cleanup cannot delete data from a run that still exists."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=OLD)
        await _create_log(session, flow_run_id=flow_run.id)
        original_batch_delete = db_vacuum._batch_delete

        async def assert_run_was_deleted_before_children(*args, **kwargs):
            async with db.session_context() as read_session:
                assert await read_session.get(db.FlowRun, flow_run.id) is None
            return await original_batch_delete(*args, **kwargs)

        monkeypatch.setattr(
            db_vacuum, "_batch_delete", assert_run_was_deleted_before_children
        )

        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as read_session:
            assert await _count(read_session, db, db.Log) == 0

    async def test_reconciles_collections_of_deleted_artifacts(self, session, flow):
        """Collections left stale by inline artifact deletion are reconciled."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=OLD)
        await _create_artifact(session, flow_run_id=flow_run.id, key="my-report")

        assert await _count(session, db, db.ArtifactCollection) == 1

        await vacuum_old_flow_runs(db=db)
        await vacuum_stale_artifact_collections(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Artifact) == 0
            assert await _count(new_session, db, db.ArtifactCollection) == 0


async def test_flow_run_vacuum_schedules_only_expected_cleanup_tasks():
    scheduled: list[tuple[object, str | None]] = []

    class FakeDocket:
        async def get_execution(self, key):
            return None

        def add(self, function, key=None):
            scheduled.append((function, key))

            async def enqueue():
                return None

            return enqueue

    await schedule_vacuum_tasks(docket=FakeDocket())

    assert scheduled == [
        (vacuum_old_flow_runs, "db-vacuum:old-flow-runs"),
    ]


async def test_orphan_reconciliation_schedules_cleanup_tasks():
    scheduled: list[tuple[object, str | None]] = []

    class FakeDocket:
        async def get_execution(self, key):
            return None

        def add(self, function, key=None):
            scheduled.append((function, key))

            async def enqueue():
                return None

            return enqueue

    await schedule_orphan_vacuum_tasks(docket=FakeDocket())

    assert scheduled == [
        (vacuum_orphaned_logs, "db-vacuum:orphaned-logs"),
        (vacuum_orphaned_artifacts, "db-vacuum:orphaned-artifacts"),
        (vacuum_stale_artifact_collections, "db-vacuum:stale-collections"),
    ]


@pytest.mark.parametrize(
    "running_key, expected",
    [
        ("db-vacuum:old-flow-runs", []),
        (
            None,
            [
                (
                    vacuum_events_with_retention_overrides,
                    "db-vacuum:retention-overrides",
                ),
                (vacuum_old_events, "db-vacuum:old-events"),
            ],
        ),
    ],
    ids=["another-vacuum-task-running", "no-vacuum-task-running"],
)
async def test_event_vacuum_enqueues_waiting_tasks_again_only_when_none_runs(
    running_key: str | None, expected: list[tuple[object, str]]
):
    """A task that waits for the slot runs when the running vacuum task
    finishes, so another copy would only queue behind it. With no vacuum task
    running, nothing will start the waiting task, so it is enqueued again."""
    scheduled: list[tuple[object, str | None]] = []
    states = {
        "db-vacuum:retention-overrides": ExecutionState.SCHEDULED,
        "db-vacuum:old-events": ExecutionState.SCHEDULED,
    }
    if running_key:
        states[running_key] = ExecutionState.RUNNING

    class FakeDocket:
        async def get_execution(self, key):
            state = states.get(key)
            return None if state is None else SimpleNamespace(state=state)

        def add(self, function, key=None):
            scheduled.append((function, key))

            async def enqueue():
                return None

            return enqueue

    await schedule_event_vacuum_tasks(docket=FakeDocket())

    assert scheduled == expected


async def test_vacuum_schedulers_enqueue_every_key_the_parked_guard_checks():
    """`_add_vacuum_task` looks for a running vacuum task under these keys, so
    a key a scheduler enqueues but the guard doesn't check would let a cycle
    add copies of waiting tasks while that task holds the slot."""
    keys: list[str | None] = []

    class FakeDocket:
        async def get_execution(self, key):
            return None

        def add(self, function, key=None):
            keys.append(key)

            async def enqueue():
                return None

            return enqueue

    await schedule_vacuum_tasks(docket=FakeDocket())
    await schedule_event_vacuum_tasks(docket=FakeDocket())
    await schedule_orphan_vacuum_tasks(docket=FakeDocket())

    assert sorted(keys) == sorted(db_vacuum._VACUUM_TASK_KEYS)


VACUUM_TASKS = [
    vacuum_orphaned_logs,
    vacuum_orphaned_artifacts,
    vacuum_stale_artifact_collections,
    vacuum_old_flow_runs,
    vacuum_events_with_retention_overrides,
    vacuum_old_events,
]


VACUUM_TASK_KEYS = [
    "db-vacuum:orphaned-logs",
    "db-vacuum:orphaned-artifacts",
    "db-vacuum:stale-collections",
    "db-vacuum:old-flow-runs",
    "db-vacuum:retention-overrides",
    "db-vacuum:old-events",
]


def _stub_maintenance_helpers(
    monkeypatch: pytest.MonkeyPatch, hold: Callable[[], Awaitable[None]]
) -> None:
    """Replace each helper that holds the maintenance connection with `hold`,
    keeping the helper's return shape."""
    monkeypatch.setattr(
        get_current_settings().server.services.db_vacuum,
        "event_retention_overrides",
        {"prefect.flow-run.heartbeat": timedelta(days=7)},
    )

    async def batch_delete(*args: object, **kwargs: object) -> int:
        await hold()
        return 0

    async def reconcile_artifact_collections(
        *args: object, **kwargs: object
    ) -> tuple[int, int]:
        await hold()
        return 0, 0

    async def delete_flow_run_batch(*args: object, **kwargs: object) -> list[uuid.UUID]:
        await hold()
        return []

    monkeypatch.setattr(db_vacuum, "_batch_delete", batch_delete)
    monkeypatch.setattr(db_vacuum, "_delete_orphaned_by_flow_run", batch_delete)
    monkeypatch.setattr(
        db_vacuum, "_reconcile_artifact_collections", reconcile_artifact_collections
    )
    monkeypatch.setattr(db_vacuum, "_delete_flow_run_batch", delete_flow_run_batch)


@pytest.fixture
def maintenance_work(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace the helpers that hold the maintenance connection with a short
    hold that records which tasks ran and how many overlapped."""
    work = SimpleNamespace(active=0, max_active=0, ran=set())

    async def hold_maintenance_connection() -> None:
        work.ran.add(current_execution.get().function_name)
        work.active += 1
        work.max_active = max(work.max_active, work.active)
        try:
            await asyncio.sleep(0.1)
        finally:
            work.active -= 1

    _stub_maintenance_helpers(monkeypatch, hold_maintenance_connection)
    return work


@pytest.mark.db
async def test_vacuum_tasks_run_one_at_a_time_on_the_maintenance_pool(
    maintenance_work: SimpleNamespace,
):
    """On Postgres every vacuum task draws on the one-connection maintenance
    pool, so a worker with spare capacity must still run them one at a time."""
    async with Docket(name=f"test-db-vacuum-{uuid.uuid4()}", url="memory://") as docket:
        for task in VACUUM_TASKS:
            docket.register(task)

        await schedule_vacuum_tasks(docket=docket)
        await schedule_event_vacuum_tasks(docket=docket)
        await schedule_orphan_vacuum_tasks(docket=docket)

        async with Worker(docket, concurrency=len(VACUUM_TASKS)) as worker:
            await worker.run_until_finished()

    assert maintenance_work.max_active == 1
    assert maintenance_work.ran == {task.__name__ for task in VACUUM_TASKS}


@pytest.mark.db
async def test_vacuum_tasks_all_run_once_after_a_hold_across_scheduler_cycles(
    monkeypatch: pytest.MonkeyPatch,
):
    """The schedulers run on different loops, so one can fire again while a
    vacuum task holds the slot. Once the holder finishes, every waiting task
    must run without another scheduler cycle, each once, one at a time."""
    holder: list[str] = []
    release_holder = asyncio.Event()
    executions: dict[str, set[int]] = {}
    active = 0
    max_active = 0

    async def hold_maintenance_connection() -> None:
        nonlocal active, max_active
        execution = current_execution.get()
        active += 1
        max_active = max(max_active, active)
        try:
            if not holder:
                holder.append(execution.key)
                await release_holder.wait()
            executions.setdefault(execution.key, set()).add(execution.generation)
        finally:
            active -= 1

    _stub_maintenance_helpers(monkeypatch, hold_maintenance_connection)

    async def wait_until_parked(docket: Docket, keys: set[str]) -> None:
        async for attempt in retry_asserts(max_attempts=100, delay=0.05):
            with attempt:
                for key in keys:
                    execution = await docket.get_execution(key)
                    assert execution is not None
                    assert execution.state is ExecutionState.SCHEDULED

    async with Docket(name=f"test-db-vacuum-{uuid.uuid4()}", url="memory://") as docket:
        for task in VACUUM_TASKS:
            docket.register(task)

        async with Worker(docket, concurrency=len(VACUUM_TASKS)) as worker:
            worker_loop = asyncio.create_task(worker.run_forever())
            try:
                await schedule_vacuum_tasks(docket=docket)
                async for attempt in retry_asserts(max_attempts=100, delay=0.05):
                    with attempt:
                        assert holder == ["db-vacuum:old-flow-runs"]

                event_keys = {"db-vacuum:retention-overrides", "db-vacuum:old-events"}
                await schedule_event_vacuum_tasks(docket=docket)
                await wait_until_parked(docket, event_keys)
                await schedule_event_vacuum_tasks(docket=docket)
                await schedule_orphan_vacuum_tasks(docket=docket)
                await wait_until_parked(docket, set(VACUUM_TASK_KEYS) - set(holder))
                release_holder.set()

                async for attempt in retry_asserts(max_attempts=200, delay=0.05):
                    with attempt:
                        assert set(executions) == set(VACUUM_TASK_KEYS)
            finally:
                worker_loop.cancel()
                await asyncio.gather(worker_loop, return_exceptions=True)

    assert {key: len(generations) for key, generations in executions.items()} == {
        key: 1 for key in VACUUM_TASK_KEYS
    }
    assert max_active == 1


def _released_vacuum_task(
    task: Callable[..., Awaitable[None]], ran: set[str]
) -> Callable[..., Awaitable[None]]:
    """A vacuum task with the signature released servers registered, which has
    no parameter beyond the injected database interface."""

    async def released_task(*, db: object = None) -> None:
        ran.add(task.__name__)

    released_task.__name__ = task.__name__
    return released_task


async def test_released_worker_runs_calls_from_the_vacuum_schedulers():
    """During a rolling upgrade, a worker that is still on a released version
    can claim the calls that upgraded schedulers enqueue."""
    name = f"test-db-vacuum-{uuid.uuid4()}"
    url = f"memory://{name}"
    ran: set[str] = set()

    async with Docket(name=name, url=url) as upgraded_server:
        await schedule_vacuum_tasks(docket=upgraded_server)
        await schedule_event_vacuum_tasks(docket=upgraded_server)
        await schedule_orphan_vacuum_tasks(docket=upgraded_server)

        async with Docket(name=name, url=url) as released_server:
            for task in VACUUM_TASKS:
                released_server.register(_released_vacuum_task(task, ran))

            async with Worker(
                released_server, concurrency=len(VACUUM_TASKS)
            ) as released_worker:
                await released_worker.run_until_finished()

    assert ran == {task.__name__ for task in VACUUM_TASKS}


@pytest.mark.db
async def test_upgraded_worker_runs_calls_from_a_released_server_one_at_a_time(
    maintenance_work: SimpleNamespace,
):
    """During a rolling upgrade, a worker that has upgraded can claim the calls
    a released scheduler enqueued, and those calls still share the slot."""
    name = f"test-db-vacuum-{uuid.uuid4()}"
    url = f"memory://{name}"

    async with Docket(name=name, url=url) as released_server:
        for task in VACUUM_TASKS:
            await released_server.add(
                _released_vacuum_task(task, set()), key=f"db-vacuum:{task.__name__}"
            )()

        async with Docket(name=name, url=url) as upgraded_server:
            for task in VACUUM_TASKS:
                upgraded_server.register(task)

            async with Worker(
                upgraded_server, concurrency=len(VACUUM_TASKS)
            ) as upgraded_worker:
                await upgraded_worker.run_until_finished()

    assert maintenance_work.max_active == 1
    assert maintenance_work.ran == {task.__name__ for task in VACUUM_TASKS}


class TestVacuumOrphanedLogs:
    async def test_deletes_orphaned_logs(self, session, flow):
        """Logs referencing a non-existent flow run should be deleted."""
        db = provide_database_interface()
        # Create a log pointing to a flow_run_id that doesn't exist
        fake_flow_run_id = uuid.uuid4()
        await _create_log(session, flow_run_id=fake_flow_run_id)

        assert await _count(session, db, db.Log) == 1
        await vacuum_orphaned_logs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Log) == 0

    async def test_preserves_logs_with_existing_flow_run(self, session, flow):
        """Logs tied to an existing flow run should not be deleted."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=RECENT)
        await _create_log(session, flow_run_id=flow_run.id)

        await vacuum_orphaned_logs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Log) == 1

    async def test_preserves_log_if_flow_run_is_created_before_delete(
        self,
        session: AsyncSession,
        flow: orm_models.Flow,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A flow run created after discovery makes its logs non-orphaned."""
        db = provide_database_interface()
        flow_run_id = uuid.uuid4()
        await _create_log(session, flow_run_id=flow_run_id)
        original_batch_delete = db_vacuum._batch_delete
        flow_run_created = False

        async def create_flow_run_before_delete(
            db: PrefectDBInterface,
            model: type[orm_models.Log | orm_models.Artifact],
            condition: sa.ColumnElement[bool],
            batch_size: int,
        ) -> int:
            nonlocal flow_run_created
            if not flow_run_created:
                flow_run_created = True
                async with db.session_context(begin_transaction=True) as late_session:
                    await models.flow_runs.create_flow_run(
                        session=late_session,
                        flow_run=schemas.core.FlowRun(
                            id=flow_run_id,
                            flow_id=flow.id,
                            state=schemas.states.Completed(),
                            end_time=RECENT,
                        ),
                    )
            return await original_batch_delete(db, model, condition, batch_size)

        monkeypatch.setattr(db_vacuum, "_batch_delete", create_flow_run_before_delete)

        await vacuum_orphaned_logs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Log) == 1

    async def test_preserves_logs_with_null_flow_run_id(self, session, flow):
        """Logs with flow_run_id=NULL (e.g. task-run-only) should not be deleted."""
        db = provide_database_interface()
        await _create_log(session, flow_run_id=None)

        await vacuum_orphaned_logs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Log) == 1

    async def test_scans_all_flow_runs_across_multiple_batches(
        self, session, flow, monkeypatch: pytest.MonkeyPatch
    ):
        """Orphans are found in every page of the flow_run_id scan, even when
        live runs and orphans are interleaved and each page holds several rows
        per run."""
        db = provide_database_interface()
        monkeypatch.setattr(
            get_current_settings().server.services.db_vacuum, "batch_size", 2
        )
        live_ids = []
        for _ in range(3):
            flow_run = await _create_flow_run(session, flow, end_time=RECENT)
            live_ids.append(flow_run.id)
        orphaned_ids = [uuid.uuid4() for _ in range(3)]
        for flow_run_id in live_ids + orphaned_ids:
            for _ in range(3):
                await _create_log(session, flow_run_id=flow_run_id)
        await _create_log(session, flow_run_id=None)

        assert await _count(session, db, db.Log) == 19
        await vacuum_orphaned_logs(db=db)

        async with db.session_context() as new_session:
            remaining = (
                (await new_session.execute(sa.select(db.Log.flow_run_id)))
                .scalars()
                .all()
            )
        assert len(remaining) == 10
        assert set(remaining) == set(live_ids) | {None}

    @pytest.mark.sqlite_only(
        reason="Maintenance statements on Postgres use a separate engine"
    )
    async def test_large_configured_batch_bounds_query_parameters(
        self, session, flow, monkeypatch: pytest.MonkeyPatch
    ):
        """A batch size above the bind-parameter budget still keeps every
        statement within that budget."""
        db = provide_database_interface()
        monkeypatch.setattr(
            get_current_settings().server.services.db_vacuum, "batch_size", 1_000
        )
        monkeypatch.setattr(db_vacuum, "get_max_query_parameters", lambda: 5)

        flow_run = await _create_flow_run(session, flow, end_time=RECENT)
        await _create_log(session, flow_run_id=flow_run.id)
        orphaned_ids = [uuid.uuid4() for _ in range(7)]
        for flow_run_id in orphaned_ids:
            await _create_log(session, flow_run_id=flow_run_id)

        parameter_counts: list[int] = []
        engine = await db.engine()

        def record_parameters(
            _conn, _cursor, _statement, parameters, _context, _executemany
        ):
            parameter_counts.append(len(parameters))

        sa.event.listen(engine.sync_engine, "before_cursor_execute", record_parameters)
        try:
            await vacuum_orphaned_logs(db=db)
        finally:
            sa.event.remove(
                engine.sync_engine, "before_cursor_execute", record_parameters
            )

        assert parameter_counts
        assert max(parameter_counts) <= 5
        async with db.session_context() as new_session:
            remaining = (
                (await new_session.execute(sa.select(db.Log.flow_run_id)))
                .scalars()
                .all()
            )
        assert remaining == [flow_run.id]


class TestVacuumOrphanedArtifacts:
    async def test_deletes_orphaned_artifacts(self, session, flow):
        """Artifacts referencing a non-existent flow run should be deleted."""
        db = provide_database_interface()
        fake_flow_run_id = uuid.uuid4()
        await _create_artifact(session, flow_run_id=fake_flow_run_id)

        assert await _count(session, db, db.Artifact) == 1
        await vacuum_orphaned_artifacts(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Artifact) == 0

    async def test_preserves_artifacts_with_existing_flow_run(self, session, flow):
        """Artifacts tied to an existing flow run should not be deleted."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=RECENT)
        await _create_artifact(session, flow_run_id=flow_run.id)

        await vacuum_orphaned_artifacts(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Artifact) == 1

    async def test_preserves_artifacts_with_null_flow_run_id(self, session, flow):
        """Artifacts with flow_run_id=NULL should not be deleted."""
        db = provide_database_interface()
        await _create_artifact(session, flow_run_id=None)

        await vacuum_orphaned_artifacts(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Artifact) == 1


class TestVacuumArtifactCollections:
    async def test_deletes_stale_artifact_collections(self, session, flow):
        """Artifact collections pointing to deleted artifacts should be removed."""
        db = provide_database_interface()
        # Create an artifact with a key -> this also creates an artifact_collection
        fake_flow_run_id = uuid.uuid4()
        await _create_artifact(session, flow_run_id=fake_flow_run_id, key="my-report")

        assert await _count(session, db, db.ArtifactCollection) == 1

        # First vacuum orphaned artifacts, then stale collections
        await vacuum_orphaned_artifacts(db=db)
        await vacuum_stale_artifact_collections(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.Artifact) == 0
            assert await _count(new_session, db, db.ArtifactCollection) == 0

    async def test_repoints_collection_to_next_latest_version(self, session, flow):
        """When the latest artifact is orphaned but an older version exists,
        the collection should be re-pointed to the older version."""
        db = provide_database_interface()
        # Older artifact version — tied to an existing flow run
        live_run = await _create_flow_run(session, flow, end_time=RECENT)
        older_artifact = await _create_artifact(
            session, flow_run_id=live_run.id, key="my-report"
        )

        # Newer artifact version (same key) — orphaned flow run
        fake_flow_run_id = uuid.uuid4()
        await _create_artifact(session, flow_run_id=fake_flow_run_id, key="my-report")

        # Collection should point to the newer (orphaned) artifact
        assert await _count(session, db, db.ArtifactCollection) == 1

        await vacuum_orphaned_artifacts(db=db)
        await vacuum_stale_artifact_collections(db=db)

        async with db.session_context() as new_session:
            # Orphaned artifact deleted, but collection survives re-pointed
            assert await _count(new_session, db, db.Artifact) == 1
            assert await _count(new_session, db, db.ArtifactCollection) == 1

            # Verify collection now points to the older (surviving) artifact
            result = await new_session.execute(
                sa.select(db.ArtifactCollection).where(
                    db.ArtifactCollection.key == "my-report"
                )
            )
            collection = result.scalar_one()
            assert collection.latest_id == older_artifact.id

    async def test_deletes_standalone_stale_collection(self, session):
        """A stale collection row (e.g. left over from a previous crash)
        should be deleted even without artifact cleanup in the same cycle."""
        db = provide_database_interface()
        # Directly insert a collection row with a dangling latest_id
        async with db.session_context(begin_transaction=True) as s:
            await s.execute(
                sa.insert(db.ArtifactCollection).values(
                    id=uuid.uuid4(),
                    key="stale-key",
                    latest_id=uuid.uuid4(),  # points to nothing
                )
            )

        async with db.session_context() as s:
            assert await _count(s, db, db.ArtifactCollection) == 1

        await vacuum_stale_artifact_collections(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.ArtifactCollection) == 0

    async def test_preserves_valid_artifact_collections(self, session, flow):
        """Artifact collections pointing to existing artifacts should be preserved."""
        db = provide_database_interface()
        flow_run = await _create_flow_run(session, flow, end_time=RECENT)
        await _create_artifact(session, flow_run_id=flow_run.id, key="my-report")

        await vacuum_stale_artifact_collections(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.ArtifactCollection) == 1


@pytest.mark.db
class TestVacuumHeartbeatEvents:
    async def test_deletes_old_heartbeat_events(self):
        """Old heartbeat events and their resources should be deleted."""
        db = provide_database_interface()
        await _create_event(db, "prefect.flow-run.heartbeat", OLD)

        assert await _count_events(db) == 1
        assert await _count_event_resources(db) >= 1

        await vacuum_events_with_retention_overrides(db=db)

        assert await _count_events(db) == 0
        assert await _count_event_resources(db) == 0

    async def test_preserves_recent_heartbeat_events(self):
        """Recent heartbeat events should not be deleted."""
        db = provide_database_interface()
        await _create_event(db, "prefect.flow-run.heartbeat", RECENT)

        await vacuum_events_with_retention_overrides(db=db)

        assert await _count_events(db) == 1
        assert await _count_event_resources(db) >= 1

    async def test_preserves_non_heartbeat_events(self):
        """Old non-heartbeat events should not be deleted by this task."""
        db = provide_database_interface()
        await _create_event(db, "prefect.flow-run.completed", OLD)

        await vacuum_events_with_retention_overrides(db=db)

        assert await _count_events(db) == 1
        assert await _count_event_resources(db) >= 1

    async def test_respects_events_retention_period(self, monkeypatch):
        """Heartbeat retention should not exceed the general events retention period."""
        db = provide_database_interface()
        settings = get_current_settings()

        # Set general events retention to 12 hours (shorter than heartbeat default of 7 days)
        monkeypatch.setattr(
            settings.server.events,
            "retention_period",
            timedelta(hours=12),
        )

        # Create a heartbeat event 18 hours ago (past 12h, within 7 days)
        eighteen_hours_ago = now("UTC") - timedelta(hours=18)
        await _create_event(db, "prefect.flow-run.heartbeat", eighteen_hours_ago)

        await vacuum_events_with_retention_overrides(db=db)

        # Should be deleted because events retention (12h) is shorter
        assert await _count_events(db) == 0

    async def test_uses_event_retention_override(self, monkeypatch):
        """Should use per-type retention from event_retention_overrides."""
        db = provide_database_interface()
        settings = get_current_settings()

        # Set a custom short retention for heartbeat events (2 hours)
        monkeypatch.setattr(
            settings.server.services.db_vacuum,
            "event_retention_overrides",
            {"prefect.flow-run.heartbeat": timedelta(hours=2)},
        )

        # Create a heartbeat event 4 hours ago (past 2h override)
        four_hours_ago = now("UTC") - timedelta(hours=4)
        await _create_event(db, "prefect.flow-run.heartbeat", four_hours_ago)

        await vacuum_events_with_retention_overrides(db=db)

        # Should be deleted because heartbeat override (2h) is shorter than age (4h)
        assert await _count_events(db) == 0

    async def test_skips_types_without_override(self, monkeypatch):
        """Without an override, events are left for vacuum_old_events to handle."""
        db = provide_database_interface()
        settings = get_current_settings()

        # Remove the heartbeat override
        monkeypatch.setattr(
            settings.server.services.db_vacuum,
            "event_retention_overrides",
            {},
        )
        await _create_event(db, "prefect.flow-run.heartbeat", OLD)

        await vacuum_events_with_retention_overrides(db=db)

        # Event is NOT deleted — no override means no action from this task
        assert await _count_events(db) == 1

    async def test_deletes_associated_event_resources(self):
        """Resources for deleted heartbeat events should be removed."""
        db = provide_database_interface()
        event = await _create_event(db, "prefect.flow-run.heartbeat", OLD)

        # Verify the resource was created
        async with db.session_context() as session:
            result = await session.execute(
                sa.select(sa.func.count(db.EventResource.id)).where(
                    db.EventResource.event_id == event.id
                )
            )
            assert result.scalar_one() >= 1

        await vacuum_events_with_retention_overrides(db=db)

        async with db.session_context() as session:
            result = await session.execute(
                sa.select(sa.func.count(db.EventResource.id)).where(
                    db.EventResource.event_id == event.id
                )
            )
            assert result.scalar_one() == 0


@pytest.mark.db
class TestVacuumOldEvents:
    async def test_deletes_old_events(self, monkeypatch):
        """Events and resources past the events retention period should be deleted."""
        db = provide_database_interface()
        # events.retention_period defaults to 7 days; our OLD is 30 days ago
        await _create_event(db, "prefect.flow-run.completed", OLD)

        assert await _count_events(db) == 1
        assert await _count_event_resources(db) >= 1

        await vacuum_old_events(db=db)

        assert await _count_events(db) == 0
        assert await _count_event_resources(db) == 0

    async def test_preserves_recent_events(self):
        """Recent events should not be deleted."""
        db = provide_database_interface()
        await _create_event(db, "prefect.flow-run.completed", RECENT)

        await vacuum_old_events(db=db)

        assert await _count_events(db) == 1
        assert await _count_event_resources(db) >= 1

    async def test_uses_events_retention_period(self, monkeypatch):
        """Should use settings.server.events.retention_period, not db_vacuum.retention_period."""
        db = provide_database_interface()
        settings = get_current_settings()

        # Set events retention to 60 days (longer than our 30-day-old event)
        monkeypatch.setattr(
            settings.server.events,
            "retention_period",
            timedelta(days=60),
        )

        await _create_event(db, "prefect.flow-run.completed", OLD)

        await vacuum_old_events(db=db)

        # The 30-day-old event should survive because retention is 60 days
        assert await _count_events(db) == 1


class TestVacuumBatching:
    async def test_batching_deletes_all_records(self, session, flow, monkeypatch):
        """With batch_size=5, all 12 old flow runs should eventually be deleted."""
        settings = get_current_settings()
        monkeypatch.setattr(settings.server.services.db_vacuum, "batch_size", 5)

        db = provide_database_interface()
        for _ in range(12):
            await _create_flow_run(session, flow, end_time=OLD)

        assert await _count(session, db, db.FlowRun) == 12
        await vacuum_old_flow_runs(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0

    @pytest.mark.sqlite_only(reason="SQLite query-parameter regression")
    async def test_large_configured_batch_chunks_delete_parameters(
        self, session, flow, monkeypatch
    ):
        """A configured batch over SQLite's legacy limit still bounds each DELETE."""
        db = provide_database_interface()
        settings = get_current_settings()
        monkeypatch.setattr(settings.server.services.db_vacuum, "batch_size", 1_001)
        monkeypatch.setattr(db_vacuum, "get_max_query_parameters", lambda: 4)

        for _ in range(5):
            await _create_flow_run(session, flow, end_time=OLD)

        delete_parameter_counts: list[int] = []
        engine = await db.engine()

        def record_delete_parameters(
            _conn, _cursor, statement, parameters, _context, _executemany
        ):
            if statement.lstrip().upper().startswith("DELETE FROM"):
                delete_parameter_counts.append(len(parameters))

        sa.event.listen(
            engine.sync_engine, "before_cursor_execute", record_delete_parameters
        )
        try:
            await vacuum_old_flow_runs(db=db)
        finally:
            sa.event.remove(
                engine.sync_engine,
                "before_cursor_execute",
                record_delete_parameters,
            )

        assert delete_parameter_counts
        assert max(delete_parameter_counts) <= 4
        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0


class TestVacuumIdempotency:
    async def test_second_run_is_noop(self, session, flow):
        """Running vacuum tasks twice should produce zero changes on the second run."""
        db = provide_database_interface()
        await _create_flow_run(session, flow, end_time=OLD)
        fake_flow_run_id = uuid.uuid4()
        await _create_log(session, flow_run_id=fake_flow_run_id)
        await _create_artifact(session, flow_run_id=fake_flow_run_id, key="report")
        await _create_event(db, "prefect.flow-run.heartbeat", OLD)
        await _create_event(db, "prefect.flow-run.completed", OLD)

        await vacuum_orphaned_logs(db=db)
        await vacuum_orphaned_artifacts(db=db)
        await vacuum_stale_artifact_collections(db=db)
        await vacuum_old_flow_runs(db=db)
        await vacuum_events_with_retention_overrides(db=db)
        await vacuum_old_events(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0
            assert await _count(new_session, db, db.Log) == 0
            assert await _count(new_session, db, db.Artifact) == 0
            assert await _count(new_session, db, db.ArtifactCollection) == 0
        assert await _count_events(db) == 0
        assert await _count_event_resources(db) == 0

        # Second run should be a no-op
        await vacuum_orphaned_logs(db=db)
        await vacuum_orphaned_artifacts(db=db)
        await vacuum_stale_artifact_collections(db=db)
        await vacuum_old_flow_runs(db=db)
        await vacuum_events_with_retention_overrides(db=db)
        await vacuum_old_events(db=db)

        async with db.session_context() as new_session:
            assert await _count(new_session, db, db.FlowRun) == 0
            assert await _count(new_session, db, db.Log) == 0
            assert await _count(new_session, db, db.Artifact) == 0
            assert await _count(new_session, db, db.ArtifactCollection) == 0
        assert await _count_events(db) == 0
        assert await _count_event_resources(db) == 0


class TestNoOp:
    @pytest.mark.db
    async def test_empty_database_does_not_error(self):
        """Running vacuum tasks on an empty database should complete without error."""
        db = provide_database_interface()
        await vacuum_orphaned_logs(db=db)
        await vacuum_orphaned_artifacts(db=db)
        await vacuum_stale_artifact_collections(db=db)
        await vacuum_old_flow_runs(db=db)
        await vacuum_events_with_retention_overrides(db=db)
        await vacuum_old_events(db=db)


class TestMaintenanceSession:
    """The maintenance session opts vacuum queries out of the API statement
    timeout on Postgres, where bulk deletes that scan large tables would
    otherwise be killed by asyncpg's `command_timeout`.
    """

    def setup_method(self) -> None:
        db_vacuum._MAINTENANCE_CONFIGS.clear()

    def test_postgres_config_disables_statement_timeout(self) -> None:
        base = AsyncPostgresConfiguration(
            connection_url="postgresql+asyncpg://u:p@host/db", timeout=10.0
        )
        db = SimpleNamespace(database_config=base)

        config = _maintenance_database_config(db)

        assert config is not None
        assert config is not base
        assert config.timeout is None
        assert config.sqlalchemy_pool_size == 1
        assert config.sqlalchemy_max_overflow == 0

    def test_postgres_config_is_cached_per_url(self) -> None:
        db = SimpleNamespace(
            database_config=AsyncPostgresConfiguration(
                connection_url="postgresql+asyncpg://u:p@host/db"
            )
        )

        first = _maintenance_database_config(db)
        second = _maintenance_database_config(db)

        assert first is second

    def test_non_postgres_returns_none(self) -> None:
        db = SimpleNamespace(
            database_config=AioSqliteConfiguration(
                connection_url="sqlite+aiosqlite:///:memory:"
            )
        )

        assert _maintenance_database_config(db) is None

    @pytest.mark.db
    async def test_maintenance_session_is_usable(self):
        """The maintenance session yields a working transactional session
        regardless of backend (falls back to the default on non-Postgres)."""
        db = provide_database_interface()

        async with _maintenance_session(db) as session:
            assert await session.execute(sa.select(sa.literal(1))) is not None

    @pytest.mark.sqlite_only(reason="SQLite transaction-mode regression")
    async def test_flow_run_vacuum_uses_immediate_sqlite_transaction(self):
        """The selection lock requests an immediate SQLite write transaction."""
        db = provide_database_interface()
        begin_statements: list[str] = []
        engine = await db.engine()

        def record_begin_statement(
            _conn, _cursor, statement, _parameters, _context, _executemany
        ):
            if statement.lstrip().upper().startswith("BEGIN"):
                begin_statements.append(statement.strip().upper())

        sa.event.listen(
            engine.sync_engine, "before_cursor_execute", record_begin_statement
        )
        try:
            await vacuum_old_flow_runs(db=db)
        finally:
            sa.event.remove(
                engine.sync_engine,
                "before_cursor_execute",
                record_begin_statement,
            )

        assert "BEGIN IMMEDIATE" in begin_statements
