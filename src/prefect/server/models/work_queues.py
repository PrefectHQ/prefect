"""
Functions for interacting with work queue ORM objects.
Intended for internal use by the Prefect REST API.
"""

import datetime
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)
from uuid import UUID

import sqlalchemy as sa
from docket import Depends, Retry
from pydantic import TypeAdapter
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

import prefect.server.models as models
import prefect.server.schemas as schemas
from prefect.server.database import (
    PrefectDBInterface,
    db_injector,
    orm_models,
    provide_database_interface,
)
from prefect.server.events import clients
from prefect.server.events.clients import PrefectServerEventsClient
from prefect.server.exceptions import ObjectNotFoundError
from prefect.server.models.events import (
    work_queue_created_event,
    work_queue_deleted_event,
    work_queue_status_event,
    work_queue_updated_event,
)
from prefect.server.models.workers import (
    DEFAULT_AGENT_WORK_POOL_NAME,
    bulk_update_work_queue_priorities,
)
from prefect.server.schemas.states import StateType
from prefect.server.schemas.statuses import WorkQueueStatus
from prefect.server.utilities.database import UUID as PrefectUUID
from prefect.server.utilities.database import get_max_query_parameters
from prefect.types._datetime import DateTime, now
from prefect.utilities.collections import batched_iterable

WORK_QUEUE_LAST_POLLED_TIMEOUT = datetime.timedelta(seconds=60)


@db_injector
async def create_work_queue(
    db: PrefectDBInterface,
    session: AsyncSession,
    work_queue: Union[schemas.core.WorkQueue, schemas.actions.WorkQueueCreate],
) -> orm_models.WorkQueue:
    """
    Inserts a WorkQueue.

    If a WorkQueue with the same name exists, an error will be thrown.

    Args:
        session (AsyncSession): a database session
        work_queue (schemas.core.WorkQueue): a WorkQueue model

    Returns:
        orm_models.WorkQueue: the newly-created or updated WorkQueue

    """
    data = work_queue.model_dump()

    if data.get("work_pool_id") is None:
        # If no work pool is provided, get or create the default agent work pool
        default_agent_work_pool = await models.workers.read_work_pool_by_name(
            session=session, work_pool_name=DEFAULT_AGENT_WORK_POOL_NAME
        )
        if default_agent_work_pool:
            data["work_pool_id"] = default_agent_work_pool.id
        else:
            default_agent_work_pool = await models.workers.create_work_pool(
                session=session,
                work_pool=schemas.actions.WorkPoolCreate(
                    name=DEFAULT_AGENT_WORK_POOL_NAME, type="prefect-agent"
                ),
            )
            if work_queue.name == "default":
                # If the desired work queue name is default, it was created when the
                # work pool was created. We can just return it.
                default_work_queue = await models.workers.read_work_queue(
                    session=session,
                    work_queue_id=default_agent_work_pool.default_queue_id,
                )
                assert default_work_queue
                return default_work_queue
            data["work_pool_id"] = default_agent_work_pool.id

    # Set the priority to be the max priority + 1
    # This will make the new queue the lowest priority
    if data["priority"] is None:
        # Set the priority to be the first priority value that isn't already taken
        priorities_query = sa.select(db.WorkQueue.priority).where(
            db.WorkQueue.work_pool_id == data["work_pool_id"]
        )
        priorities = (await session.execute(priorities_query)).scalars().all()

        priority = None
        for i, p in enumerate(sorted(priorities)):
            # if a rank was skipped (e.g. the set priority is different than the
            # enumerated priority) then we can "take" that spot for this work
            # queue
            if i + 1 != p:
                priority = i + 1
                break

        # otherwise take the maximum priority plus one
        if priority is None:
            priority = max(priorities, default=0) + 1

        data["priority"] = priority

    model = db.WorkQueue(**data)

    session.add(model)
    await session.flush()
    await session.refresh(model)

    if work_queue.priority:
        await bulk_update_work_queue_priorities(
            session=session,
            work_pool_id=data["work_pool_id"],
            new_priorities={model.id: work_queue.priority},
        )

    await emit_work_queue_created_event(session=session, work_queue=model)

    return model


@db_injector
async def read_work_queue(
    db: PrefectDBInterface,
    session: AsyncSession,
    work_queue_id: Union[UUID, PrefectUUID],
) -> Optional[orm_models.WorkQueue]:
    """
    Reads a WorkQueue by id.

    Args:
        session (AsyncSession): A database session
        work_queue_id (str): a WorkQueue id

    Returns:
        orm_models.WorkQueue: the WorkQueue
    """

    return await session.get(db.WorkQueue, work_queue_id)


# States counted against work queue concurrency by the ORM query in
# query_components.get_scheduled_flow_runs_from_work_queues.
SLOT_OCCUPYING_STATES = {
    StateType.PENDING,
    StateType.RUNNING,
    StateType.CANCELLING,
}

# States counted against legacy tag-based work queue concurrency limits
# in _legacy_get_runs_in_work_queue.
LEGACY_SLOT_OCCUPYING_STATES = {
    StateType.PENDING,
    StateType.RUNNING,
}


async def _count_legacy_queue_active_slots(
    session: AsyncSession,
    queue_filter: schemas.core.QueueFilter,
) -> int:
    """Count active slots for a legacy tag-based queue using its filter criteria."""
    return await models.flow_runs.count_flow_runs(
        session=session,
        flow_run_filter=schemas.filters.FlowRunFilter(
            tags=schemas.filters.FlowRunFilterTags(all_=queue_filter.tags),
            deployment_id=schemas.filters.FlowRunFilterDeploymentId(
                any_=queue_filter.deployment_ids, is_null_=False
            ),
            state=schemas.filters.FlowRunFilterState(
                type=schemas.filters.FlowRunFilterStateType(
                    any_=list(LEGACY_SLOT_OCCUPYING_STATES)
                )
            ),
        ),
    )


@db_injector
async def count_work_queue_active_slots(
    db: PrefectDBInterface,
    session: AsyncSession,
    work_queue_id: UUID,
) -> int:
    """
    Count flow runs occupying concurrency slots for a given work queue.

    For standard queues (including pool-backed and default-agent queues),
    counts Pending/Running/Cancelling flow runs by work_queue_id FK.

    For legacy tag-based queues, counts Pending/Running flow runs matching
    the queue's tag/deployment filter (matching _legacy_get_runs_in_work_queue).
    """
    work_queue = await session.get(db.WorkQueue, work_queue_id)
    if work_queue is None:
        return 0

    if work_queue.filter is not None:
        queue_filter = TypeAdapter(schemas.core.QueueFilter).validate_python(
            work_queue.filter
        )
        return await _count_legacy_queue_active_slots(session, queue_filter)

    query = (
        select(sa.func.count())
        .select_from(db.FlowRun)
        .where(
            db.FlowRun.work_queue_id == work_queue_id,
            db.FlowRun.state_type.in_(SLOT_OCCUPYING_STATES),
        )
    )
    result = await session.execute(query)
    return result.scalar_one()


@db_injector
async def count_work_queue_active_slots_bulk(
    db: PrefectDBInterface,
    session: AsyncSession,
    work_queue_ids: Sequence[UUID],
) -> dict[UUID, int]:
    """
    Count active slots for multiple work queues. Standard queues are counted
    in a single bulk GROUP BY query; legacy tag-based queues fall back to
    per-queue counting since each has its own filter criteria.
    """
    if not work_queue_ids:
        return {}

    # Load only id and filter to classify queue types without full ORM hydration
    query = select(db.WorkQueue.id, db.WorkQueue.filter).where(
        db.WorkQueue.id.in_(work_queue_ids)
    )
    result = await session.execute(query)
    rows = result.all()

    standard_ids: list[UUID] = []
    legacy_filters: list[tuple[UUID, Any]] = []
    for wq_id, wq_filter in rows:
        if wq_filter is not None:
            legacy_filters.append((wq_id, wq_filter))
        else:
            standard_ids.append(wq_id)

    counts: dict[UUID, int] = {}

    if standard_ids:
        bulk_query = (
            select(
                db.FlowRun.work_queue_id,
                sa.func.count(db.FlowRun.id),
            )
            .select_from(db.FlowRun)
            .where(
                db.FlowRun.work_queue_id.in_(standard_ids),
                db.FlowRun.state_type.in_(SLOT_OCCUPYING_STATES),
            )
            .group_by(db.FlowRun.work_queue_id)
        )
        bulk_result = await session.execute(bulk_query)
        counts.update(dict(bulk_result.all()))

    for wq_id, wq_filter in legacy_filters:
        queue_filter = TypeAdapter(schemas.core.QueueFilter).validate_python(wq_filter)
        counts[wq_id] = await _count_legacy_queue_active_slots(session, queue_filter)

    return counts


@db_injector
async def read_work_queue_by_name(
    db: PrefectDBInterface, session: AsyncSession, name: str
) -> Optional[orm_models.WorkQueue]:
    """
    Reads a WorkQueue by name.

    Args:
        session (AsyncSession): A database session
        name (str): a WorkQueue name

    Returns:
        orm_models.WorkQueue: the WorkQueue
    """
    default_work_pool = await models.workers.read_work_pool_by_name(
        session=session, work_pool_name=DEFAULT_AGENT_WORK_POOL_NAME
    )
    # Logic to make sure this functionality doesn't break during migration
    if default_work_pool is not None:
        query = select(db.WorkQueue).filter_by(
            name=name, work_pool_id=default_work_pool.id
        )
    else:
        query = select(db.WorkQueue).filter_by(name=name)
    result = await session.execute(query)
    return result.scalar()


@db_injector
async def read_work_queues(
    db: PrefectDBInterface,
    session: AsyncSession,
    offset: Optional[int] = None,
    limit: Optional[int] = None,
    work_queue_filter: Optional[schemas.filters.WorkQueueFilter] = None,
) -> Sequence[orm_models.WorkQueue]:
    """
    Read WorkQueues.

    Args:
        session: A database session
        offset: Query offset
        limit: Query limit
        work_queue_filter: only select work queues matching these filters
    Returns:
        Sequence[orm_models.WorkQueue]: WorkQueues
    """

    query = select(db.WorkQueue).order_by(db.WorkQueue.name, db.WorkQueue.id.asc())

    if offset is not None:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)
    if work_queue_filter:
        query = query.where(work_queue_filter.as_sql_filter())

    result = await session.execute(query)
    return result.scalars().unique().all()


def is_last_polled_recent(last_polled: Optional[DateTime]) -> bool:
    if last_polled is None:
        return False
    return (now("UTC") - last_polled) <= WORK_QUEUE_LAST_POLLED_TIMEOUT


@db_injector
async def update_work_queue(
    db: PrefectDBInterface,
    session: AsyncSession,
    work_queue_id: UUID,
    work_queue: schemas.actions.WorkQueueUpdate,
    emit_status_change: Optional[
        Callable[[orm_models.WorkQueue], Awaitable[None]]
    ] = None,
) -> bool:
    """
    Update a WorkQueue by id.

    Args:
        session (AsyncSession): A database session
        work_queue: the work queue data
        work_queue_id (str): a WorkQueue id

    Returns:
        bool: whether or not the WorkQueue was updated
    """
    # exclude_unset=True allows us to only update values provided by
    # the user, ignoring any defaults on the model
    update_data = work_queue.model_dump_for_orm(exclude_unset=True)
    current_work_queue = await read_work_queue(
        session=session, work_queue_id=work_queue_id
    )
    if current_work_queue is None:
        return False

    session.expunge(current_work_queue)

    if "is_paused" in update_data:
        # Only update the status to paused if it's not already paused. This ensures a work queue that is already
        # paused will not get a status update if it's paused again
        if (
            update_data.get("is_paused")
            and current_work_queue.status != WorkQueueStatus.PAUSED
        ):
            update_data["status"] = WorkQueueStatus.PAUSED

        # If unpausing, only update status if it's currently paused. This ensures a work queue that is already
        # unpaused will not get a status update if it's unpaused again
        if (
            update_data.get("is_paused") is False
            and current_work_queue.status == WorkQueueStatus.PAUSED
        ):
            # Default status if unpaused
            update_data["status"] = WorkQueueStatus.NOT_READY

            # Determine source of last_polled: update_data or database
            last_polled: Optional[DateTime]
            if "last_polled" in update_data:
                last_polled = cast(DateTime, update_data["last_polled"])
            else:
                last_polled = current_work_queue.last_polled

            # Check if last polled is recent and set status to READY if so
            if is_last_polled_recent(last_polled):
                update_data["status"] = schemas.statuses.WorkQueueStatus.READY

    update_stmt = (
        sa.update(db.WorkQueue)
        .where(db.WorkQueue.id == work_queue_id)
        .values(**update_data)
    )
    result = await session.execute(update_stmt)
    updated = result.rowcount > 0

    if updated:
        wq = await read_work_queue(session=session, work_queue_id=work_queue_id)
        assert wq is not None
        assert current_work_queue is not wq
        WORK_QUEUE_EVENT_FIELDS = {
            "name",
            "description",
            "concurrency_limit",
            "priority",
            # Exclude "is_paused" - handled with status
            # Exclude "last_polled" - usually auto-updated
            # Exclude "filter" - deprecated
        }
        # Detect which fields actually changed
        changed_fields = {}
        for field in update_data.keys():
            if field not in WORK_QUEUE_EVENT_FIELDS or field == "status":
                continue

            old_value = getattr(current_work_queue, field, None)
            new_value = getattr(wq, field, None)

            if old_value != new_value:
                changed_fields[field] = {
                    "from": old_value,
                    "to": new_value,
                }

        # Emit event for non-status field changes
        if changed_fields:
            await emit_work_queue_updated_event(
                session=session,
                work_queue=wq,
                changed_fields=changed_fields,
            )

        if "status" in update_data and emit_status_change:
            await emit_status_change(wq)

    return updated


@db_injector
async def delete_work_queue(
    db: PrefectDBInterface, session: AsyncSession, work_queue_id: UUID
) -> bool:
    """
    Delete a WorkQueue by id.

    Args:
        session (AsyncSession): A database session
        work_queue_id (str): a WorkQueue id

    Returns:
        bool: whether or not the WorkQueue was deleted
    """
    work_queue = await session.get(db.WorkQueue, work_queue_id)
    if work_queue is None:
        return False

    await emit_work_queue_deleted_event(session=session, work_queue=work_queue)

    await session.execute(
        sa.select(db.Deployment.id)
        .where(db.Deployment.work_queue_id == work_queue_id)
        .order_by(db.Deployment.id)
        .with_for_update()
    )

    await session.execute(delete(db.WorkQueue).where(db.WorkQueue.id == work_queue_id))
    return True


@db_injector
async def get_runs_in_work_queue(
    db: PrefectDBInterface,
    session: AsyncSession,
    work_queue_id: UUID,
    limit: Optional[int] = None,
    scheduled_before: Optional[datetime.datetime] = None,
) -> Tuple[orm_models.WorkQueue, Sequence[orm_models.FlowRun]]:
    """
    Get runs from a work queue.

    Args:
        session: A database session. work_queue_id: The work queue id.
        scheduled_before: Only return runs scheduled to start before this time.
        limit: An optional limit for the number of runs to return from the
            queue. This limit applies to the request only. It does not affect
            the work queue's concurrency limit. If `limit` exceeds the work
            queue's concurrency limit, it will be ignored.

    """
    work_queue = await read_work_queue(session=session, work_queue_id=work_queue_id)
    if not work_queue:
        raise ObjectNotFoundError(f"Work queue with id {work_queue_id} not found.")

    if work_queue.filter is None:
        query = db.queries.get_scheduled_flow_runs_from_work_queues(
            limit_per_queue=limit,
            work_queue_ids=[work_queue_id],
            scheduled_before=scheduled_before,
        )
        result = await session.execute(query)
        return work_queue, result.scalars().unique().all()

    # if the work queue has a filter, it's a deprecated tag-based work queue
    # and uses an old approach
    else:
        return work_queue, await _legacy_get_runs_in_work_queue(
            session=session,
            work_queue_id=work_queue_id,
            scheduled_before=scheduled_before,
            limit=limit,
        )


async def _legacy_get_runs_in_work_queue(
    session: AsyncSession,
    work_queue_id: UUID,
    scheduled_before: Optional[datetime.datetime] = None,
    limit: Optional[int] = None,
) -> Sequence[orm_models.FlowRun]:
    """
    DEPRECATED method for getting runs from a tag-based work queue

    Args:
        session: A database session.
        work_queue_id: The work queue id.
        scheduled_before: Only return runs scheduled to start before this time.
        limit: An optional limit for the number of runs to return from the queue.
            This limit applies to the request only. It does not affect the
            work queue's concurrency limit. If `limit` exceeds the work queue's
            concurrency limit, it will be ignored.

    """

    work_queue = await read_work_queue(session=session, work_queue_id=work_queue_id)
    if not work_queue:
        raise ObjectNotFoundError(f"Work queue with id {work_queue_id} not found.")

    if work_queue.is_paused:
        return []

    # ensure the filter object is fully hydrated
    # SQLAlchemy caching logic can result in a dict type instead
    # of the full pydantic model
    work_queue_filter = TypeAdapter(schemas.core.QueueFilter).validate_python(
        work_queue.filter
    )
    flow_run_filter = dict(
        tags=dict(all_=work_queue_filter.tags),
        deployment_id=dict(any_=work_queue_filter.deployment_ids, is_null_=False),
    )

    # if the work queue has a concurrency limit, check how many runs are currently
    # executing and compare that count to the concurrency limit
    if work_queue.concurrency_limit is not None:
        # Note this does not guarantee race conditions won't be hit
        running_frs = await models.flow_runs.count_flow_runs(
            session=session,
            flow_run_filter=schemas.filters.FlowRunFilter(
                **flow_run_filter,
                state=dict(type=dict(any_=[StateType.PENDING, StateType.RUNNING])),
            ),
        )

        # compute the available concurrency slots
        open_concurrency_slots = max(0, work_queue.concurrency_limit - running_frs)

        # if a limit override was given, ensure we return no more
        # than that limit
        if limit is not None:
            limit = min(open_concurrency_slots, limit)
        else:
            limit = open_concurrency_slots

    return await models.flow_runs.read_flow_runs(
        session=session,
        flow_run_filter=schemas.filters.FlowRunFilter(
            **flow_run_filter,
            state=dict(type=dict(any_=[StateType.SCHEDULED])),
            next_scheduled_start_time=dict(before_=scheduled_before),
        ),
        limit=limit,
        sort=schemas.sorting.FlowRunSort.NEXT_SCHEDULED_START_TIME_ASC,
    )


async def ensure_work_queue_exists(
    session: AsyncSession, name: str
) -> orm_models.WorkQueue:
    """
    Checks if a work queue exists and creates it if it does not.

    Useful when working with deployments, agents, and flow runs that automatically create work queues.

    Will also create a work pool queue in the default agent pool to facilitate migration to work pools.
    """
    # read work queue
    work_queue = await models.work_queues.read_work_queue_by_name(
        session=session, name=name
    )
    if not work_queue:
        default_pool = await models.workers.read_work_pool_by_name(
            session=session, work_pool_name=DEFAULT_AGENT_WORK_POOL_NAME
        )

        if default_pool is None:
            work_queue = await models.work_queues.create_work_queue(
                session=session,
                work_queue=schemas.actions.WorkQueueCreate(name=name, priority=1),
            )
        else:
            if name != "default":
                work_queue = await models.workers.create_work_queue(
                    session=session,
                    work_pool_id=default_pool.id,
                    work_queue=schemas.actions.WorkQueueCreate(name=name, priority=1),
                )
            else:
                work_queue = await models.work_queues.read_work_queue(
                    session=session, work_queue_id=default_pool.default_queue_id
                )
                assert work_queue, "Default work queue not found"

    return work_queue


async def read_work_queue_status(
    session: AsyncSession, work_queue_id: UUID
) -> schemas.core.WorkQueueStatusDetail:
    """
    Get work queue status by id.

    Args:
        session (AsyncSession): A database session
        work_queue_id (str): a WorkQueue id

    Returns:
        Information about the status of the work queue.
    """

    work_queue = await read_work_queue(session=session, work_queue_id=work_queue_id)
    if not work_queue:
        raise ObjectNotFoundError(f"Work queue with id {work_queue_id} not found")

    work_queue_late_runs_count = await models.flow_runs.count_flow_runs(
        session=session,
        flow_run_filter=schemas.filters.FlowRunFilter(
            state=schemas.filters.FlowRunFilterState(name={"any_": ["Late"]}),
        ),
        work_queue_filter=schemas.filters.WorkQueueFilter(
            id=schemas.filters.WorkQueueFilterId(any_=[work_queue_id])
        ),
    )

    # All work queues use the default policy for now
    health_check_policy = schemas.core.WorkQueueHealthPolicy(
        maximum_late_runs=0, maximum_seconds_since_last_polled=60
    )

    healthy = health_check_policy.evaluate_health_status(
        late_runs_count=work_queue_late_runs_count,
        last_polled=work_queue.last_polled,  # type: ignore
    )

    return schemas.core.WorkQueueStatusDetail(
        healthy=healthy,
        late_runs_count=work_queue_late_runs_count,
        last_polled=work_queue.last_polled,
        health_check_policy=health_check_policy,
    )


@db_injector
async def record_work_queue_polls(
    db: PrefectDBInterface,
    session: AsyncSession,
    polled_work_queue_ids: Sequence[UUID],
    ready_work_queue_ids: Sequence[UUID],
) -> list[UUID]:
    """Record that the given work queues were polled, and also update the given
    ready_work_queue_ids to READY.

    Returns the IDs of the work queues that this call transitioned to READY.
    """
    polled = sa.literal(now("UTC"), type_=db.WorkQueue.last_polled.type)
    # An older poll can acquire the row lock after a newer poll has committed.
    last_polled = sa.case(
        (db.WorkQueue.last_polled > polled, db.WorkQueue.last_polled), else_=polled
    )

    # SQLite can bind the timestamp twice in the CASE.
    batch_size = get_max_query_parameters() - 2
    for queue_ids in batched_iterable(
        sorted({*polled_work_queue_ids, *ready_work_queue_ids}), batch_size
    ):
        await session.execute(
            sa.update(db.WorkQueue)
            .where(db.WorkQueue.id.in_(queue_ids))
            .values(last_polled=last_polled)
        )

    if not ready_work_queue_ids:
        return []

    # The `last_polled` update above already holds the row locks, so concurrent
    # calls see each other's status changes here. (No `RETURNING`: it needs
    # SQLite 3.35+.)
    newly_ready_work_queue_ids: list[UUID] = []
    for queue_ids in batched_iterable(sorted(set(ready_work_queue_ids)), batch_size):
        newly_ready_work_queue_ids.extend(
            (
                await session.execute(
                    sa.select(db.WorkQueue.id)
                    .where(
                        db.WorkQueue.id.in_(queue_ids),
                        db.WorkQueue.status != WorkQueueStatus.READY,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
    for queue_ids in batched_iterable(newly_ready_work_queue_ids, batch_size):
        await session.execute(
            sa.update(db.WorkQueue)
            .where(db.WorkQueue.id.in_(queue_ids))
            .values(status=WorkQueueStatus.READY)
        )
    return newly_ready_work_queue_ids


async def mark_work_queues_ready(
    *,
    db: PrefectDBInterface = Depends(provide_database_interface),
    polled_work_queue_ids: Sequence[UUID],
    ready_work_queue_ids: Sequence[UUID],
    retry: Retry = Retry(attempts=5, delay=datetime.timedelta(seconds=0.5)),
) -> None:
    async with db.session_context(begin_transaction=True) as session:
        newly_ready_work_queue_ids = await record_work_queue_polls(
            session=session,
            polled_work_queue_ids=polled_work_queue_ids,
            ready_work_queue_ids=ready_work_queue_ids,
        )

    # Emit events for any work queues that have transitioned to ready during this poll
    # Uses a separate transaction to avoid keeping locks open longer from the updates
    # in the previous transaction
    if not newly_ready_work_queue_ids:
        return

    async with db.session_context(begin_transaction=True) as session:
        events = []
        for queue_ids in batched_iterable(
            newly_ready_work_queue_ids, get_max_query_parameters()
        ):
            newly_ready_work_queues = await session.execute(
                sa.select(db.WorkQueue).where(db.WorkQueue.id.in_(queue_ids))
            )
            for work_queue in newly_ready_work_queues.scalars():
                events.append(
                    await work_queue_status_event(
                        session=session,
                        work_queue=work_queue,
                        occurred=now("UTC"),
                    )
                )

    async with PrefectServerEventsClient() as events_client:
        for event in events:
            await events_client.emit(event)


@db_injector
async def mark_work_queues_not_ready(
    db: PrefectDBInterface,
    work_queue_ids: Iterable[UUID],
) -> None:
    if not work_queue_ids:
        return

    async with db.session_context(begin_transaction=True) as session:
        await session.execute(
            sa.update(db.WorkQueue)
            .where(db.WorkQueue.id.in_(work_queue_ids))
            .values(status=WorkQueueStatus.NOT_READY)
        )

    # Emit events for any work queues that have transitioned to ready during this poll
    # Uses a separate transaction to avoid keeping locks open longer from the updates
    # in the previous transaction

    async with db.session_context(begin_transaction=True) as session:
        newly_unready_work_queues = await session.execute(
            sa.select(db.WorkQueue).where(db.WorkQueue.id.in_(work_queue_ids))
        )

        events = [
            await work_queue_status_event(
                session=session,
                work_queue=work_queue,
                occurred=now("UTC"),
            )
            for work_queue in newly_unready_work_queues.scalars().all()
        ]

    async with PrefectServerEventsClient() as events_client:
        for event in events:
            await events_client.emit(event)


@db_injector
async def emit_work_queue_status_event(
    db: PrefectDBInterface,
    work_queue: orm_models.WorkQueue,
) -> None:
    """Emit an event when work queue fields are updated."""
    async with db.session_context() as session:
        event = await work_queue_status_event(
            session=session,
            work_queue=work_queue,
            occurred=now("UTC"),
        )
    async with PrefectServerEventsClient() as events_client:
        await events_client.emit(event)


async def emit_work_queue_updated_event(
    session: AsyncSession,
    work_queue: orm_models.WorkQueue,
    changed_fields: Dict[str, Dict[str, Any]],
) -> None:
    if not changed_fields:
        return

    async with PrefectServerEventsClient() as events_client:
        await events_client.emit(
            await work_queue_updated_event(
                session=session,
                work_queue=work_queue,
                changed_fields=changed_fields,
                occurred=now("UTC"),
            )
        )


async def emit_work_queue_created_event(
    session: AsyncSession,
    work_queue: orm_models.WorkQueue,
) -> None:
    """Emit an event when a work queue is created."""
    async with clients.PrefectServerEventsClient() as events_client:
        await events_client.emit(
            await work_queue_created_event(
                session=session,
                work_queue=work_queue,
                occurred=now("UTC"),
            )
        )


async def emit_work_queue_deleted_event(
    session: AsyncSession,
    work_queue: orm_models.WorkQueue,
) -> None:
    """Emit an event when a work queue is deleted."""
    async with clients.PrefectServerEventsClient() as events_client:
        await events_client.emit(
            await work_queue_deleted_event(
                session=session,
                work_queue=work_queue,
                occurred=now("UTC"),
            )
        )
