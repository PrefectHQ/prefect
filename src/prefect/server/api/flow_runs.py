"""
Routes for interacting with flow run objects.
"""

import asyncio
import csv
import datetime
import io
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from urllib.parse import quote
from uuid import UUID

import pydantic_core
import sqlalchemy as sa
from docket import Depends as DocketDepends
from docket import Docket, Retry
from fastapi import (
    Body,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
)
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy.exc import IntegrityError

import prefect.server.api.dependencies as dependencies
import prefect.server.models as models
import prefect.server.schemas as schemas
from prefect._internal.compatibility.starlette import status
from prefect._internal.schemas.serializers import from_json
from prefect.logging import get_logger
from prefect.server.api.run_history import run_history
from prefect.server.api.validation import validate_job_variables_for_deployment_flow_run
from prefect.server.api.workers import WorkerLookups, provide_worker_lookups
from prefect.server.database import PrefectDBInterface, aprovide_database_interface
from prefect.server.exceptions import FlowRunGraphTooLarge
from prefect.server.models.flow_runs import (
    DependencyResult,
    read_flow_run_graph,
)
from prefect.server.orchestration import dependencies as orchestration_dependencies
from prefect.server.orchestration.policies import (
    FlowRunOrchestrationPolicy,
    TaskRunOrchestrationPolicy,
)
from prefect.server.schemas.graph import Graph
from prefect.server.schemas.responses import (
    FlowRunBulkDeleteResponse,
    FlowRunBulkSetStateResponse,
    FlowRunOrchestrationResult,
    FlowRunPaginationResponse,
    OrchestrationResult,
)
from prefect.server.services.cancellation_cleanup import (
    maybe_schedule_cancelling_timeout_check_for_state,
)
from prefect.server.utilities.server import PrefectRouter
from prefect.types import DateTime
from prefect.types._datetime import earliest_possible_datetime, now
from prefect.utilities import schema_tools

if TYPE_CHECKING:
    import logging

logger: "logging.Logger" = get_logger("server.api")


def _resume_pause_mismatch_reason(
    state: Any,
    *,
    pause_key: Optional[str],
    state_id: Optional[UUID],
    run_input_keyset: Optional[dict[str, str]],
) -> Optional[str]:
    """Return a reject reason when a resume names a different pause."""
    if state_id is not None and state.id != state_id:
        return "Cannot resume a different pause than the one requested."
    if pause_key is not None and state.state_details.pause_key != pause_key:
        return "Cannot resume a different pause than the one requested."
    if (
        run_input_keyset is not None
        and state.state_details.run_input_keyset != run_input_keyset
    ):
        return "Cannot resume a different pause than the one requested."
    return None


router: PrefectRouter = PrefectRouter(prefix="/flow_runs", tags=["Flow Runs"])


def _json_response(content: Any) -> Response:
    """Serialize JSON-compatible flow runs, including large integer parameters."""
    return Response(
        content=pydantic_core.to_json(content, inf_nan_mode="null"),
        media_type="application/json",
    )


def _get_request_docket(request: Request) -> Docket | None:
    return getattr(request.app.state, "docket", None)


async def _maybe_schedule_cancelling_timeout_check_for_state(
    *,
    request: Request,
    flow_run_id: UUID,
    state: schemas.states.State | None,
) -> None:
    docket = _get_request_docket(request)
    if docket is None:
        return

    try:
        await maybe_schedule_cancelling_timeout_check_for_state(
            docket=docket,
            flow_run_id=flow_run_id,
            state=state,
        )
    except Exception:
        logger.exception(
            "Failed to schedule CANCELLING timeout check; allowing accepted "
            "state transition to proceed",
            extra={
                "flow_run_id": str(flow_run_id),
                "flow_run_state_id": str(state.id) if state and state.id else None,
            },
        )


@router.post("/")
async def create_flow_run(
    flow_run: schemas.actions.FlowRunCreate,
    request: Request,
    db: PrefectDBInterface = Depends(aprovide_database_interface),
    response: Response = None,  # type: ignore
    created_by: Optional[schemas.core.CreatedBy] = Depends(
        dependencies.aget_created_by
    ),
    orchestration_parameters: Dict[str, Any] = Depends(
        orchestration_dependencies.provide_flow_orchestration_parameters
    ),
    api_version: str = Depends(dependencies.aprovide_request_api_version),
    worker_lookups: WorkerLookups = Depends(provide_worker_lookups),
) -> schemas.responses.FlowRunResponse:
    """
    Create a flow run. If a flow run with the same flow_id and
    idempotency key already exists, the existing flow run will be returned.

    If no state is provided, the flow run will be created in a PENDING state.

    For more information, see https://www.prefect.io/docs/v3/concepts/flows.
    """
    # hydrate the input model into a full flow run / state model
    flow_run_object = schemas.core.FlowRun(
        **flow_run.model_dump(), created_by=created_by
    )

    # pass the request version to the orchestration engine to support compatibility code
    orchestration_parameters.update({"api-version": api_version})

    if not flow_run_object.state:
        flow_run_object.state = schemas.states.Pending()

    right_now = now("UTC")

    async with db.session_context(begin_transaction=True) as session:
        if flow_run.work_pool_name:
            if flow_run.work_queue_name:
                work_queue_id = await worker_lookups._get_work_queue_id_from_name(
                    session=session,
                    work_pool_name=flow_run.work_pool_name,
                    work_queue_name=flow_run.work_queue_name,
                )
            else:
                work_queue_id = (
                    await worker_lookups._get_default_work_queue_id_from_work_pool_name(
                        session=session,
                        work_pool_name=flow_run.work_pool_name,
                    )
                )
        else:
            work_queue_id = None

        flow_run_object.work_queue_id = work_queue_id

        model = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=flow_run_object,
            orchestration_parameters=orchestration_parameters,
        )
        created = model.created >= right_now
        timeout_check_state = (
            schemas.states.State.from_orm_without_result(model.state)
            if created and model.state
            else None
        )
        flow_run_id = model.id
        flow_run_response = schemas.responses.FlowRunResponse.model_validate(
            model, from_attributes=True
        )

    await _maybe_schedule_cancelling_timeout_check_for_state(
        request=request,
        flow_run_id=flow_run_id,
        state=timeout_check_state,
    )
    if created:
        response.status_code = status.HTTP_201_CREATED

    return flow_run_response


@router.patch("/{id:uuid}", status_code=status.HTTP_204_NO_CONTENT)
async def update_flow_run(
    flow_run: schemas.actions.FlowRunUpdate,
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Updates a flow run.
    """
    async with db.session_context(begin_transaction=True) as session:
        if flow_run.job_variables is not None:
            this_run = await models.flow_runs.read_flow_run(
                session, flow_run_id=flow_run_id
            )
            if this_run is None:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, detail="Flow run not found"
                )
            if not this_run.state:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    detail="Flow run state is required to update job variables but none exists",
                )
            if this_run.state.type != schemas.states.StateType.SCHEDULED:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Job variables for a flow run in state {this_run.state.type.name} cannot be updated",
                )
            if this_run.deployment_id is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A deployment for the flow run could not be found",
                )

            deployment = await models.deployments.read_deployment(
                session=session, deployment_id=this_run.deployment_id
            )
            if deployment is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A deployment for the flow run could not be found",
                )

            await validate_job_variables_for_deployment_flow_run(
                session, deployment, flow_run
            )

        result = await models.flow_runs.update_flow_run(
            session=session, flow_run=flow_run, flow_run_id=flow_run_id
        )
    if not result:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Flow run not found")


@router.post("/count")
async def count_flow_runs(
    flows: Optional[schemas.filters.FlowFilter] = None,
    flow_runs: Optional[schemas.filters.FlowRunFilter] = None,
    task_runs: Optional[schemas.filters.TaskRunFilter] = None,
    deployments: Optional[schemas.filters.DeploymentFilter] = None,
    work_pools: Optional[schemas.filters.WorkPoolFilter] = None,
    work_pool_queues: Optional[schemas.filters.WorkQueueFilter] = None,
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> int:
    """
    Query for flow runs.
    """
    async with db.session_context() as session:
        return await models.flow_runs.count_flow_runs(
            session=session,
            flow_filter=flows,
            flow_run_filter=flow_runs,
            task_run_filter=task_runs,
            deployment_filter=deployments,
            work_pool_filter=work_pools,
            work_queue_filter=work_pool_queues,
        )


@router.post("/lateness")
async def average_flow_run_lateness(
    flows: Optional[schemas.filters.FlowFilter] = None,
    flow_runs: Optional[schemas.filters.FlowRunFilter] = None,
    task_runs: Optional[schemas.filters.TaskRunFilter] = None,
    deployments: Optional[schemas.filters.DeploymentFilter] = None,
    work_pools: Optional[schemas.filters.WorkPoolFilter] = None,
    work_pool_queues: Optional[schemas.filters.WorkQueueFilter] = None,
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> Optional[float]:
    """
    Query for average flow-run lateness in seconds.
    """
    async with db.session_context() as session:
        if db.dialect.name == "sqlite":
            # Since we want an _average_ of the lateness we're unable to use
            # the existing FlowRun.expected_start_time_delta property as it
            # returns a timedelta and SQLite is unable to properly deal with it
            # and always returns 1970.0 as the average. This copies the same
            # logic but ensures that it returns the number of seconds instead
            # so it's compatible with SQLite.
            base_query = sa.case(
                (
                    db.FlowRun.start_time > db.FlowRun.expected_start_time,
                    sa.func.strftime("%s", db.FlowRun.start_time)
                    - sa.func.strftime("%s", db.FlowRun.expected_start_time),
                ),
                (
                    db.FlowRun.start_time.is_(None)
                    & db.FlowRun.state_type.notin_(schemas.states.TERMINAL_STATES)
                    & (db.FlowRun.expected_start_time < sa.func.datetime("now")),
                    sa.func.strftime("%s", sa.func.datetime("now"))
                    - sa.func.strftime("%s", db.FlowRun.expected_start_time),
                ),
                else_=0,
            )
        else:
            base_query = db.FlowRun.estimated_start_time_delta

        query = await models.flow_runs._apply_flow_run_filters(
            db,
            sa.select(sa.func.avg(base_query)),
            flow_filter=flows,
            flow_run_filter=flow_runs,
            task_run_filter=task_runs,
            deployment_filter=deployments,
            work_pool_filter=work_pools,
            work_queue_filter=work_pool_queues,
        )
        result = await session.execute(query)

        avg_lateness = result.scalar()

        if avg_lateness is None:
            return None
        elif isinstance(avg_lateness, datetime.timedelta):
            return avg_lateness.total_seconds()
        else:
            return avg_lateness


@router.post("/history")
async def flow_run_history(
    history_start: DateTime = Body(..., description="The history's start time."),
    history_end: DateTime = Body(..., description="The history's end time."),
    # Workaround for the fact that FastAPI does not let us configure ser_json_timedelta
    # to represent timedeltas as floats in JSON.
    history_interval_seconds: float = Body(
        ...,
        description=(
            "The size of each history interval, in seconds. Must be at least 1 second."
        ),
        json_schema_extra={"format": "time-delta"},
    ),
    flows: Optional[schemas.filters.FlowFilter] = None,
    flow_runs: Optional[schemas.filters.FlowRunFilter] = None,
    task_runs: Optional[schemas.filters.TaskRunFilter] = None,
    deployments: Optional[schemas.filters.DeploymentFilter] = None,
    work_pools: Optional[schemas.filters.WorkPoolFilter] = None,
    work_queues: Optional[schemas.filters.WorkQueueFilter] = None,
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> List[schemas.responses.HistoryResponse]:
    """
    Query for flow run history data across a given range and interval.
    """
    history_interval = datetime.timedelta(seconds=history_interval_seconds)

    if history_interval < datetime.timedelta(seconds=1):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="History interval must not be less than 1 second.",
        )

    async with db.session_context() as session:
        return await run_history(
            session=session,
            run_type="flow_run",
            history_start=history_start,
            history_end=history_end,
            history_interval=history_interval,
            flows=flows,
            flow_runs=flow_runs,
            task_runs=task_runs,
            deployments=deployments,
            work_pools=work_pools,
            work_queues=work_queues,
        )


@router.get("/{id:uuid}")
async def read_flow_run(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> schemas.responses.FlowRunResponse:
    """
    Get a flow run by id.
    """
    async with db.session_context() as session:
        flow_run = await models.flow_runs.read_flow_run(
            session=session, flow_run_id=flow_run_id
        )
        if not flow_run:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Flow run not found")
        return schemas.responses.FlowRunResponse.model_validate(
            flow_run, from_attributes=True
        )


@router.get("/{id:uuid}/graph", tags=["Flow Run Graph"])
async def read_flow_run_graph_v1(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> List[DependencyResult]:
    """
    Get a task run dependency map for a given flow run.
    """
    async with db.session_context() as session:
        return await models.flow_runs.read_task_run_dependencies(
            session=session, flow_run_id=flow_run_id
        )


@router.get("/{id:uuid}/graph-v2", tags=["Flow Run Graph"])
async def read_flow_run_graph_v2(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    since: datetime.datetime = Query(
        default=earliest_possible_datetime(),
        description="Only include runs that start or end after this time.",
    ),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> Graph:
    """
    Get a graph of the tasks and subflow runs for the given flow run
    """
    async with db.session_context() as session:
        try:
            return await read_flow_run_graph(
                session=session,
                flow_run_id=flow_run_id,
                since=since,
            )
        except FlowRunGraphTooLarge as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )


@router.post("/{id:uuid}/resume")
async def resume_flow_run(
    response: Response,
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
    run_input: Optional[dict[str, Any]] = Body(default=None, embed=True),
    pause_key: Optional[str] = Body(
        default=None,
        embed=True,
        description=(
            "If provided, resume only when the current pause has this pause key."
        ),
    ),
    state_id: Optional[UUID] = Body(
        default=None,
        embed=True,
        description=(
            "If provided, resume only when the current paused state's ID matches."
            " Unlike pause keys, state IDs stay unique across flow-run retries."
        ),
    ),
    run_input_keyset: Optional[dict[str, str]] = Body(
        default=None,
        embed=True,
        description=(
            "If provided, resume only when the current pause is waiting for this"
            " run input keyset."
        ),
    ),
    flow_policy: type[FlowRunOrchestrationPolicy] = Depends(
        orchestration_dependencies.provide_flow_policy
    ),
    task_policy: type[TaskRunOrchestrationPolicy] = Depends(
        orchestration_dependencies.provide_task_policy
    ),
    orchestration_parameters: Dict[str, Any] = Depends(
        orchestration_dependencies.provide_flow_orchestration_parameters
    ),
    api_version: str = Depends(dependencies.aprovide_request_api_version),
    client_version: Optional[str] = Depends(dependencies.aget_prefect_client_version),
) -> OrchestrationResult:
    """
    Resume a paused flow run.
    """
    right_now = now("UTC")

    async with db.session_context(
        begin_transaction=True, with_for_update=True
    ) as session:
        flow_run = await models.flow_runs.read_flow_run(
            session, flow_run_id, for_update=True
        )
        if not flow_run:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Flow run not found")
        state = flow_run.state

        if state is None or state.type != schemas.states.StateType.PAUSED:
            result = OrchestrationResult(
                state=None,
                status=schemas.responses.SetStateStatus.ABORT,
                details=schemas.responses.StateAbortDetails(
                    reason="Cannot resume a flow run that is not paused."
                ),
            )
            return result

        mismatch_reason = _resume_pause_mismatch_reason(
            state,
            pause_key=pause_key,
            state_id=state_id,
            run_input_keyset=run_input_keyset,
        )
        if mismatch_reason is not None:
            return OrchestrationResult(
                state=state,
                status=schemas.responses.SetStateStatus.REJECT,
                details=schemas.responses.StateAbortDetails(reason=mismatch_reason),
            )

        orchestration_parameters.update({"api-version": api_version})

        keyset = state.state_details.run_input_keyset

        if keyset:
            run_input = run_input or {}

            try:
                hydration_context = await schema_tools.HydrationContext.build(
                    session=session,
                    raise_on_error=True,
                    render_jinja=True,
                    render_workspace_variables=True,
                )
                run_input = schema_tools.hydrate(run_input, hydration_context) or {}
            except schema_tools.HydrationError as exc:
                return OrchestrationResult(
                    state=state,
                    status=schemas.responses.SetStateStatus.REJECT,
                    details=schemas.responses.StateAbortDetails(
                        reason=f"Error hydrating run input: {exc}",
                    ),
                )

            schema_json = await models.flow_run_input.read_flow_run_input(
                session=session, flow_run_id=flow_run.id, key=keyset["schema"]
            )

            if schema_json is None:
                return OrchestrationResult(
                    state=state,
                    status=schemas.responses.SetStateStatus.REJECT,
                    details=schemas.responses.StateAbortDetails(
                        reason="Run input schema not found."
                    ),
                )

            try:
                schema = from_json(schema_json.value)
            except ValueError:
                return OrchestrationResult(
                    state=state,
                    status=schemas.responses.SetStateStatus.REJECT,
                    details=schemas.responses.StateAbortDetails(
                        reason="Run input schema is not valid JSON."
                    ),
                )

            try:
                schema_tools.validate(run_input, schema, raise_on_error=True)
            except schema_tools.ValidationError as exc:
                return OrchestrationResult(
                    state=state,
                    status=schemas.responses.SetStateStatus.REJECT,
                    details=schemas.responses.StateAbortDetails(
                        reason=f"Reason: {exc}"
                    ),
                )
            except schema_tools.CircularSchemaRefError:
                return OrchestrationResult(
                    state=state,
                    status=schemas.responses.SetStateStatus.REJECT,
                    details=schemas.responses.StateAbortDetails(
                        reason="Invalid schema: Unable to validate schema with circular references.",
                    ),
                )

        if state.state_details.pause_reschedule:
            orchestration_result = await models.flow_runs.set_flow_run_state(
                session=session,
                flow_run_id=flow_run_id,
                state=schemas.states.Scheduled(
                    name="Resuming", scheduled_time=now("UTC")
                ),
                flow_policy=flow_policy,
                orchestration_parameters=orchestration_parameters,
                client_version=client_version,
            )
        else:
            orchestration_result = await models.flow_runs.set_flow_run_state(
                session=session,
                flow_run_id=flow_run_id,
                state=schemas.states.Running(),
                flow_policy=flow_policy,
                orchestration_parameters=orchestration_parameters,
                client_version=client_version,
            )

        if (
            keyset
            and run_input
            and orchestration_result.status == schemas.responses.SetStateStatus.ACCEPT
        ):
            # The state change is accepted, go ahead and store the validated
            # run input.
            await models.flow_run_input.create_flow_run_input(
                session=session,
                flow_run_input=schemas.core.FlowRunInput(
                    flow_run_id=flow_run_id,
                    key=keyset["response"],
                    value=pydantic_core.to_json(run_input, inf_nan_mode="null").decode(
                        "utf-8"
                    ),
                ),
            )

        # set the 201 if a new state was created
        if (
            orchestration_result.state
            and orchestration_result.state.timestamp >= right_now
        ):
            response.status_code = status.HTTP_201_CREATED
        else:
            response.status_code = status.HTTP_200_OK

        return orchestration_result


@router.post("/filter")
async def read_flow_runs(
    sort: schemas.sorting.FlowRunSort | None = Body(
        schemas.sorting.FlowRunSort.ID_DESC
    ),
    limit: int = dependencies.LimitBody(),
    offset: int = Body(0, ge=0),
    flows: schemas.filters.FlowFilter | None = None,
    flow_runs: schemas.filters.FlowRunFilter | None = None,
    task_runs: schemas.filters.TaskRunFilter | None = None,
    deployments: schemas.filters.DeploymentFilter | None = None,
    work_pools: schemas.filters.WorkPoolFilter | None = None,
    work_pool_queues: schemas.filters.WorkQueueFilter | None = None,
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> List[schemas.responses.FlowRunResponse]:
    """
    Query for flow runs.
    """
    async with db.session_context() as session:
        db_flow_runs = await models.flow_runs.read_flow_runs(
            session=session,
            flow_filter=flows,
            flow_run_filter=flow_runs,
            task_run_filter=task_runs,
            deployment_filter=deployments,
            work_pool_filter=work_pools,
            work_queue_filter=work_pool_queues,
            offset=offset,
            limit=limit,
            sort=sort or schemas.sorting.FlowRunSort.ID_DESC,
        )

        # Instead of relying on fastapi.encoders.jsonable_encoder to convert the
        # response to JSON, we do so more efficiently ourselves.
        # In particular, the FastAPI encoder is very slow for large, nested objects.
        # See: https://github.com/tiangolo/fastapi/issues/1224
        encoded = [
            schemas.responses.FlowRunResponse.model_validate(
                fr, from_attributes=True
            ).model_dump(mode="json")
            for fr in db_flow_runs
        ]
        return _json_response(encoded)


@router.delete("/{id:uuid}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_flow_run(
    docket: dependencies.Docket,
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Delete a flow run by id.
    """
    async with db.session_context(begin_transaction=True) as session:
        result = await models.flow_runs.delete_flow_run(
            session=session, flow_run_id=flow_run_id
        )
    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Flow run not found"
        )
    await docket.add(
        delete_flow_run_logs,
        key=f"delete_flow_run_logs:{flow_run_id}",
    )(flow_run_id=flow_run_id)


async def delete_flow_run_logs(
    *,
    db: PrefectDBInterface = DocketDepends(aprovide_database_interface),
    flow_run_id: UUID,
    retry: Retry = Retry(attempts=5, delay=datetime.timedelta(seconds=0.5)),
) -> None:
    async with db.session_context(begin_transaction=True) as session:
        await models.logs.delete_logs(
            session=session,
            log_filter=schemas.filters.LogFilter(
                flow_run_id=schemas.filters.LogFilterFlowRunId(any_=[flow_run_id])
            ),
        )


BULK_OPERATION_LIMIT = 50


@router.post("/bulk_delete")
async def bulk_delete_flow_runs(
    docket: dependencies.Docket,
    flow_runs: Optional[schemas.filters.FlowRunFilter] = Body(
        None, description="Filter criteria for flow runs to delete"
    ),
    limit: int = Body(
        BULK_OPERATION_LIMIT,
        ge=1,
        le=BULK_OPERATION_LIMIT,
        description=f"Maximum number of flow runs to delete. Defaults to {BULK_OPERATION_LIMIT}.",
    ),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> FlowRunBulkDeleteResponse:
    """
    Bulk delete flow runs matching the specified filter criteria.

    Returns the IDs of flow runs that were deleted.
    """
    async with db.session_context(begin_transaction=True) as session:
        # Query matching flow runs
        db_flow_runs = await models.flow_runs.read_flow_runs(
            session=session,
            flow_run_filter=flow_runs,
            limit=limit,
        )

        if not db_flow_runs:
            return FlowRunBulkDeleteResponse(deleted=[])

        flow_run_ids = [fr.id for fr in db_flow_runs]

        # Delete flow runs
        deleted_ids = await models.flow_runs.delete_flow_runs(
            session=session,
            flow_run_ids=flow_run_ids,
        )

    # Queue log cleanup for each deleted flow run
    for flow_run_id in deleted_ids:
        await docket.add(
            delete_flow_run_logs,
            key=f"delete_flow_run_logs:{flow_run_id}",
        )(flow_run_id=flow_run_id)

    return FlowRunBulkDeleteResponse(deleted=deleted_ids)


@router.post("/bulk_set_state")
async def bulk_set_flow_run_state(
    request: Request,
    flow_runs: Optional[schemas.filters.FlowRunFilter] = Body(
        None, description="Filter criteria for flow runs to update"
    ),
    state: schemas.actions.StateCreate = Body(..., description="The state to set"),
    force: bool = Body(
        False,
        description=(
            "If false, orchestration rules will be applied that may alter or prevent"
            " the state transition. If True, orchestration rules are not applied."
        ),
    ),
    limit: int = Body(
        BULK_OPERATION_LIMIT,
        ge=1,
        le=BULK_OPERATION_LIMIT,
        description=f"Maximum number of flow runs to update. Defaults to {BULK_OPERATION_LIMIT}.",
    ),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
    flow_policy: type[FlowRunOrchestrationPolicy] = Depends(
        orchestration_dependencies.provide_flow_policy
    ),
    orchestration_parameters: Dict[str, Any] = Depends(
        orchestration_dependencies.provide_flow_orchestration_parameters
    ),
    api_version: str = Depends(dependencies.aprovide_request_api_version),
    client_version: Optional[str] = Depends(dependencies.aget_prefect_client_version),
) -> FlowRunBulkSetStateResponse:
    """
    Bulk set state for flow runs matching the specified filter criteria.

    Returns the orchestration results for each flow run.
    """
    orchestration_parameters.update({"api-version": api_version})

    async with db.session_context() as session:
        # Query matching flow runs
        db_flow_runs = await models.flow_runs.read_flow_runs(
            session=session,
            flow_run_filter=flow_runs,
            limit=limit,
        )

    if not db_flow_runs:
        return FlowRunBulkSetStateResponse(results=[])

    results: List[FlowRunOrchestrationResult] = []

    # Process flow runs sequentially to avoid session conflicts
    for flow_run in db_flow_runs:
        state_to_schedule: schemas.states.State | None = None
        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as session:
            try:
                orchestration_result = await models.flow_runs.set_flow_run_state(
                    session=session,
                    flow_run_id=flow_run.id,
                    state=schemas.states.State.model_validate(state),
                    force=force,
                    flow_policy=flow_policy,
                    orchestration_parameters=orchestration_parameters,
                    client_version=client_version,
                )
                results.append(
                    FlowRunOrchestrationResult(
                        flow_run_id=flow_run.id,
                        status=orchestration_result.status,
                        state=orchestration_result.state,
                        details=orchestration_result.details,
                    )
                )
                if (
                    orchestration_result.status
                    == schemas.responses.SetStateStatus.ACCEPT
                ):
                    state_to_schedule = orchestration_result.state
            except Exception as e:
                results.append(
                    FlowRunOrchestrationResult(
                        flow_run_id=flow_run.id,
                        status=schemas.responses.SetStateStatus.ABORT,
                        state=None,
                        details=schemas.responses.StateAbortDetails(reason=str(e)),
                    )
                )
                continue

        if state_to_schedule is not None:
            await _maybe_schedule_cancelling_timeout_check_for_state(
                request=request,
                flow_run_id=flow_run.id,
                state=state_to_schedule,
            )

    return FlowRunBulkSetStateResponse(results=results)


@router.post("/{id:uuid}/set_state")
async def set_flow_run_state(
    response: Response,
    request: Request,
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    state: schemas.actions.StateCreate = Body(..., description="The intended state."),
    force: bool = Body(
        False,
        description=(
            "If false, orchestration rules will be applied that may alter or prevent"
            " the state transition. If True, orchestration rules are not applied."
        ),
    ),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
    flow_policy: type[FlowRunOrchestrationPolicy] = Depends(
        orchestration_dependencies.provide_flow_policy
    ),
    orchestration_parameters: Dict[str, Any] = Depends(
        orchestration_dependencies.provide_flow_orchestration_parameters
    ),
    api_version: str = Depends(dependencies.aprovide_request_api_version),
    client_version: Optional[str] = Depends(dependencies.aget_prefect_client_version),
) -> OrchestrationResult:
    """Set a flow run state, invoking any orchestration rules."""

    # pass the request version to the orchestration engine to support compatibility code
    orchestration_parameters.update({"api-version": api_version})

    right_now = now("UTC")

    # create the state
    async with db.session_context(
        begin_transaction=True, with_for_update=True
    ) as session:
        orchestration_result = await models.flow_runs.set_flow_run_state(
            session=session,
            flow_run_id=flow_run_id,
            # convert to a full State object
            state=schemas.states.State.model_validate(state),
            force=force,
            flow_policy=flow_policy,
            orchestration_parameters=orchestration_parameters,
            client_version=client_version,
        )

    if orchestration_result.status == schemas.responses.SetStateStatus.ACCEPT:
        await _maybe_schedule_cancelling_timeout_check_for_state(
            request=request,
            flow_run_id=flow_run_id,
            state=orchestration_result.state,
        )

    # set the 201 if a new state was created
    if orchestration_result.state and orchestration_result.state.timestamp >= right_now:
        response.status_code = status.HTTP_201_CREATED
    else:
        response.status_code = status.HTTP_200_OK

    return orchestration_result


@router.post("/{id:uuid}/input", status_code=status.HTTP_201_CREATED)
async def create_flow_run_input(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    key: str = Body(..., description="The input key"),
    value: bytes = Body(..., description="The value of the input"),
    sender: Optional[str] = Body(None, description="The sender of the input"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Create a key/value input for a flow run.
    """
    async with db.session_context() as session:
        try:
            await models.flow_run_input.create_flow_run_input(
                session=session,
                flow_run_input=schemas.core.FlowRunInput(
                    flow_run_id=flow_run_id,
                    key=key,
                    sender=sender,
                    value=value.decode(),
                ),
            )
            await session.commit()

        except IntegrityError as exc:
            if "unique constraint" in str(exc).lower():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="A flow run input with this key already exists.",
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Flow run not found"
                )


@router.post("/{id:uuid}/input/filter")
async def filter_flow_run_input(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    prefix: str = Body(..., description="The input key prefix", embed=True),
    limit: int = Body(
        1, description="The maximum number of results to return", embed=True
    ),
    exclude_keys: List[str] = Body(
        [], description="Exclude inputs with these keys", embed=True
    ),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> List[schemas.core.FlowRunInput]:
    """
    Filter flow run inputs by key prefix
    """
    async with db.session_context() as session:
        return await models.flow_run_input.filter_flow_run_input(
            session=session,
            flow_run_id=flow_run_id,
            prefix=prefix,
            limit=limit,
            exclude_keys=exclude_keys,
        )


@router.get("/{id:uuid}/input/{key}")
async def read_flow_run_input(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    key: str = Path(..., description="The input key", alias="key"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> PlainTextResponse:
    """
    Create a value from a flow run input
    """

    async with db.session_context() as session:
        flow_run_input = await models.flow_run_input.read_flow_run_input(
            session=session, flow_run_id=flow_run_id, key=key
        )

    if flow_run_input:
        return PlainTextResponse(flow_run_input.value)
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Flow run input not found"
        )


@router.delete("/{id:uuid}/input/{key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_flow_run_input(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    key: str = Path(..., description="The input key", alias="key"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Delete a flow run input
    """

    async with db.session_context() as session:
        deleted = await models.flow_run_input.delete_flow_run_input(
            session=session, flow_run_id=flow_run_id, key=key
        )
        await session.commit()

        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Flow run input not found"
            )


@router.post("/paginate")
async def paginate_flow_runs(
    sort: schemas.sorting.FlowRunSort = Body(schemas.sorting.FlowRunSort.ID_DESC),
    limit: int = dependencies.LimitBody(),
    page: int = Body(1, ge=1),
    flows: Optional[schemas.filters.FlowFilter] = None,
    flow_runs: Optional[schemas.filters.FlowRunFilter] = None,
    task_runs: Optional[schemas.filters.TaskRunFilter] = None,
    deployments: Optional[schemas.filters.DeploymentFilter] = None,
    work_pools: Optional[schemas.filters.WorkPoolFilter] = None,
    work_pool_queues: Optional[schemas.filters.WorkQueueFilter] = None,
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> FlowRunPaginationResponse:
    """
    Pagination query for flow runs.
    """
    offset = (page - 1) * limit

    async def get_runs():
        async with db.session_context() as session:
            return await models.flow_runs.read_flow_runs(
                session=session,
                flow_filter=flows,
                flow_run_filter=flow_runs,
                task_run_filter=task_runs,
                deployment_filter=deployments,
                work_pool_filter=work_pools,
                work_queue_filter=work_pool_queues,
                offset=offset,
                limit=limit,
                sort=sort,
            )

    async def get_count():
        async with db.session_context() as session:
            return await models.flow_runs.count_flow_runs(
                session=session,
                flow_filter=flows,
                flow_run_filter=flow_runs,
                task_run_filter=task_runs,
                deployment_filter=deployments,
                work_pool_filter=work_pools,
                work_queue_filter=work_pool_queues,
            )

    runs, count = await asyncio.gather(get_runs(), get_count())

    # Instead of relying on fastapi.encoders.jsonable_encoder to convert the
    # response to JSON, we do so more efficiently ourselves.
    # In particular, the FastAPI encoder is very slow for large, nested objects.
    # See: https://github.com/tiangolo/fastapi/issues/1224
    results = [
        schemas.responses.FlowRunResponse.model_validate(run, from_attributes=True)
        for run in runs
    ]

    response = FlowRunPaginationResponse(
        results=results,
        count=count,
        limit=limit,
        pages=(count + limit - 1) // limit if limit > 0 else 0,
        page=page,
    ).model_dump(mode="json")

    return _json_response(response)


FLOW_RUN_LOGS_DOWNLOAD_PAGE_LIMIT = 1000


@router.get("/{id:uuid}/logs/download")
async def download_logs(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> StreamingResponse:
    """
    Download all flow run logs as a CSV file, collecting all logs until there are no more logs to retrieve.
    """
    async with db.session_context() as session:
        flow_run = await models.flow_runs.read_flow_run(
            session=session, flow_run_id=flow_run_id
        )

        if not flow_run:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Flow run not found")

        filename = quote(f"{flow_run.name}-logs.csv", safe="")

    async def generate():

        data = io.StringIO()
        csv_writer = csv.writer(data)

        csv_writer.writerow(
            [
                "timestamp",
                "level",
                "flow_run_id",
                "task_run_id",
                "message",
                "worker_id",
                "worker_name",
            ]
        )
        data.seek(0)
        yield data.read()
        data.seek(0)
        data.truncate(0)

        offset = 0
        limit = FLOW_RUN_LOGS_DOWNLOAD_PAGE_LIMIT

        async with db.session_context() as session:
            while True:
                results = await models.logs.read_flow_run_logs_with_worker_names(
                    session=session,
                    flow_run_id=flow_run_id,
                    offset=offset,
                    limit=limit,
                )

                if not results:
                    break

                offset += limit

                for log, worker_name in results:
                    # Keep worker names that resemble formulas as text in spreadsheets.
                    if worker_name and (
                        worker_name.startswith(("\t", "\r", "\n"))
                        or worker_name.lstrip().startswith(("=", "+", "-", "@"))
                    ):
                        worker_name = f"'{worker_name}"
                    csv_writer.writerow(
                        [
                            log.timestamp,
                            log.level,
                            log.flow_run_id,
                            log.task_run_id,
                            log.message,
                            log.worker_id,
                            worker_name,
                        ]
                    )
                    data.seek(0)
                    yield data.read()
                    data.seek(0)
                    data.truncate(0)

    return StreamingResponse(
        generate(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"flow-run-logs.csv\"; filename*=UTF-8''{filename}"
            )
        },
    )


@router.patch("/{id:uuid}/labels", status_code=status.HTTP_204_NO_CONTENT)
async def update_flow_run_labels(
    flow_run_id: UUID = Path(..., description="The flow run id", alias="id"),
    labels: Dict[str, Any] = Body(..., description="The labels to update"),
    db: PrefectDBInterface = Depends(aprovide_database_interface),
) -> None:
    """
    Update the labels of a flow run.
    """
    async with db.session_context(begin_transaction=True) as session:
        await models.flow_runs.update_flow_run_labels(
            session=session, flow_run_id=flow_run_id, labels=labels
        )
