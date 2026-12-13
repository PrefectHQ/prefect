"""
Routes for interacting with work queue objects.
"""

from dataclasses import dataclass
from logging import Logger
from typing import TYPE_CHECKING, Any, Awaitable, Callable, List, Optional, ParamSpec
from uuid import UUID

import sqlalchemy as sa
from docket import Docket, Execution
from fastapi import (
    Body,
    Depends,
    HTTPException,
    Path,
    WebSocket,
    status,
)
from fastapi.responses import PlainTextResponse, Response
from packaging.version import Version
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

import prefect.server.api.dependencies as dependencies
import prefect.server.models as models
import prefect.server.schemas as schemas
from prefect._internal.uuid7 import uuid7
from prefect.client.schemas.worker_channel import (
    CLEANUP_DELIVERY_CAPABILITY,
    WORK_POOL_SNAPSHOT_CAPABILITY,
    WORKER_HEARTBEAT_CAPABILITY,
    WorkerChannelCapability,
    WorkerChannelCloseReason,
    WorkerChannelProtocolError,
    WorkerHelloFrame,
    WorkerReadyFrame,
    WorkPoolSnapshotPayload,
    select_worker_channel_version,
    validate_worker_channel_frame,
)
from prefect.logging import get_logger
from prefect.server.api.validation import validate_job_variable_defaults_for_work_pool
from prefect.server.database import PrefectDBInterface, aprovide_database_interface
from prefect.server.models.deployments import mark_deployments_ready
from prefect.server.models.work_queues import (
    emit_work_queue_status_event,
    mark_work_queues_ready,
)
from prefect.server.models.workers import emit_work_pool_status_event
from prefect.server.schemas.statuses import WorkQueueStatus
from prefect.server.utilities import subscriptions
from prefect.server.utilities import worker_channel as worker_channel_utils
from prefect.server.utilities.server import PrefectRouter
from prefect.server.worker_communication.cleanup_queue import (
    WorkerCleanupQueue,
    get_worker_cleanup_queue,
)
from prefect.types import DateTime
from prefect.types._datetime import now

if TYPE_CHECKING:
    from prefect.server.database.orm_models import WorkPool as ORMWorkPool
    from prefect.server.database.orm_models import WorkQueue as ORMWorkQueue

router: PrefectRouter = PrefectRouter(
    prefix="/work_pools",
    tags=["Work Pools"],
)
logger: Logger = get_logger("prefect.server.api.workers")

P = ParamSpec("P")


def schedule_readiness_update(
    docket: Docket,
    function: Callable[P, Awaitable[None]],
    key: str,
    *,
    becoming_ready: bool,
) -> Callable[P, Awaitable[Execution]]:
    """
    Schedule a keyed readiness update from a poll.

    Polls are deduplicated by `key` so repeated polls don't pile up tasks. When
    the poll would move something to READY, any pending task is replaced
    instead: a previous attempt can be left pending with its key still known
    (for example, when a worker's claim fails during a Redis disruption) and
    would otherwise block every later poll until docket's `redelivery_timeout`.
    """
    if becoming_ready:
        return docket.replace(function, now("UTC"), key)
    return docket.add(function, key=key)


_OSS_WORKER_CHANNEL_REQUIRED_CAPABILITIES: list[WorkerChannelCapability] = [
    WORKER_HEARTBEAT_CAPABILITY,
    WORK_POOL_SNAPSHOT_CAPABILITY,
]


# -----------------------------------------------------
# --
# --
# -- Utility functions & dependencies
# --
# --
# -----------------------------------------------------


class WorkerLookups:
    async def _get_work_pool_id_from_name(
        self, session: AsyncSession, work_pool_name: str
    ) -> UUID:
        """
        Given a work pool name, return its ID. Used for translating
        user-facing APIs (which are name-based) to internal ones (which are
        id-based).
        """
        work_pool = await models.workers.read_work_pool_by_name(
            session=session,
            work_pool_name=work_pool_name,
        )
        if not work_pool:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'Work pool "{work_pool_name}" not found.',
            )

        return work_pool.id

    async def _get_default_work_queue_id_from_work_pool_name(
        self, session: AsyncSession, work_pool_name: str
    ):
        """
        Given a work pool name, return the ID of its default queue.
        Used for translating user-facing APIs (which are name-based)
        to internal ones (which are id-based).
        """
        work_pool = await models.workers.read_work_pool_by_name(
            session=session,
            work_pool_name=work_pool_name,
        )
        if not work_pool:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'Work pool "{work_pool_name}" not found.',
            )

        return work_pool.default_queue_id

    async def _get_work_queue_from_name(
        self,
        session: AsyncSession,
        work_pool_name: str,
        work_queue_name: str,
        create_queue_if_not_found: bool = False,
    ) -> "ORMWorkQueue":
        """
        Given a work pool name and work pool queue name, return the ID of the
        queue. Used for translating user-facing APIs (which are name-based) to
        internal ones (which are id-based).
        """
        work_queue = await models.workers.read_work_queue_by_name(
            session=session,
            work_pool_name=work_pool_name,
            work_queue_name=work_queue_name,
        )
        if not work_queue:
            if not create_queue_if_not_found:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=(
                        f"Work pool queue '{work_pool_name}/{work_queue_name}' not"
                        " found."
                    ),
                )
            work_pool_id = await self._get_work_pool_id_from_name(
                session=session, work_pool_name=work_pool_name
            )
            work_queue = await models.workers.create_work_queue(
                session=session,
                work_pool_id=work_pool_id,
                work_queue=schemas.actions.WorkQueueCreate(name=work_queue_name),
            )

        return work_queue

    async def _get_work_queue_id_from_name(
        self,
        session: AsyncSession,
        work_pool_name: str,
        work_queue_name: str,
        create_queue_if_not_found: bool = False,
    ) -> UUID:
        queue = await self._get_work_queue_from_name(
            session=session,
            work_pool_name=work_pool_name,
            work_queue_name=work_queue_name,
            create_queue_if_not_found=create_queue_if_not_found,
        )
        return queue.id


async def provide_worker_lookups() -> WorkerLookups:
    """
    Provide `WorkerLookups` to an API route.

    FastAPI runs a class dependency in a worker thread on every request, so
    routes depend on this function to create it on the event loop.
    """
    return WorkerLookups()


class WorkerChannelSetupError(Exception):
    def __init__(self, close_reason: WorkerChannelCloseReason, detail: str):
        super().__init__(detail)
        self.close_reason = close_reason
        self.detail = detail


@dataclass(frozen=True)
class WorkerChannelWorkPoolUpdateEvent:
    work_pool_id: UUID
    changed_fields: dict[str, dict[str, Any]]


def _worker_requested_cleanup_delivery(hello: WorkerHelloFrame) -> bool:
    return (
        CLEANUP_DELIVERY_CAPABILITY in hello.payload.requested_capabilities
        and bool(hello.payload.handled_cleanup_kinds)
        and hello.payload.max_cleanup_concurrency > 0
    )


def _accepted_worker_channel_capabilities(
    hello: WorkerHelloFrame,
    *,
    cleanup_queue_available: bool,
) -> list[WorkerChannelCapability]:
    accepted = list(_OSS_WORKER_CHANNEL_REQUIRED_CAPABILITIES)
    if cleanup_queue_available and _worker_requested_cleanup_delivery(hello):
        accepted.append(CLEANUP_DELIVERY_CAPABILITY)

    return accepted


async def _receive_worker_hello(websocket: WebSocket) -> WorkerHelloFrame:
    try:
        message = await websocket.receive_json()
        frame = validate_worker_channel_frame(message)
    except ValidationError as exc:
        raise WorkerChannelSetupError(
            WorkerChannelCloseReason.PROTOCOL_ERROR,
            "Worker channel received a malformed hello frame",
        ) from exc
    except ValueError as exc:
        raise WorkerChannelSetupError(
            WorkerChannelCloseReason.PROTOCOL_ERROR,
            "Worker channel received invalid JSON during setup",
        ) from exc

    if not isinstance(frame, WorkerHelloFrame):
        raise WorkerChannelSetupError(
            WorkerChannelCloseReason.PROTOCOL_ERROR,
            "Expected worker.hello.v1 during worker channel setup",
        )

    return frame


async def _resolve_worker_channel_work_pool(
    session: AsyncSession,
    work_pool_name: str,
    hello: WorkerHelloFrame,
) -> "ORMWorkPool":
    work_pool = await models.workers.read_work_pool_by_name(
        session=session,
        work_pool_name=work_pool_name,
    )

    default_base_job_template = hello.payload.default_base_job_template
    if work_pool is None:
        if not hello.payload.create_pool_if_not_found:
            raise WorkerChannelSetupError(
                WorkerChannelCloseReason.AUTHORIZATION_FAILED,
                "work_pool_not_found",
            )

        if work_pool_name.lower().startswith("prefect"):
            raise WorkerChannelSetupError(
                WorkerChannelCloseReason.AUTHORIZATION_FAILED,
                "work_pool_creation_unauthorized",
            )

        await validate_job_variable_defaults_for_work_pool(
            session, work_pool_name, default_base_job_template
        )
        try:
            async with session.begin_nested():
                work_pool = await models.workers.create_work_pool(
                    session=session,
                    work_pool=schemas.actions.WorkPoolCreate(
                        name=work_pool_name,
                        type=hello.payload.worker_type,
                        base_job_template=default_base_job_template,
                    ),
                )
        except sa.exc.IntegrityError:
            work_pool = await models.workers.read_work_pool_by_name(
                session=session,
                work_pool_name=work_pool_name,
            )
            if work_pool is None:
                raise
        return work_pool

    return work_pool


async def _resolve_worker_channel_work_queues(
    session: AsyncSession,
    work_pool_id: UUID,
    work_pool_name: str,
    work_queue_names: list[str],
) -> list["ORMWorkQueue"]:
    if not work_queue_names:
        return list(
            await models.workers.read_work_queues(
                session=session, work_pool_id=work_pool_id
            )
        )

    work_queues = []
    for work_queue_name in dict.fromkeys(work_queue_names):
        work_queue = await models.workers.read_work_queue_by_name(
            session=session,
            work_pool_name=work_pool_name,
            work_queue_name=work_queue_name,
        )
        if work_queue is None:
            raise WorkerChannelSetupError(
                WorkerChannelCloseReason.AUTHORIZATION_FAILED,
                "work_queue_not_found",
            )
        work_queues.append(work_queue)

    return work_queues


async def _build_worker_ready_frame(
    session: AsyncSession,
    work_pool_name: str,
    hello: WorkerHelloFrame,
    cleanup_queue_available: bool,
) -> tuple[WorkerReadyFrame, WorkerChannelWorkPoolUpdateEvent | None]:
    try:
        selected_channel_version = select_worker_channel_version(
            hello.payload.supported_channel_versions
        )
    except WorkerChannelProtocolError as exc:
        raise WorkerChannelSetupError(exc.close_reason, str(exc)) from exc

    work_pool = await _resolve_worker_channel_work_pool(
        session=session,
        work_pool_name=work_pool_name,
        hello=hello,
    )
    work_queues = await _resolve_worker_channel_work_queues(
        session=session,
        work_pool_id=work_pool.id,
        work_pool_name=work_pool_name,
        work_queue_names=hello.payload.work_queue_names,
    )
    default_base_job_template = hello.payload.default_base_job_template
    work_pool_update_event = None
    if not work_pool.base_job_template and default_base_job_template:
        previous_base_job_template = work_pool.base_job_template
        await validate_job_variable_defaults_for_work_pool(
            session, work_pool_name, default_base_job_template
        )
        updated = await models.workers.update_work_pool(
            session=session,
            work_pool_id=work_pool.id,
            work_pool=schemas.actions.WorkPoolUpdate(
                base_job_template=default_base_job_template
            ),
            emit_update_event=False,
            emit_status_change=emit_work_pool_status_event,
        )
        if updated:
            work_pool_update_event = WorkerChannelWorkPoolUpdateEvent(
                work_pool_id=work_pool.id,
                changed_fields={
                    "base_job_template": {
                        "from": previous_base_job_template,
                        "to": default_base_job_template,
                    }
                },
            )
        refreshed = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert refreshed is not None
        work_pool = refreshed

    try:
        worker = await models.workers.record_worker_heartbeat(
            session=session,
            work_pool=work_pool,
            worker_name=hello.payload.worker_name,
            heartbeat_interval_seconds=hello.payload.heartbeat_interval_seconds,
            emit_status_change=emit_work_pool_status_event,
            return_worker=True,
        )
    except Exception as exc:
        raise WorkerChannelSetupError(
            WorkerChannelCloseReason.HEARTBEAT_PERSISTENCE_FAILED,
            "worker_channel_initial_heartbeat_failed",
        ) from exc
    assert worker is not None

    refreshed_work_pool = await models.workers.read_work_pool(
        session=session, work_pool_id=work_pool.id
    )
    assert refreshed_work_pool is not None
    initial_snapshot = WorkPoolSnapshotPayload(
        snapshot_sequence=1,
        reason="initial",
        work_pool=await worker_channel_utils.build_worker_channel_work_pool_snapshot(
            session=session,
            work_pool=refreshed_work_pool,
        ),
    )

    requested_capabilities = list(dict.fromkeys(hello.payload.requested_capabilities))
    accepted = _accepted_worker_channel_capabilities(
        hello,
        cleanup_queue_available=cleanup_queue_available,
    )
    accepted_set = set(accepted)
    rejected = [
        capability
        for capability in requested_capabilities
        if capability not in accepted_set
    ]

    if rejected:
        logger.debug(
            "Worker channel capabilities rejected: "
            "work_pool=%s worker_name=%s rejected=%s",
            work_pool_name,
            hello.payload.worker_name,
            rejected,
        )

    return (
        WorkerReadyFrame(
            type="worker.ready.v1",
            id=uuid7(),
            sent_at=now("UTC"),
            payload={
                "consumer_id": hello.payload.consumer_id,
                "worker_id": worker.id,
                "selected_channel_version": selected_channel_version,
                "effective_heartbeat_interval_seconds": (
                    hello.payload.heartbeat_interval_seconds
                ),
                "accepted_capabilities": accepted,
                "rejected_capabilities": rejected,
                "effective_max_cleanup_concurrency": (
                    hello.payload.max_cleanup_concurrency
                    if CLEANUP_DELIVERY_CAPABILITY in accepted_set
                    else 0
                ),
                "resolved_work_queues": [
                    {"id": work_queue.id, "name": work_queue.name}
                    for work_queue in work_queues
                ],
                "initial_snapshot": initial_snapshot,
            },
        ),
        work_pool_update_event,
    )


# -----------------------------------------------------
# --
# --
# -- Worker Pools
# --
# --
# -----------------------------------------------------


@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_work_pool(
    work_pool: schemas.actions.WorkPoolCreate,
    db: PrefectDBInterface = Depends(aprovide_database_interface),
    prefect_client_version: Optional[str] = Depends(
        dependencies.aget_prefect_client_version
    ),
) -> schemas.responses.WorkPoolResponse:
    """
    Creates a new work pool. If a work pool with the same
    name already exists, an error will be raised.

    For more information, see https://www.prefect.io/docs/v3/concepts/work-pools.
    """
    if work_pool.name.lower().startswith("prefect"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Work pools starting with 'Prefect' are reserved for internal use.",
        )

    try:
        async with db.session_context(begin_transaction=True) as session:
            await validate_job_variable_defaults_for_work_pool(
                session, work_pool.name, work_pool.base_job_template
            )
            model = await models.workers.create_work_pool(
                session=session, work_pool=work_pool
            )

            await emit_work_pool_status_event(
                event_id=uuid7(),
                occurred=now("UTC"),
                pre_update_work_pool=None,
                work_pool=model,
            )

            ret = schemas.responses.WorkPoolResponse.model_validate(
                model, from_attributes=True
            )
            if ret.concurrency_limit is not None:
                ret.active_slots = 0
            if prefect_client_version and Version(prefect_client_version) <= Version(
                "3.3.7"
            ):
                # Client versions 3.3.7 and below do not support the default_result_storage_block_id field and will error
                # when receiving it.
                del ret.storage_configuration.default_result_storage_block_id
            return ret

    except sa.exc.IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A work pool with this name already exists.",
        )


@router.get("/{name}")
async def read_work_pool(
    work_pool_name: str = Path(..., description="The work pool name", alias="name"),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
    prefect_client_version: Optional[str] = Depends(
        dependencies.aget_prefect_client_version
    ),
) -> schemas.responses.WorkPoolResponse:
    """
    Read a work pool by name
    """

    async with db.session_context() as session:
        work_pool_id = await worker_lookups._get_work_pool_id_from_name(
            session=session, work_pool_name=work_pool_name
        )
        orm_work_pool = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool_id
        )
        work_pool = schemas.responses.WorkPoolResponse.model_validate(
            orm_work_pool, from_attributes=True
        )

        if work_pool.concurrency_limit is not None:
            work_pool.active_slots = await models.workers.count_work_pool_active_slots(
                session=session, work_pool_id=work_pool_id
            )

        if prefect_client_version and Version(prefect_client_version) <= Version(
            "3.3.7"
        ):
            # Client versions 3.3.7 and below do not support the default_result_storage_block_id field and will error
            # when receiving it.
            del work_pool.storage_configuration.default_result_storage_block_id

        return work_pool


@router.post("/filter")
async def read_work_pools(
    work_pools: Optional[schemas.filters.WorkPoolFilter] = None,
    limit: int = dependencies.LimitBody(),
    offset: int = Body(0, ge=0, le=dependencies.MAX_OFFSET),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
    prefect_client_version: Optional[str] = Depends(
        dependencies.aget_prefect_client_version
    ),
) -> List[schemas.responses.WorkPoolResponse]:
    """
    Read multiple work pools
    """
    async with db.session_context() as session:
        orm_work_pools = await models.workers.read_work_pools(
            session=session,
            work_pool_filter=work_pools,
            offset=offset,
            limit=limit,
        )
        ret = [
            schemas.responses.WorkPoolResponse.model_validate(w, from_attributes=True)
            for w in orm_work_pools
        ]
        pools_with_limit = [wp for wp in ret if wp.concurrency_limit is not None]
        if pools_with_limit:
            slot_counts = await models.workers.count_work_pool_active_slots_bulk(
                session=session,
                work_pool_ids=[wp.id for wp in pools_with_limit],
            )
            for work_pool in pools_with_limit:
                work_pool.active_slots = slot_counts.get(work_pool.id, 0)
        if prefect_client_version and Version(prefect_client_version) <= Version(
            "3.3.7"
        ):
            # Client versions 3.3.7 and below do not support the default_result_storage_block_id field and will error
            # when receiving it.
            for work_pool in ret:
                del work_pool.storage_configuration.default_result_storage_block_id
        return ret


@router.post("/count")
async def count_work_pools(
    work_pools: Optional[schemas.filters.WorkPoolFilter] = Body(None, embed=True),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> int:
    """
    Count work pools
    """
    async with db.session_context() as session:
        return await models.workers.count_work_pools(
            session=session, work_pool_filter=work_pools
        )


@router.patch("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def update_work_pool(
    work_pool: schemas.actions.WorkPoolUpdate,
    work_pool_name: str = Path(..., description="The work pool name", alias="name"),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Update a work pool
    """

    # Reserved pools can only updated pause / concurrency
    update_values = work_pool.model_dump(exclude_unset=True)
    if work_pool_name.lower().startswith("prefect") and (
        set(update_values).difference({"is_paused", "concurrency_limit"})
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Work pools starting with 'Prefect' are reserved for internal use "
                "and can only be updated to set concurrency limits or pause."
            ),
        )

    async with db.session_context(
        begin_transaction=True, with_for_update=True
    ) as session:
        work_pool_id = await worker_lookups._get_work_pool_id_from_name(
            session=session, work_pool_name=work_pool_name
        )
        updated = await models.workers.update_work_pool(
            session=session,
            work_pool_id=work_pool_id,
            work_pool=work_pool,
            emit_status_change=emit_work_pool_status_event,
        )

    if updated and worker_channel_utils.work_pool_update_triggers_snapshot(
        update_values
    ):
        await worker_channel_utils.publish_snapshot_invalidation(
            worker_channel_utils.WorkerChannelSnapshotInvalidation(
                work_pool_id=work_pool_id,
                reason="work_pool_updated",
            )
        )


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_work_pool(
    work_pool_name: str = Path(..., description="The work pool name", alias="name"),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Delete a work pool
    """

    if work_pool_name.lower().startswith("prefect"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Work pools starting with 'Prefect' are reserved for internal use and"
                " can not be deleted."
            ),
        )

    async with db.session_context(
        begin_transaction=True, with_for_update=True
    ) as session:
        work_pool_id = await worker_lookups._get_work_pool_id_from_name(
            session=session, work_pool_name=work_pool_name
        )

        deleted = await models.workers.delete_work_pool(
            session=session, work_pool_id=work_pool_id
        )

    if deleted:
        await worker_channel_utils.publish_snapshot_invalidation(
            worker_channel_utils.WorkerChannelSnapshotInvalidation(
                work_pool_id=work_pool_id,
                reason="work_pool_deleted",
                work_pool_deleted=True,
            )
        )


@router.post("/{name}/concurrency_status")
async def read_work_pool_concurrency_status(
    work_pool_name: str = Path(..., description="The work pool name", alias="name"),
    page: int = Body(1, ge=1, le=dependencies.MAX_PAGE),
    limit: int = dependencies.LimitBody(),
    flow_run_limit: int = Body(10, ge=0, le=200, description="Max flow runs per queue"),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> schemas.responses.WorkPoolConcurrencyStatus:
    """
    Read concurrency status for a work pool, including per-queue breakdown
    with flow run summaries. Queues are paginated; flow runs per queue are
    capped by flow_run_limit.
    """
    import asyncio

    from prefect.types._datetime import now as prefect_now

    queue_offset = (page - 1) * limit

    async with db.session_context() as session:
        work_pool = await models.workers.read_work_pool_by_name(
            session=session, work_pool_name=work_pool_name
        )
        if not work_pool:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Work pool {work_pool_name!r} not found.",
            )

        # Paginate queues in the DB and get total count + active slots
        # concurrently
        (
            work_queues_page,
            total_queue_count,
            total_active,
            counts_by_queue,
        ) = await asyncio.gather(
            models.workers.read_work_queues(
                session=session,
                work_pool_id=work_pool.id,
                offset=queue_offset,
                limit=limit,
            ),
            models.workers.count_work_queues(
                session=session,
                work_pool_id=work_pool.id,
            ),
            models.workers.count_work_pool_slot_holders(
                session=session,
                work_pool_id=work_pool.id,
            ),
            models.workers.count_work_pool_slot_holders_by_queue(
                session=session,
                work_pool_id=work_pool.id,
            ),
        )

        # Only fetch flow run details for the queues on this page
        page_queue_ids = [wq.id for wq in work_queues_page]
        slot_holders = await models.workers.get_work_pool_slot_holders(
            session=session,
            work_pool_id=work_pool.id,
            work_queue_ids=page_queue_ids,
            flow_run_limit=flow_run_limit,
        )

    current_time = prefect_now("UTC")

    # Group flow runs by work queue id
    runs_by_queue: dict[UUID, list[tuple]] = {}
    for run, slot_acquired_at in slot_holders:
        queue_id = run.work_queue_id
        if queue_id is not None:
            runs_by_queue.setdefault(queue_id, []).append((run, slot_acquired_at))

    def _build_summary(run, slot_acquired_at) -> schemas.responses.FlowRunSlotSummary:
        state_ts = run.state_timestamp
        return schemas.responses.FlowRunSlotSummary(
            id=run.id,
            name=run.name,
            state_type=run.state_type if run.state_type else None,
            state_name=run.state_name if run.state_name else None,
            start_time=run.start_time,
            state_timestamp=state_ts,
            time_in_current_state=((current_time - state_ts) if state_ts else None),
        )

    queue_details = []
    for wq in work_queues_page:
        display_tuples = runs_by_queue.get(wq.id, [])
        active = counts_by_queue.get(wq.id, 0)
        queue_details.append(
            schemas.responses.WorkQueueConcurrencyStatusDetail(
                queue_id=wq.id,
                queue_name=wq.name,
                active_slots=active,
                concurrency_limit=wq.concurrency_limit,
                flow_runs=[_build_summary(r, sa) for r, sa in display_tuples],
                flow_run_count=active,
            )
        )

    return schemas.responses.WorkPoolConcurrencyStatus(
        active_slots=total_active,
        concurrency_limit=work_pool.concurrency_limit,
        queues=queue_details,
        count=total_queue_count,
        limit=limit,
        pages=(total_queue_count + limit - 1) // limit if limit > 0 else 0,
        page=page,
    )


@router.post("/{name}/get_scheduled_flow_runs")
async def get_scheduled_flow_runs(
    docket: dependencies.Docket,
    work_pool_name: str = Path(..., description="The work pool name", alias="name"),
    work_queue_names: List[str] = Body(
        None, description="The names of work pool queues"
    ),
    scheduled_before: DateTime = Body(
        None, description="The maximum time to look for scheduled flow runs"
    ),
    scheduled_after: DateTime = Body(
        None, description="The minimum time to look for scheduled flow runs"
    ),
    limit: int = dependencies.LimitBody(),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> List[schemas.responses.WorkerFlowRunResponse]:
    """
    Load scheduled runs for a worker
    """
    async with db.session_context() as session:
        work_pool_id = await worker_lookups._get_work_pool_id_from_name(
            session=session, work_pool_name=work_pool_name
        )

        if not work_queue_names:
            work_queues = list(
                await models.workers.read_work_queues(
                    session=session, work_pool_id=work_pool_id
                )
            )
            # None here instructs get_scheduled_flow_runs to use the default behavior
            # of just operating on all work queues of the pool
            work_queue_ids = None
        else:
            work_queues = [
                await worker_lookups._get_work_queue_from_name(
                    session=session,
                    work_pool_name=work_pool_name,
                    work_queue_name=name,
                )
                for name in work_queue_names
            ]
            work_queue_ids = [wq.id for wq in work_queues]

        ready_work_queue_ids = [
            wq.id for wq in work_queues if wq.status == WorkQueueStatus.NOT_READY
        ]
        deployments_becoming_ready = bool(ready_work_queue_ids)
        if not deployments_becoming_ready:
            deployments_becoming_ready = (
                await models.deployments.has_not_ready_deployments(
                    session=session, work_queue_ids=[wq.id for wq in work_queues]
                )
            )

    async with db.session_context(begin_transaction=True) as session:
        queue_response = await models.workers.get_scheduled_flow_runs(
            session=session,
            work_pool_ids=[work_pool_id],
            work_queue_ids=work_queue_ids,
            scheduled_before=scheduled_before,
            scheduled_after=scheduled_after,
            limit=limit,
        )

    polled_queue_ids = [wq.id for wq in work_queues]
    # Record every poll before background-task deduplication can discard it.
    async with db.session_context(begin_transaction=True) as session:
        await models.work_queues.record_work_queue_polls(
            session=session,
            polled_work_queue_ids=polled_queue_ids,
            ready_work_queue_ids=[],
        )

    # Filtered polls only carry their own queues, so scope their keys to those
    # queues; otherwise a poll for one subset could replace another's update.
    key_scope = f"work_pool:{work_pool_id}"
    if work_queue_ids is not None:
        key_scope += ":" + ",".join(sorted(str(id) for id in set(work_queue_ids)))

    if ready_work_queue_ids:
        await schedule_readiness_update(
            docket,
            mark_work_queues_ready,
            key=f"mark_work_queues_ready:{key_scope}",
            becoming_ready=True,
        )(polled_work_queue_ids=[], ready_work_queue_ids=ready_work_queue_ids)

    await schedule_readiness_update(
        docket,
        mark_deployments_ready,
        key=f"mark_deployments_ready:{key_scope}",
        becoming_ready=deployments_becoming_ready,
    )(work_queue_ids=polled_queue_ids, skip_recently_polled=True)

    return queue_response


# -----------------------------------------------------
# --
# --
# -- Work Pool Queues
# --
# --
# -----------------------------------------------------


@router.post(
    "/{work_pool_name}/queues",
    status_code=status.HTTP_201_CREATED,
    operation_id="create_work_pool_queue",
)
async def create_work_queue(
    work_queue: schemas.actions.WorkQueueCreate,
    work_pool_name: str = Path(..., description="The work pool name"),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> schemas.responses.WorkQueueResponse:
    """
    Creates a new work pool queue. If a work pool queue with the same
    name already exists, an error will be raised.

    For more information, see https://www.prefect.io/docs/v3/concepts/work-pools#work-queues.
    """

    try:
        async with db.session_context(begin_transaction=True) as session:
            work_pool_id = await worker_lookups._get_work_pool_id_from_name(
                session=session,
                work_pool_name=work_pool_name,
            )

            model = await models.workers.create_work_queue(
                session=session,
                work_pool_id=work_pool_id,
                work_queue=work_queue,
            )

            response = schemas.responses.WorkQueueResponse.model_validate(
                model, from_attributes=True
            )
            if response.concurrency_limit is not None:
                response.active_slots = 0
    except sa.exc.IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "A work queue with this name already exists in work pool"
                " {work_pool_name!r}."
            ),
        )

    return response


@router.get("/{work_pool_name}/queues/{name}", operation_id="read_work_pool_queue")
async def read_work_queue(
    work_pool_name: str = Path(..., description="The work pool name"),
    work_queue_name: str = Path(
        ..., description="The work pool queue name", alias="name"
    ),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> schemas.responses.WorkQueueResponse:
    """
    Read a work pool queue
    """

    async with db.session_context(begin_transaction=True) as session:
        work_queue_id = await worker_lookups._get_work_queue_id_from_name(
            session=session,
            work_pool_name=work_pool_name,
            work_queue_name=work_queue_name,
        )

        model = await models.workers.read_work_queue(
            session=session, work_queue_id=work_queue_id
        )

        response = schemas.responses.WorkQueueResponse.model_validate(
            model, from_attributes=True
        )

        if response.concurrency_limit is not None:
            response.active_slots = await models.workers.count_work_queue_active_slots(
                session=session, work_queue_id=work_queue_id
            )

    return response


@router.post("/{work_pool_name}/queues/filter", operation_id="read_work_pool_queues")
async def read_work_queues(
    work_pool_name: str = Path(..., description="The work pool name"),
    work_queues: schemas.filters.WorkQueueFilter | None = None,
    limit: int = dependencies.LimitBody(),
    offset: int | None = Body(0, ge=0, le=dependencies.MAX_OFFSET),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> List[schemas.responses.WorkQueueResponse]:
    """
    Read all work pool queues
    """
    async with db.session_context() as session:
        work_pool_id = await worker_lookups._get_work_pool_id_from_name(
            session=session,
            work_pool_name=work_pool_name,
        )
        wqs = await models.workers.read_work_queues(
            session=session,
            work_pool_id=work_pool_id,
            work_queue_filter=work_queues,
            limit=limit,
            offset=offset or 0,
        )

        ret = [
            schemas.responses.WorkQueueResponse.model_validate(wq, from_attributes=True)
            for wq in wqs
        ]
        queues_with_limit = [wq for wq in ret if wq.concurrency_limit is not None]
        if queues_with_limit:
            slot_counts = await models.workers.count_work_queue_active_slots_bulk(
                session=session,
                work_queue_ids=[wq.id for wq in queues_with_limit],
            )
            for wq_response in queues_with_limit:
                wq_response.active_slots = slot_counts.get(wq_response.id, 0)

    return ret


@router.patch(
    "/{work_pool_name}/queues/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="update_work_pool_queue",
)
async def update_work_queue(
    work_queue: schemas.actions.WorkQueueUpdate,
    work_pool_name: str = Path(..., description="The work pool name"),
    work_queue_name: str = Path(
        ..., description="The work pool queue name", alias="name"
    ),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Update a work pool queue
    """
    async with db.session_context(begin_transaction=True) as session:
        await worker_lookups._get_work_pool_id_from_name(
            session=session,
            work_pool_name=work_pool_name,
        )
        work_queue_id = await worker_lookups._get_work_queue_id_from_name(
            work_pool_name=work_pool_name,
            work_queue_name=work_queue_name,
            session=session,
        )

        await models.workers.update_work_queue(
            session=session,
            work_queue_id=work_queue_id,
            work_queue=work_queue,
            emit_status_change=emit_work_queue_status_event,
        )


@router.delete(
    "/{work_pool_name}/queues/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="delete_work_pool_queue",
)
async def delete_work_queue(
    work_pool_name: str = Path(..., description="The work pool name"),
    work_queue_name: str = Path(
        ..., description="The work pool queue name", alias="name"
    ),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Delete a work pool queue
    """

    async with db.session_context(begin_transaction=True) as session:
        await worker_lookups._get_work_pool_id_from_name(
            session=session,
            work_pool_name=work_pool_name,
        )
        work_queue_id = await worker_lookups._get_work_queue_id_from_name(
            session=session,
            work_pool_name=work_pool_name,
            work_queue_name=work_queue_name,
        )

        await models.workers.delete_work_queue(
            session=session, work_queue_id=work_queue_id
        )


# -----------------------------------------------------
# --
# --
# -- Workers
# --
# --
# -----------------------------------------------------


@router.websocket("/{work_pool_name}/workers/connect")
async def worker_channel_connect(
    websocket: WebSocket,
    work_pool_name: str = Path(..., description="The work pool name"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    websocket = await subscriptions.accept_prefect_socket(
        websocket,
        require_prefect_subprotocol=True,
        authentication_failed_reason=WorkerChannelCloseReason.AUTHENTICATION_FAILED.value,
    )
    if not websocket:
        return

    try:
        hello = await _receive_worker_hello(websocket)
        cleanup_queue: WorkerCleanupQueue | None = None
        if _worker_requested_cleanup_delivery(hello):
            try:
                cleanup_queue = get_worker_cleanup_queue()
            except Exception:
                logger.exception(
                    "Worker cleanup delivery queue initialization failed; "
                    "rejecting cleanup delivery capability"
                )

        async with worker_channel_utils.messaging.ephemeral_subscription(
            worker_channel_utils.WORKER_CHANNEL_SNAPSHOT_TOPIC,
        ) as consumer_kwargs:
            async with db.session_context(
                begin_transaction=True, with_for_update=True
            ) as session:
                ready, work_pool_update_event = await _build_worker_ready_frame(
                    session=session,
                    work_pool_name=work_pool_name,
                    hello=hello,
                    cleanup_queue_available=cleanup_queue is not None,
                )

            if work_pool_update_event is not None:
                async with db.session_context() as session:
                    work_pool = await models.workers.read_work_pool(
                        session=session,
                        work_pool_id=work_pool_update_event.work_pool_id,
                    )
                    assert work_pool is not None
                    await models.workers.emit_work_pool_updated_event(
                        session=session,
                        work_pool=work_pool,
                        changed_fields=work_pool_update_event.changed_fields,
                    )
                await worker_channel_utils.publish_snapshot_invalidation(
                    worker_channel_utils.WorkerChannelSnapshotInvalidation(
                        work_pool_id=work_pool_update_event.work_pool_id,
                        reason="work_pool_updated",
                    )
                )

            connection = worker_channel_utils.WorkerChannelConnection(
                websocket=websocket,
                db=db,
                work_pool_name=work_pool_name,
                work_pool_id=ready.payload.initial_snapshot.work_pool.id,
                consumer_id=hello.payload.consumer_id,
                worker_name=hello.payload.worker_name,
                work_pool_updated=ready.payload.initial_snapshot.work_pool.updated,
                cleanup_queue=(
                    cleanup_queue
                    if CLEANUP_DELIVERY_CAPABILITY
                    in ready.payload.accepted_capabilities
                    else None
                ),
                cleanup_kinds=tuple(hello.payload.handled_cleanup_kinds),
                cleanup_work_queue_ids=tuple(
                    work_queue.id for work_queue in ready.payload.resolved_work_queues
                ),
                max_cleanup_concurrency=ready.payload.effective_max_cleanup_concurrency,
            )
            await connection.run(ready, consumer_kwargs)

    except WorkerChannelSetupError as exc:
        logger.debug(
            "Worker channel setup failed: work_pool=%s reason=%s detail=%s",
            work_pool_name,
            exc.close_reason.value,
            exc.detail,
        )
        if worker_channel_utils.WORKER_CHANNEL_CONNECTIONS is not None:
            worker_channel_utils.WORKER_CHANNEL_CONNECTIONS.labels(
                event="setup_failed"
            ).inc()
        await worker_channel_utils.close_worker_channel(websocket, exc.close_reason)
    except HTTPException as exc:
        logger.debug(
            "Worker channel setup failed HTTP validation: work_pool=%s detail=%s",
            work_pool_name,
            exc.detail,
        )
        if worker_channel_utils.WORKER_CHANNEL_CONNECTIONS is not None:
            worker_channel_utils.WORKER_CHANNEL_CONNECTIONS.labels(
                event="setup_failed"
            ).inc()
        await worker_channel_utils.close_worker_channel(
            websocket, WorkerChannelCloseReason.PROTOCOL_ERROR
        )
    except subscriptions.NORMAL_DISCONNECT_EXCEPTIONS:
        return
    except Exception:
        logger.exception(
            "Worker channel setup failed due to a transient server error: work_pool=%s",
            work_pool_name,
        )
        if worker_channel_utils.WORKER_CHANNEL_CONNECTIONS is not None:
            worker_channel_utils.WORKER_CHANNEL_CONNECTIONS.labels(
                event="setup_failed"
            ).inc()
        await worker_channel_utils.close_worker_channel(
            websocket, WorkerChannelCloseReason.TRANSIENT_SERVER_ERROR
        )


@router.post(
    "/{work_pool_name}/workers/heartbeat",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        200: {
            "description": "The worker ID when requested.",
            "content": {"text/plain": {"schema": {"type": "string", "format": "uuid"}}},
        },
    },
)
async def worker_heartbeat(
    work_pool_name: str = Path(..., description="The work pool name"),
    name: str = Body(..., description="The worker process name", embed=True),
    heartbeat_interval_seconds: Optional[int] = Body(
        None, description="The worker's heartbeat interval in seconds", embed=True
    ),
    return_id: bool = Body(
        False,
        description="Return the worker ID. Defaults to false.",
        embed=True,
    ),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> Response:
    """Record a heartbeat and optionally return the worker's ID."""
    async with db.session_context(
        begin_transaction=True, with_for_update=True
    ) as session:
        work_pool = await models.workers.read_work_pool_by_name(
            session=session,
            work_pool_name=work_pool_name,
        )
        if not work_pool:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f'Work pool "{work_pool_name}" not found.',
            )

        worker = await models.workers.record_worker_heartbeat(
            session=session,
            work_pool=work_pool,
            worker_name=name,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            emit_status_change=emit_work_pool_status_event,
            return_worker=return_id,
        )
        if worker is not None:
            return PlainTextResponse(str(worker.id))
        return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{work_pool_name}/workers/filter")
async def read_workers(
    work_pool_name: str = Path(..., description="The work pool name"),
    workers: schemas.filters.WorkerFilter | None = None,
    limit: int = dependencies.LimitBody(),
    offset: int | None = Body(0, ge=0, le=dependencies.MAX_OFFSET),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> List[schemas.responses.WorkerResponse]:
    """
    Read all worker processes
    """
    async with db.session_context() as session:
        work_pool_id = await worker_lookups._get_work_pool_id_from_name(
            session=session, work_pool_name=work_pool_name
        )
        return await models.workers.read_workers(
            session=session,
            work_pool_id=work_pool_id,
            worker_filter=workers,
            limit=limit,
            offset=offset or 0,
        )


@router.delete(
    "/{work_pool_name}/workers/{name}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_worker(
    work_pool_name: str = Path(..., description="The work pool name"),
    worker_name: str = Path(
        ..., description="The work pool's worker name", alias="name"
    ),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Delete a work pool's worker
    """

    async with db.session_context(begin_transaction=True) as session:
        work_pool_id = await worker_lookups._get_work_pool_id_from_name(
            session=session, work_pool_name=work_pool_name
        )
        deleted = await models.workers.delete_worker(
            session=session, work_pool_id=work_pool_id, worker_name=worker_name
        )
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Worker not found."
            )
