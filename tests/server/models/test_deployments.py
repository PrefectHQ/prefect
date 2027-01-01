import asyncio
import contextlib
import datetime
import sqlite3
from collections.abc import Callable
from typing import Any, List
from uuid import UUID, uuid4

import anyio
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from prefect.server import models, schemas
from prefect.server.database import PrefectDBInterface, orm_models
from prefect.server.database.dependencies import provide_database_interface
from prefect.server.events.clients import AssertingEventsClient
from prefect.server.schemas import filters, states
from prefect.server.schemas.states import StateType
from prefect.server.schemas.statuses import DeploymentStatus
from prefect.server.utilities.database import get_max_query_parameters
from prefect.settings import (
    PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS,
    PREFECT_SERVER_SERVICES_FOREMAN_DEPLOYMENT_LAST_POLLED_TIMEOUT_SECONDS,
    temporary_settings,
)
from prefect.types._datetime import now, start_of_day

pytestmark = pytest.mark.clear_db


class TestCreateDeployment:
    async def test_create_deployment_succeeds(self, session, flow):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                parameters={"foo": "bar"},
                tags=["foo", "bar"],
            ),
        )
        assert deployment.name == "My Deployment"
        assert deployment.flow_id == flow.id
        assert deployment.parameters == {"foo": "bar"}
        assert deployment.tags == ["foo", "bar"]
        assert deployment.global_concurrency_limit is None

    async def test_creating_a_deployment_with_existing_work_queue_is_ok(
        self, session, flow, work_queue
    ):
        # work_queue fixture creates a work queue with name "wq-1"
        wq = await models.work_queues.read_work_queue_by_name(
            session=session, name=work_queue.name
        )
        assert wq == work_queue

        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="d1",
                work_queue_name=work_queue.name,
                flow_id=flow.id,
            ),
        )
        await session.commit()

    async def test_creating_a_deployment_does_not_create_work_queue(
        self, session, flow
    ):
        # There was an issue where create_deployment always created a work queue when its name was provided.
        # This test ensures that this no longer happens. See: https://github.com/PrefectHQ/prefect/pull/9046
        wq = await models.work_queues.read_work_queue_by_name(
            session=session, name="wq-1"
        )
        assert wq is None

        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="d1",
                work_queue_name="wq-1",
                flow_id=flow.id,
            ),
        )
        await session.commit()

        wq = await models.work_queues.read_work_queue_by_name(
            session=session, name="wq-1"
        )
        assert wq is None

    async def test_create_deployment_with_work_pool(self, session, flow, work_queue):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                work_queue_id=work_queue.id,
            ),
        )

        assert deployment.work_queue_id == work_queue.id

    async def test_create_deployment_updates_existing_deployment(
        self,
        session,
        flow,
    ):
        openapi_schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "foo": {"title": "foo", "default": "Will", "type": "string"}
            },
        }
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                parameter_openapi_schema=openapi_schema,
            ),
        )
        original_update_time = deployment.updated

        assert deployment.name == "My Deployment"
        assert deployment.flow_id == flow.id
        assert deployment.parameters == {}
        assert deployment.parameter_openapi_schema == openapi_schema
        assert deployment.tags == []

        await anyio.sleep(1)  # Sleep so update time is easy to differentiate

        schedule = schemas.schedules.IntervalSchedule(
            interval=datetime.timedelta(days=1)
        )

        openapi_schema["properties"]["new"] = {
            "title": "new",
            "default": True,
            "type": "bool",
        }
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                schedules=[schemas.core.DeploymentSchedule(schedule=schedule)],
                parameters={"foo": "bar"},
                parameter_openapi_schema=openapi_schema,
                tags=["foo", "bar"],
            ),
        )

        assert deployment.name == "My Deployment"
        assert deployment.flow_id == flow.id
        assert not deployment.paused
        assert len(deployment.schedules) == 1
        assert deployment.schedules[0].schedule == schedule
        assert deployment.parameters == {"foo": "bar"}
        assert deployment.parameter_openapi_schema == openapi_schema
        assert deployment.tags == ["foo", "bar"]
        assert deployment.updated > original_update_time

    async def test_create_deployment_upsert_clears_job_variables_with_empty_dict(
        self, session, flow
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                job_variables={"env": {"FOO": "bar"}},
            ),
        )
        assert deployment.job_variables == {"env": {"FOO": "bar"}}

        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                job_variables={},
            ),
        )
        assert deployment.job_variables == {}

    async def test_create_deployment_with_schedule(self, session, flow, flow_function):
        schedule = schemas.schedules.IntervalSchedule(
            interval=datetime.timedelta(days=1)
        )
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                schedules=[schemas.core.DeploymentSchedule(schedule=schedule)],
            ),
        )
        assert deployment.name == "My Deployment"
        assert deployment.flow_id == flow.id
        assert len(deployment.schedules) == 1
        assert deployment.schedules[0].schedule == schedule

    async def test_create_deployment_with_created_by(self, session, flow):
        created_by = schemas.core.CreatedBy(
            id=uuid4(), type="A-TYPE", display_value="creator-of-things"
        )
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My New Deployment",
                flow_id=flow.id,
                created_by=created_by,
                tags=["tag1"],
            ),
        )

        assert deployment.created_by
        assert deployment.created_by.id == created_by.id
        assert deployment.created_by.display_value == created_by.display_value
        assert deployment.created_by.type == created_by.type

        # created_by unaffected by upsert
        new_created_by = schemas.core.CreatedBy(
            id=uuid4(), type="B-TYPE", display_value="other-creator-of-things"
        )
        updated_deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My New Deployment",
                flow_id=flow.id,
                created_by=new_created_by,
                tags=["tag2"],
            ),
        )
        # confirm upsert
        assert deployment.id == updated_deployment.id
        assert updated_deployment.tags == ["tag2"]
        # confirm created_by unaffected
        assert updated_deployment.created_by.id == created_by.id
        assert updated_deployment.created_by.display_value == created_by.display_value
        assert updated_deployment.created_by.type == created_by.type

    async def test_create_deployment_with_updated_by(self, session, flow):
        updated_by = schemas.core.UpdatedBy(
            id=uuid4(), type="A-TYPE", display_value="updator-of-things"
        )
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My New Deployment",
                flow_id=flow.id,
                updated_by=updated_by,
            ),
        )

        assert deployment.updated_by
        assert deployment.updated_by.id == updated_by.id
        assert deployment.updated_by.display_value == updated_by.display_value
        assert deployment.updated_by.type == updated_by.type

        # updated_by updated via upsert
        new_updated_by = schemas.core.UpdatedBy(
            id=uuid4(), type="B-TYPE", display_value="other-updator-of-things"
        )
        updated_deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My New Deployment",
                flow_id=flow.id,
                updated_by=new_updated_by,
            ),
        )
        # confirm updated_by upsert
        assert deployment.id == updated_deployment.id
        assert updated_deployment.updated_by.id == new_updated_by.id
        assert (
            updated_deployment.updated_by.display_value == new_updated_by.display_value
        )
        assert updated_deployment.updated_by.type == new_updated_by.type

    async def test_create_deployment_with_concurrency_limit(
        self, session: AsyncSession, flow: orm_models.Flow
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                concurrency_limit=2,
            ),
        )
        assert deployment is not None
        assert deployment._concurrency_limit == 2

        assert deployment.global_concurrency_limit is not None
        assert deployment.global_concurrency_limit.limit == 2

    async def test_create_deployment_with_global_concurrency_limit_id(
        self, session: AsyncSession, flow: orm_models.Flow
    ):
        # Create a global concurrency limit first
        global_limit = await models.concurrency_limits_v2.create_concurrency_limit(
            session=session,
            concurrency_limit=schemas.core.ConcurrencyLimitV2(
                name="test-limit",
                limit=3,
            ),
        )

        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                concurrency_limit_id=global_limit.id,
            ),
        )
        assert deployment is not None
        assert deployment.concurrency_limit_id == global_limit.id
        assert deployment.global_concurrency_limit.id == global_limit.id
        assert deployment.global_concurrency_limit.limit == 3

    async def test_create_deployment_with_nonexistent_concurrency_limit_id(
        self, session: AsyncSession, flow: orm_models.Flow
    ):
        nonexistent_id = uuid4()
        with pytest.raises(sa.exc.IntegrityError):
            await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name="My Deployment",
                    flow_id=flow.id,
                    concurrency_limit_id=nonexistent_id,
                ),
            )

    async def test_create_deployment_retains_concurrency_limit_if_not_provided_on_upsert(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        """Ensure that old prefect clients that don't know about concurrency limits can still use them server-side.
        This means that if a deployment has a concurrency limit (possibly created through the Cloud UI), but the client
        is an old version that doesn't know about concurrency limits, then when using `prefect deploy`, the old client
        should not remove the concurrency limit from the existing deployment.
        """
        await models.deployments.update_deployment(
            session,
            deployment.id,
            schemas.actions.DeploymentUpdate(concurrency_limit=5),
        )
        await session.commit()
        await session.refresh(deployment)
        gcl_id = deployment.concurrency_limit_id

        updated_deployment = await models.deployments.create_deployment(
            session,
            schemas.core.Deployment(
                id=deployment.id,
                name=deployment.name,
                flow_id=deployment.flow_id,
                # no explicit concurrency_limit set
            ),
        )

        assert updated_deployment is not None
        assert updated_deployment.global_concurrency_limit is not None
        assert updated_deployment.global_concurrency_limit.limit == 5
        assert updated_deployment.concurrency_limit_id == gcl_id
        assert updated_deployment._concurrency_limit == 5

        assert (
            await models.concurrency_limits_v2.read_concurrency_limit(session, gcl_id)
            is not None
        ), "Expected the concurrency limit to still exist, but it does not"

    async def test_create_deployment_can_remove_concurrency_limit_on_upsert(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        await models.deployments.update_deployment(
            session,
            deployment.id,
            schemas.actions.DeploymentUpdate(concurrency_limit=5),
        )
        await session.commit()
        assert deployment.global_concurrency_limit is not None
        assert deployment.global_concurrency_limit.limit == 5
        gcl_id = deployment.concurrency_limit_id

        updated_deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                id=deployment.id,
                name=deployment.name,
                flow_id=deployment.flow_id,
                concurrency_limit=None,
            ),
        )

        assert updated_deployment.global_concurrency_limit is None
        assert updated_deployment.concurrency_limit_id is None
        assert updated_deployment._concurrency_limit is None

        assert (
            await models.concurrency_limits_v2.read_concurrency_limit(session, gcl_id)
            is None
        ), "Expected the concurrency limit to be deleted, but it was not"

    async def test_create_deployment_with_concurrency_options(self, session, flow):
        concurrency_options = schemas.core.ConcurrencyOptions(
            collision_strategy="ENQUEUE",
        )
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                concurrency_limit=42,
                concurrency_options=concurrency_options,
            ),
        )
        assert deployment._concurrency_limit == 42
        assert deployment.global_concurrency_limit.limit == 42
        assert (
            deployment.concurrency_options.collision_strategy
            == concurrency_options.collision_strategy
        )


class TestReadDeployment:
    async def test_read_deployment(self, session, flow, flow_function):
        # create a deployment to read
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
            ),
        )
        assert deployment.name == "My Deployment"

        read_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert deployment.id == read_deployment.id
        assert deployment.name == read_deployment.name

    async def test_read_deployment_returns_none_if_does_not_exist(self, session):
        result = await models.deployments.read_deployment(
            session=session, deployment_id=str(uuid4())
        )
        assert result is None

    async def test_read_deployment_by_name(self, session, flow, flow_function):
        # create a deployment to read
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
            ),
        )
        assert deployment.name == "My Deployment"

        read_deployment = await models.deployments.read_deployment_by_name(
            session=session,
            name=deployment.name,
            flow_name=flow.name,
        )
        assert deployment.id == read_deployment.id
        assert deployment.name == read_deployment.name

    async def test_read_deployment_by_name_does_not_return_deployments_from_other_flows(
        self, session, flow_function
    ):
        flow_1, flow_2 = [
            await models.flows.create_flow(
                session=session, flow=schemas.core.Flow(name=f"my-flow-{i}")
            )
            for i in range(2)
        ]

        deployment_1 = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow_1.id,
            ),
        )
        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow_2.id,
            ),
        )

        read_deployment = await models.deployments.read_deployment_by_name(
            session=session,
            name=deployment_1.name,
            flow_name=flow_1.name,
        )
        assert read_deployment.id == deployment_1.id

    async def test_read_deployment_by_name_returns_none_if_does_not_exist(
        self, session
    ):
        result = await models.deployments.read_deployment_by_name(
            session=session,
            name=str(uuid4()),
            flow_name=str(uuid4()),
        )
        assert result is None


class TestReadDeployments:
    @pytest.fixture
    async def deployment_id_1(self):
        return uuid4()

    @pytest.fixture
    async def deployment_id_2(self):
        return uuid4()

    @pytest.fixture
    async def deployment_id_3(self):
        return uuid4()

    @pytest.fixture
    async def filter_data(
        self,
        session,
        flow,
        flow_function,
        deployment_id_1,
        deployment_id_2,
        deployment_id_3,
    ):
        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                id=deployment_id_1,
                name="My Deployment",
                flow_id=flow.id,
                paused=False,
            ),
        )
        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                id=deployment_id_2,
                name="Another Deployment",
                flow_id=flow.id,
                tags=["tb12"],
                paused=False,
            ),
        )
        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                id=deployment_id_3,
                name="Yet Another Deployment",
                flow_id=flow.id,
                tags=["tb12", "goat"],
                paused=True,
            ),
        )

    async def test_read_deployments(self, filter_data, session):
        read_deployments = await models.deployments.read_deployments(session=session)
        assert len(read_deployments) == 3

    async def test_read_deployments_applies_limit(self, filter_data, session):
        read_deployments = await models.deployments.read_deployments(
            session=session, limit=1
        )
        assert len(read_deployments) == 1

    async def test_read_deployments_applies_offset(
        self, deployment_id_1, filter_data, session
    ):
        read_deployments = await models.deployments.read_deployments(
            session=session, offset=1, limit=1
        )
        # sorts by name by default
        assert {deployment.id for deployment in read_deployments} == {deployment_id_1}

    async def test_read_deployments_returns_empty_list(self, session):
        read_deployments = await models.deployments.read_deployments(session=session)
        assert len(read_deployments) == 0

    async def test_read_deployment_filters_by_id(
        self, filter_data, deployment_id_1, session
    ):
        result = await models.deployments.read_deployments(
            session=session,
            deployment_filter=filters.DeploymentFilter(
                id=filters.DeploymentFilterId(any_=[deployment_id_1]),
            ),
        )
        assert {res.id for res in result} == {deployment_id_1}

    async def test_read_deployment_filters_by_name(
        self, filter_data, deployment_id_2, session
    ):
        result = await models.deployments.read_deployments(
            session=session,
            deployment_filter=filters.DeploymentFilter(
                name=filters.DeploymentFilterName(any_=["Another Deployment"]),
            ),
        )
        assert {res.id for res in result} == {deployment_id_2}

    async def test_read_deployment_filters_by_paused(
        self, filter_data, deployment_id_3, session
    ):
        result = await models.deployments.read_deployments(
            session=session,
            deployment_filter=filters.DeploymentFilter(
                paused=filters.DeploymentFilterPaused(eq_=True)
            ),
        )
        assert {res.id for res in result} == {deployment_id_3}

    async def test_read_deployment_filters_filters_by_tags(
        self, filter_data, deployment_id_1, deployment_id_3, session
    ):
        result = await models.deployments.read_deployments(
            session=session,
            deployment_filter=filters.DeploymentFilter(
                tags=filters.DeploymentFilterTags(all_=["goat"])
            ),
        )
        assert {res.id for res in result} == {deployment_id_3}
        result = await models.deployments.read_deployments(
            session=session,
            deployment_filter=filters.DeploymentFilter(
                tags=filters.DeploymentFilterTags(is_null_=True)
            ),
        )
        assert {res.id for res in result} == {deployment_id_1}


class TestDeleteDeployment:
    async def test_delete_deployment(self, session, flow, flow_function):
        # create a deployment to delete

        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
            ),
        )
        assert deployment.name == "My Deployment"

        assert await models.deployments.delete_deployment(
            session=session, deployment_id=deployment.id
        )

        # make sure the deployment is deleted
        result = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert result is None

    async def test_delete_deployment_returns_false_if_does_not_exist(self, session):
        result = await models.deployments.delete_deployment(
            session=session, deployment_id=str(uuid4())
        )
        assert result is False

    async def test_delete_deployment_with_concurrency_limit(self, session, flow):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                concurrency_limit=2,
            ),
        )
        assert deployment is not None
        assert deployment._concurrency_limit == 2

        assert deployment.global_concurrency_limit is not None
        assert deployment.global_concurrency_limit.limit == 2

        assert await models.deployments.delete_deployment(
            session=session, deployment_id=deployment.id
        )
        await session.commit()

        # make sure the deployment is deleted
        result = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert result is None

        # make sure the concurrency limit is deleted
        result = await models.concurrency_limits_v2.read_concurrency_limit(
            session, deployment.concurrency_limit_id
        )
        assert result is None


class TestScheduledRuns:
    async def test_schedule_runs_inserts_in_db(self, deployment, session):
        scheduled_runs = await models.deployments.schedule_runs(
            session, deployment_id=deployment.id
        )
        assert len(scheduled_runs) == PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS.value()
        query_result = await session.execute(
            sa.select(orm_models.FlowRun).where(
                orm_models.FlowRun.state.has(
                    orm_models.FlowRunState.type == StateType.SCHEDULED
                )
            )
        )

        db_scheduled_runs = query_result.scalars().all()
        assert {r.id for r in db_scheduled_runs} == set(scheduled_runs)

        expected_times = {
            start_of_day(now("UTC")) + datetime.timedelta(days=i + 1)
            for i in range(PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS.value())
        }

        actual_times = set()
        for run_id in scheduled_runs:
            run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )
            actual_times.add(run.state.state_details.scheduled_time)
        assert actual_times == expected_times

    async def test_schedule_runs_is_idempotent(self, flow, deployment, session):
        scheduled_runs = await models.deployments.schedule_runs(
            session, deployment_id=deployment.id
        )
        assert len(scheduled_runs) == PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS.value()

        second_scheduled_runs = await models.deployments.schedule_runs(
            session, deployment_id=deployment.id
        )

        assert len(second_scheduled_runs) == 0

        # only max runs runs were inserted
        query_result = await session.execute(
            sa.select(orm_models.FlowRun).where(
                orm_models.FlowRun.flow_id == flow.id,
                orm_models.FlowRun.state.has(
                    orm_models.FlowRunState.type == StateType.SCHEDULED
                ),
            )
        )

        db_scheduled_runs = query_result.scalars().all()
        assert len(db_scheduled_runs) == PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS.value()

    async def test_insert_drops_runs_generated_before_schedule_update(
        self, deployment, session, db
    ):
        # Simulate the scheduler generating runs in a read session, as
        # `_collect_flow_runs` does before the insert batches run.
        async with db.session_context(begin_transaction=False) as read_session:
            runs = await models.deployments._generate_scheduled_flow_runs(
                db,
                session=read_session,
                deployment_id=deployment.id,
                start_time=now("UTC"),
                end_time=now("UTC") + datetime.timedelta(days=30),
                min_time=datetime.timedelta(days=1),
                min_runs=3,
                max_runs=10,
            )
        assert runs

        # A concurrent schedule update deletes scheduled runs so they can be
        # recreated from the new configuration.
        schedule = (
            await models.deployments.read_deployment_schedules(
                session=session, deployment_id=deployment.id
            )
        )[0]
        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            await models.deployments.update_deployment_schedule(
                session=write_session,
                deployment_id=deployment.id,
                deployment_schedule_id=schedule.id,
                schedule=schemas.actions.DeploymentScheduleUpdate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(hours=2)
                    )
                ),
            )
            await models.deployments._delete_scheduled_runs(
                session=write_session,
                deployment_id=deployment.id,
                auto_scheduled_only=True,
                future_only=True,
            )

        # Inserting the stale batch must not resurrect the old runs.
        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            inserted = await models.deployments._insert_scheduled_flow_runs(
                session=write_session, runs=runs
            )
        assert list(inserted) == []

        query_result = await session.execute(
            sa.select(orm_models.FlowRun).where(
                orm_models.FlowRun.deployment_id == deployment.id
            )
        )
        assert query_result.scalars().all() == []

    async def test_insert_detects_update_when_rows_are_cached_in_session(
        self, deployment, session, db
    ):
        # The scheduler's insert session can hold deployment and schedule ORM
        # objects in its identity map from earlier reads (e.g. the eager
        # `Deployment.schedules` load). A schedule update that commits after
        # those reads must still be detected when the rows are locked.
        async with db.session_context(begin_transaction=False) as read_session:
            runs = await models.deployments._generate_scheduled_flow_runs(
                db,
                session=read_session,
                deployment_id=deployment.id,
                start_time=now("UTC"),
                end_time=now("UTC") + datetime.timedelta(days=30),
                min_time=datetime.timedelta(days=1),
                min_runs=3,
                max_runs=10,
            )
        assert runs

        schedule = (
            await models.deployments.read_deployment_schedules(
                session=session, deployment_id=deployment.id
            )
        )[0]

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            # Load the rows into this session's identity map before the
            # "concurrent" update, like `schedule_deployments` does.
            await write_session.get(orm_models.Deployment, deployment.id)
            await write_session.execute(
                sa.select(orm_models.DeploymentSchedule).where(
                    orm_models.DeploymentSchedule.id == schedule.id
                )
            )

            # Simulate a concurrent update committing new row values without
            # refreshing this session's cached instances.
            await write_session.execute(
                sa.update(orm_models.DeploymentSchedule)
                .where(orm_models.DeploymentSchedule.id == schedule.id)
                .values(
                    updated=now("UTC") + datetime.timedelta(seconds=1),
                    active=False,
                )
                .execution_options(synchronize_session=False)
            )

            inserted = await models.deployments._insert_scheduled_flow_runs(
                session=write_session, runs=runs
            )
        assert list(inserted) == []

    async def test_insert_keeps_runs_when_deployment_is_unchanged(
        self, deployment, session, db
    ):
        async with db.session_context(begin_transaction=False) as read_session:
            runs = await models.deployments._generate_scheduled_flow_runs(
                db,
                session=read_session,
                deployment_id=deployment.id,
                start_time=now("UTC"),
                end_time=now("UTC") + datetime.timedelta(days=30),
                min_time=datetime.timedelta(days=1),
                min_runs=3,
                max_runs=10,
            )
        assert runs

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            inserted = await models.deployments._insert_scheduled_flow_runs(
                session=write_session, runs=runs
            )
        assert set(inserted) == {run["id"] for run in runs}

    async def test_insert_keeps_runs_when_only_the_description_changes(
        self, deployment, session, db
    ):
        # A description edit bumps deployment.updated and deletes future
        # auto-scheduled runs, but it does not change the rows a backfill
        # would insert. Dropping that batch returns success with zero runs.
        updated_before = deployment.updated
        async with db.session_context(begin_transaction=False) as read_session:
            runs = await models.deployments._generate_scheduled_flow_runs(
                db,
                session=read_session,
                deployment_id=deployment.id,
                start_time=now("UTC"),
                end_time=now("UTC") + datetime.timedelta(days=30),
                min_time=datetime.timedelta(days=1),
                min_runs=3,
                max_runs=10,
            )
        assert runs

        # `updated` is stored at second resolution on some backends. Give the
        # description edit a later timestamp than the snapshot taken above.
        await anyio.sleep(1.1)
        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            await models.deployments.update_deployment(
                session=write_session,
                deployment_id=deployment.id,
                deployment=schemas.actions.DeploymentUpdate(
                    description="updated during backfill"
                ),
            )

        async with db.session_context() as read_session:
            refreshed = await models.deployments.read_deployment(
                session=read_session, deployment_id=deployment.id
            )
        assert refreshed is not None
        assert refreshed.description == "updated during backfill"
        assert refreshed.updated != updated_before

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            inserted = await models.deployments._insert_scheduled_flow_runs(
                session=write_session, runs=runs
            )
        assert set(inserted) == {run["id"] for run in runs}

    async def test_insert_drops_runs_generated_before_parameter_update(
        self, deployment, session, db
    ):
        async with db.session_context(begin_transaction=False) as read_session:
            runs = await models.deployments._generate_scheduled_flow_runs(
                db,
                session=read_session,
                deployment_id=deployment.id,
                start_time=now("UTC"),
                end_time=now("UTC") + datetime.timedelta(days=30),
                min_time=datetime.timedelta(days=1),
                min_runs=3,
                max_runs=10,
            )
        assert runs

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            await models.deployments.update_deployment(
                session=write_session,
                deployment_id=deployment.id,
                deployment=schemas.actions.DeploymentUpdate(parameters={"n": 1}),
            )

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            inserted = await models.deployments._insert_scheduled_flow_runs(
                session=write_session, runs=runs
            )
        assert list(inserted) == []

    async def test_insert_drops_runs_when_deployment_is_paused_after_generation(
        self, deployment, session, db
    ):
        async with db.session_context(begin_transaction=False) as read_session:
            runs = await models.deployments._generate_scheduled_flow_runs(
                db,
                session=read_session,
                deployment_id=deployment.id,
                start_time=now("UTC"),
                end_time=now("UTC") + datetime.timedelta(days=30),
                min_time=datetime.timedelta(days=1),
                min_runs=3,
                max_runs=10,
            )
        assert runs

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            await models.deployments.update_deployment(
                session=write_session,
                deployment_id=deployment.id,
                deployment=schemas.actions.DeploymentUpdate(paused=True),
            )

        async with db.session_context(
            begin_transaction=True, with_for_update=True
        ) as write_session:
            inserted = await models.deployments._insert_scheduled_flow_runs(
                session=write_session, runs=runs
            )
        assert list(inserted) == []

    async def test_schedule_n_runs(self, flow, deployment, session):
        scheduled_runs = await models.deployments.schedule_runs(
            session, deployment_id=deployment.id, min_runs=5
        )
        assert len(scheduled_runs) == 5

    async def test_schedule_does_not_error_if_theres_no_schedule(
        self, flow, flow_function, session
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
            ),
        )
        scheduled_runs = await models.deployments.schedule_runs(
            session, deployment_id=deployment.id, max_runs=3
        )
        assert scheduled_runs == []

    @pytest.mark.parametrize("tags", [[], ["foo"]])
    async def test_schedule_runs_applies_tags(self, tags, flow, flow_function, session):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(days=1)
                        ),
                        active=True,
                    ),
                ],
                flow_id=flow.id,
                tags=tags,
            ),
        )
        scheduled_runs = await models.deployments.schedule_runs(
            session, deployment_id=deployment.id, max_runs=2
        )
        assert len(scheduled_runs) == 2
        for run_id in scheduled_runs:
            run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )
            assert run.tags == ["auto-scheduled"] + tags

    @pytest.mark.parametrize("tags", [[], ["foo"]])
    async def test_schedule_runs_does_not_set_auto_schedule_tags(
        self, tags, flow, flow_function, session
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(days=1)
                        ),
                        active=True,
                    ),
                ],
                flow_id=flow.id,
                tags=tags,
            ),
        )
        scheduled_runs = await models.deployments.schedule_runs(
            session,
            deployment_id=deployment.id,
            max_runs=2,
            auto_scheduled=False,
        )
        assert len(scheduled_runs) == 2
        for run_id in scheduled_runs:
            run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )
            assert run.tags == tags
            run.auto_scheduled = False

    async def test_schedule_runs_applies_work_queue(self, flow, flow_function, session):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(days=1)
                        ),
                        active=True,
                    ),
                ],
                flow_id=flow.id,
                work_queue_name="wq-test-runs",
            ),
        )
        scheduled_runs = await models.deployments.schedule_runs(
            session, deployment_id=deployment.id, max_runs=2
        )
        assert len(scheduled_runs) == 2
        for run_id in scheduled_runs:
            run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )
            assert run.work_queue_name == "wq-test-runs"

    @pytest.mark.parametrize("parameters", [{}, {"foo": "bar"}])
    async def test_schedule_runs_applies_parameters(
        self, parameters, flow, flow_function, session
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(days=1)
                        ),
                        active=True,
                    ),
                ],
                flow_id=flow.id,
                parameters=parameters,
            ),
        )
        scheduled_runs = await models.deployments.schedule_runs(
            session, deployment_id=deployment.id, max_runs=2
        )
        assert len(scheduled_runs) == 2
        for run_id in scheduled_runs:
            run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )
            assert run.parameters == parameters

    async def test_schedule_runs_with_end_time(self, flow, deployment, session):
        scheduled_runs = await models.deployments.schedule_runs(
            session,
            deployment_id=deployment.id,
            end_time=now("UTC") + datetime.timedelta(days=17),
            # set min runs very high to ensure we keep generating runs until we hit the end time
            # note that end time has precedence over min runs
            min_runs=100,
        )
        assert len(scheduled_runs) == 17

    async def test_schedule_runs_with_end_time_but_no_min_runs(
        self, flow, deployment, session
    ):
        scheduled_runs = await models.deployments.schedule_runs(
            session,
            deployment_id=deployment.id,
            end_time=now("UTC") + datetime.timedelta(days=17),
        )
        # because min_runs is 3, we should only get 3 runs because it satisfies the constraints
        assert len(scheduled_runs) == 3

    async def test_schedule_runs_with_min_time(self, flow, deployment, session):
        scheduled_runs = await models.deployments.schedule_runs(
            session,
            deployment_id=deployment.id,
            min_time=datetime.timedelta(days=17),
        )
        assert len(scheduled_runs) == 18

    async def test_schedule_runs_with_start_time(self, flow, deployment, session):
        scheduled_runs = await models.deployments.schedule_runs(
            session,
            deployment_id=deployment.id,
            start_time=now("UTC") + datetime.timedelta(days=100),
            end_time=now("UTC") + datetime.timedelta(days=110),
            # set min runs very high to ensure we keep generating runs until we hit the end time
            # note that end time has precedence over min runs
            min_runs=100,
        )
        assert len(scheduled_runs) == 10

        expected_times = {
            start_of_day(now("UTC")) + datetime.timedelta(days=i + 1)
            for i in range(100, 110)
        }
        actual_times = set()
        for run_id in scheduled_runs:
            run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )
            actual_times.add(run.state.state_details.scheduled_time)
        assert actual_times == expected_times

    async def test_schedule_runs_with_times_and_max_number(
        self, flow, deployment, session
    ):
        scheduled_runs = await models.deployments.schedule_runs(
            session,
            deployment_id=deployment.id,
            start_time=now("UTC") + datetime.timedelta(days=100),
            end_time=now("UTC") + datetime.timedelta(days=150),
            max_runs=3,
        )
        assert len(scheduled_runs) == 3

        expected_times = {
            start_of_day(now("UTC")) + datetime.timedelta(days=i + 1)
            for i in range(100, 103)
        }
        actual_times = set()
        for run_id in scheduled_runs:
            run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )
            actual_times.add(run.state.state_details.scheduled_time)
        assert actual_times == expected_times

    async def test_backfill(self, flow, deployment, session):
        # backfills are just schedules for past dates...
        scheduled_runs = await models.deployments.schedule_runs(
            session,
            deployment_id=deployment.id,
            start_time=now("UTC") - datetime.timedelta(days=1000),
            end_time=now("UTC") - datetime.timedelta(days=990),
            # set min runs very high to ensure we keep generating runs until we hit the end time
            # note that end time has precedence over min runs
            min_runs=100,
        )
        assert len(scheduled_runs) == 10

        expected_times = {
            start_of_day(now("UTC")) - datetime.timedelta(days=i)
            for i in range(990, 1000)
        }

        actual_times = set()
        for run_id in scheduled_runs:
            run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )
            actual_times.add(run.state.state_details.scheduled_time)
        assert actual_times == expected_times

    async def test_run_details_are_applied_to_scheduled_runs(self, deployment, session):
        await models.deployments.schedule_runs(
            session,
            deployment_id=deployment.id,
        )

        all_runs = await models.flow_runs.read_flow_runs(session)
        assert all_runs
        for r in all_runs:
            assert r.state_type == schemas.states.StateType.SCHEDULED
            assert r.expected_start_time is not None
            assert r.expected_start_time == r.next_scheduled_start_time

    async def test_scheduling_multiple_batches_correctly_updates_runs(
        self, session, deployment, flow_function, flow, db
    ):
        # ensures that updating flow run states works correctly and doesn't set
        # any to None inadvertently
        deployment_2 = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My second deployment",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(days=1)
                        )
                    )
                ],
            ),
        )

        # delete all runs
        await session.execute(sa.delete(orm_models.FlowRun))

        # schedule runs
        await models.deployments.schedule_runs(
            session=session, deployment_id=deployment.id
        )

        result = await session.execute(
            sa.select(sa.func.count(orm_models.FlowRun.id)).where(
                orm_models.FlowRun.state_id.is_(None)
            )
        )
        # no runs with missing states
        assert result.scalar() == 0

        # schedule more runs from a different deployment
        await models.deployments.schedule_runs(
            session=session, deployment_id=deployment_2.id
        )

        result = await session.execute(
            sa.select(sa.func.count(orm_models.FlowRun.id)).where(
                orm_models.FlowRun.state_id.is_(None)
            )
        )
        # no runs with missing states
        assert result.scalar() == 0

    async def test_deployment_flow_run_labels_utility_function(self, session, flow):
        """Test the with_system_labels_for_deployment_flow_run utility function."""
        # Create a deployment with custom labels
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="test-deployment",
                flow_id=flow.id,
                labels={
                    "deployment.custom": "value",
                    "environment": "test",
                },
            ),
        )

        # Test the utility function with user-supplied labels
        labels = await models.deployments.with_system_labels_for_deployment_flow_run(
            session=session,
            deployment=deployment,
            user_supplied_labels={"user": "custom"},
        )

        # Verify all expected labels are present
        assert labels["prefect.flow.id"] == str(flow.id)
        assert labels["prefect.deployment.id"] == str(deployment.id)
        assert labels["deployment.custom"] == "value"
        assert labels["environment"] == "test"
        assert labels["user"] == "custom"

        # Test without user-supplied labels
        labels_no_user = (
            await models.deployments.with_system_labels_for_deployment_flow_run(
                session=session, deployment=deployment, user_supplied_labels=None
            )
        )

        # Verify system and deployment labels are present
        assert labels_no_user["prefect.flow.id"] == str(flow.id)
        assert labels_no_user["prefect.deployment.id"] == str(deployment.id)
        assert labels_no_user["deployment.custom"] == "value"
        assert labels_no_user["environment"] == "test"
        assert "user" not in labels_no_user

    async def test_manual_and_scheduled_flow_runs_have_consistent_labels(
        self, session, flow
    ):
        """Test that manual and scheduled flow runs get consistent labels."""
        # Create a deployment with custom labels and schedules
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="test-deployment",
                flow_id=flow.id,
                labels={
                    "deployment.env": "production",
                    "deployment.team": "data",
                },
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(days=1),
                            anchor_date=datetime.datetime(2020, 1, 1),
                        ),
                        active=True,
                    )
                ],
            ),
        )

        # Create a manual flow run
        manual_flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                labels={"run.type": "manual"},
            ),
        )

        # Create scheduled flow runs
        scheduled_run_ids = await models.deployments.schedule_runs(
            session=session,
            deployment_id=deployment.id,
            min_runs=1,
            max_runs=1,
        )

        assert len(scheduled_run_ids) == 1
        scheduled_flow_run = await models.flow_runs.read_flow_run(
            session=session, flow_run_id=scheduled_run_ids[0]
        )

        # Both runs should have the same system labels
        expected_system_labels = {
            "prefect.flow.id": str(flow.id),
            "prefect.deployment.id": str(deployment.id),
        }

        # Both runs should have the same deployment labels
        expected_deployment_labels = {
            "deployment.env": "production",
            "deployment.team": "data",
        }

        # Verify manual run has all expected labels
        for key, value in expected_system_labels.items():
            assert manual_flow_run.labels[key] == value

        for key, value in expected_deployment_labels.items():
            assert manual_flow_run.labels[key] == value

        # Manual run should have its custom label
        assert manual_flow_run.labels["run.type"] == "manual"

        # Verify scheduled run has all expected labels
        for key, value in expected_system_labels.items():
            assert scheduled_flow_run.labels[key] == value

        for key, value in expected_deployment_labels.items():
            assert scheduled_flow_run.labels[key] == value

        # Scheduled run should NOT have the manual run's custom label
        assert "run.type" not in scheduled_flow_run.labels

        # Verify that both runs have labels (not None)
        assert manual_flow_run.labels is not None
        assert scheduled_flow_run.labels is not None

        # Both runs should have at least the system and deployment labels
        assert len(manual_flow_run.labels) >= 4  # system + deployment + run.type
        assert len(scheduled_flow_run.labels) >= 4  # system + deployment labels

    async def test_scheduled_flow_runs_inherit_deployment_labels(self, session, flow):
        """Test that scheduled flow runs inherit labels from their deployment."""
        # Create a deployment with multiple label types and schedules
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="test-deployment",
                flow_id=flow.id,
                labels={
                    "project": "analytics",
                    "owner": "team-data",
                    "priority": "high",
                    "cost-center": "engineering",
                },
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(days=1),
                            anchor_date=datetime.datetime(2020, 1, 1),
                        ),
                        active=True,
                    )
                ],
            ),
        )

        # Create scheduled flow runs
        scheduled_run_ids = await models.deployments.schedule_runs(
            session=session,
            deployment_id=deployment.id,
            min_runs=2,
            max_runs=2,
        )

        assert len(scheduled_run_ids) == 2

        # Check that all scheduled runs have the deployment labels
        for run_id in scheduled_run_ids:
            scheduled_run = await models.flow_runs.read_flow_run(
                session=session, flow_run_id=run_id
            )

            # Should have system labels
            assert scheduled_run.labels["prefect.flow.id"] == str(flow.id)
            assert scheduled_run.labels["prefect.deployment.id"] == str(deployment.id)

            # Should have all deployment labels
            assert scheduled_run.labels["project"] == "analytics"
            assert scheduled_run.labels["owner"] == "team-data"
            assert scheduled_run.labels["priority"] == "high"
            assert scheduled_run.labels["cost-center"] == "engineering"

            # Should be auto-scheduled
            assert scheduled_run.auto_scheduled is True
            assert "auto-scheduled" in scheduled_run.tags


class TestUpdateDeployment:
    async def test_update_deployment_clears_job_variables_with_empty_dict(
        self, session, flow
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                job_variables={"env": {"FOO": "bar"}},
            ),
        )
        await session.commit()

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(job_variables={}),
        )
        await session.commit()

        updated_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert updated_deployment.job_variables == {}

    async def test_update_deployment_retains_job_variables_if_not_provided(
        self, session, flow
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                flow_id=flow.id,
                job_variables={"env": {"FOO": "bar"}},
            ),
        )
        await session.commit()

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(description="updated"),
        )
        await session.commit()

        updated_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert updated_deployment.job_variables == {"env": {"FOO": "bar"}}

    async def test_updating_deployment_creates_associated_work_queue(
        self,
        session,
        deployment,
    ):
        wq = await models.work_queues.read_work_queue_by_name(
            session=session, name="new-work-queue-name"
        )
        assert wq is None

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                work_queue_name="new-work-queue-name"
            ),
        )
        await session.commit()

        wq = await models.work_queues.read_work_queue_by_name(
            session=session, name="new-work-queue-name"
        )
        assert wq is not None

    async def test_update_work_pool_deployment(
        self,
        session,
        deployment,
        work_pool,
        work_queue_1,
    ):
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                work_pool_name=work_pool.name,
                work_queue_name=work_queue_1.name,
            ),
        )

        updated_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert updated_deployment.work_queue_id == work_queue_1.id

    async def test_update_work_pool_deployment_with_only_pool(
        self,
        session,
        deployment,
        work_pool,
        work_queue,
    ):
        default_queue = await models.workers.read_work_queue(
            session=session, work_queue_id=work_pool.default_queue_id
        )
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                work_pool_name=work_pool.name,
            ),
        )

        updated_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert updated_deployment.work_queue_id == default_queue.id

    async def test_update_work_pool_can_create_work_queue(
        self,
        session,
        deployment,
        work_pool,
    ):
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                work_pool_name=work_pool.name,
                work_queue_name="new-work-pool-queue",
            ),
        )

        updated_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        work_queue = await models.workers.read_work_queue(
            session=session, work_queue_id=updated_deployment.work_queue_id
        )
        assert work_queue.name == "new-work-pool-queue"

    async def test_updating_deployment_does_not_duplicate_work_queue(
        self,
        session,
        deployment,
        work_pool,
    ):
        # There was an issue where update_deployment would always create a work_queue in the default pool when
        # a work_queue_name was provided. This also happened when the work_pool_name was provided. In case of
        # the latter, the work_queue should only have been created in the specified pool, not duplicated in
        # the default pool.
        # This test ensures that this no longer happens. See: https://github.com/PrefectHQ/prefect/pull/9046

        new_queue_name = "new-work-queue-name"

        # Assert queue does not exist before update_deployment
        wq = await models.workers.read_work_queue_by_name(
            session=session,
            work_pool_name=models.workers.DEFAULT_AGENT_WORK_POOL_NAME,
            work_queue_name=new_queue_name,
        )
        assert wq is None

        wq = await models.workers.read_work_queue_by_name(
            session=session,
            work_pool_name=work_pool.name,
            work_queue_name=new_queue_name,
        )
        assert wq is None

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                work_queue_name=new_queue_name,
                work_pool_name=work_pool.name,
            ),
        )
        await session.commit()

        # Assert it only exists in the custom work pool, not also in the default pool
        wq = await models.workers.read_work_queue_by_name(
            session=session,
            work_pool_name=models.workers.DEFAULT_AGENT_WORK_POOL_NAME,
            work_queue_name=new_queue_name,
        )
        assert wq is None

        wq = await models.workers.read_work_queue_by_name(
            session=session,
            work_pool_name=work_pool.name,
            work_queue_name=new_queue_name,
        )
        assert wq is not None
        assert wq.work_pool == work_pool

    async def test_update_deployment_with_concurrency_limit(
        self,
        session,
        deployment,
    ):
        assert deployment.global_concurrency_limit is None

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                concurrency_limit=5,
            ),
        )
        await session.commit()

        updated_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert updated_deployment
        assert updated_deployment._concurrency_limit == 5
        assert updated_deployment.global_concurrency_limit.limit == 5

    async def test_update_deployment_can_remove_concurrency_limit(
        self,
        session,
        deployment,
    ):
        # Given a deployment with a concurrency limit
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                concurrency_limit=5,
            ),
        )
        await session.commit()
        await session.refresh(deployment)
        assert deployment.global_concurrency_limit is not None
        gcl_id = deployment.concurrency_limit_id

        # update it to remove the concurrency limit
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                concurrency_limit=None,
            ),
        )
        await session.commit()

        updated_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert updated_deployment
        assert updated_deployment._concurrency_limit is None
        assert updated_deployment.concurrency_limit_id is None
        assert updated_deployment.global_concurrency_limit is None

        assert (
            await models.concurrency_limits_v2.read_concurrency_limit(session, gcl_id)
            is None
        ), "Expected the concurrency limit to be deleted, but it was not"

    async def test_update_deployment_retains_concurrency_limit_if_not_provided(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        # Given a deployment with a concurrency limit
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                concurrency_limit=5,
            ),
        )
        await session.commit()
        await session.refresh(deployment)
        assert deployment.global_concurrency_limit is not None
        assert deployment.global_concurrency_limit.limit == 5
        gcl_id = deployment.concurrency_limit_id

        # Update it but omit the concurrency limit
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(version="1.0.1"),
        )
        await session.commit()

        await session.refresh(deployment)
        assert deployment.global_concurrency_limit is not None
        assert deployment.global_concurrency_limit.limit == 5
        assert deployment.concurrency_limit_id == gcl_id

        assert (
            await models.concurrency_limits_v2.read_concurrency_limit(session, gcl_id)
            is not None
        ), "Expected the concurrency limit to still exist, but it does not"

    async def test_update_deployment_with_concurrency_options(
        self,
        session,
        deployment,
    ):
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                concurrency_limit=42,
                concurrency_options=schemas.core.ConcurrencyOptions(
                    collision_strategy="CANCEL_NEW"
                ),
            ),
        )
        updated_deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert updated_deployment._concurrency_limit == 42
        assert updated_deployment.global_concurrency_limit.limit == 42
        assert updated_deployment.concurrency_options.collision_strategy == "CANCEL_NEW"

    async def test_update_deployment_with_global_concurrency_limit_id(
        self,
        session,
        deployment,
    ):
        # Create a concurrency limit
        concurrency_limit = await models.concurrency_limits_v2.create_concurrency_limit(
            session=session,
            concurrency_limit=schemas.core.ConcurrencyLimitV2(
                name="test-limit",
                limit=5,
            ),
        )

        # Update deployment with concurrency limit ID
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                global_concurrency_limit_id=concurrency_limit.id,
            ),
        )
        await session.commit()
        await session.refresh(deployment)

        assert deployment.concurrency_limit_id == concurrency_limit.id
        assert deployment.global_concurrency_limit.id == concurrency_limit.id
        assert deployment.global_concurrency_limit.limit == 5

    async def test_update_deployment_with_none_global_concurrency_limit_id(
        self,
        session,
        deployment,
    ):
        # First set a concurrency limit
        concurrency_limit = await models.concurrency_limits_v2.create_concurrency_limit(
            session=session,
            concurrency_limit=schemas.core.ConcurrencyLimitV2(
                name="test-limit",
                limit=5,
            ),
        )

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                global_concurrency_limit_id=concurrency_limit.id,
            ),
        )
        await session.commit()
        await session.refresh(deployment)

        # Then remove it by setting to None
        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(
                global_concurrency_limit_id=None,
            ),
        )
        await session.commit()
        await session.refresh(deployment)

        assert deployment.concurrency_limit_id is None
        assert deployment.global_concurrency_limit is None

    async def test_update_deployment_deletes_autoscheduled_flow_runs_in_scheduled(
        self,
        session,
        deployment,
        flow,
    ):
        flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(
                    scheduled_time=now("UTC") + datetime.timedelta(minutes=1)
                ),
                auto_scheduled=True,
            ),
        )

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(),
        )

        run = await models.flow_runs.read_flow_run(
            session=session, flow_run_id=flow_run.id
        )

        assert run is None

    async def test_update_deployment_does_not_delete_autoscheduled_flow_reruns_in_scheduled(
        self,
        session,
        deployment,
        flow,
    ):
        flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(),
                auto_scheduled=True,
                run_count=1,
            ),
        )

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(),
        )

        run = await models.flow_runs.read_flow_run(
            session=session, flow_run_id=flow_run.id
        )

        assert run is not None

    async def test_update_deployment_does_not_delete_runs_waiting_for_a_concurrency_slot(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
        flow: orm_models.Flow,
    ):
        flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.AwaitingConcurrencySlot(),
                auto_scheduled=True,
            ),
        )

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(),
        )

        run = await models.flow_runs.read_flow_run(
            session=session, flow_run_id=flow_run.id
        )

        assert run is not None

    async def test_update_deployment_does_not_delete_runs_past_their_scheduled_start_time(
        self,
        session,
        deployment,
        flow,
    ):
        flow_run = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.Scheduled(
                    scheduled_time=now("UTC") - datetime.timedelta(minutes=1)
                ),
                auto_scheduled=True,
            ),
        )

        await models.deployments.update_deployment(
            session=session,
            deployment_id=deployment.id,
            deployment=schemas.actions.DeploymentUpdate(),
        )

        run = await models.flow_runs.read_flow_run(
            session=session, flow_run_id=flow_run.id
        )

        assert run is not None


@pytest.fixture
async def deployment_schedules(
    session: AsyncSession,
    deployment,
) -> List[schemas.core.DeploymentSchedule]:
    await models.deployments.delete_schedules_for_deployment(
        session=session, deployment_id=deployment.id
    )

    schedules = [
        schemas.actions.DeploymentScheduleCreate(
            schedule=schemas.schedules.IntervalSchedule(
                interval=datetime.timedelta(days=1)
            ),
            active=True,
        ),
        schemas.actions.DeploymentScheduleCreate(
            schedule=schemas.schedules.IntervalSchedule(
                interval=datetime.timedelta(days=2)
            ),
            active=False,
        ),
        schemas.actions.DeploymentScheduleCreate(
            schedule=schemas.schedules.IntervalSchedule(
                interval=datetime.timedelta(days=3)
            ),
            active=True,
        ),
    ]

    created = await models.deployments.create_deployment_schedules(
        session=session,
        schedules=schedules,
        deployment_id=deployment.id,
    )

    return created


class TestDeploymentSchedules:
    async def test_can_create_schedules(
        self,
        session,
        deployment,
    ):
        schedules = [
            schemas.actions.DeploymentScheduleCreate(
                schedule=schemas.schedules.IntervalSchedule(
                    interval=datetime.timedelta(days=1)
                ),
                active=True,
            ),
            schemas.actions.DeploymentScheduleCreate(
                schedule=schemas.schedules.IntervalSchedule(
                    interval=datetime.timedelta(days=2)
                ),
                active=False,
            ),
        ]

        created = await models.deployments.create_deployment_schedules(
            session=session,
            schedules=schedules,
            deployment_id=deployment.id,
        )

        assert len(created) == 2

        assert created[0].deployment_id == deployment.id
        assert created[0].schedule == schedules[0].schedule
        assert created[0].active == schedules[0].active

        assert created[1].deployment_id == deployment.id
        assert created[1].schedule == schedules[1].schedule
        assert created[1].active == schedules[1].active

    async def test_can_read_schedules(
        self,
        session: AsyncSession,
        deployment,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        schedules = await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
        )

        existing = {s.id for s in deployment_schedules}
        assert {s.id for s in schedules} == existing

    async def test_read_can_filter_by_active(
        self,
        session: AsyncSession,
        deployment,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        schedules = await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
            deployment_schedule_filter=schemas.filters.DeploymentScheduleFilter(
                active=schemas.filters.DeploymentScheduleFilterActive(eq_=False)
            ),
        )

        assert len(schedules) > 0
        assert len(schedules) < len(deployment_schedules)
        assert all(s.active is False for s in schedules)

    async def test_can_update_schedule(
        self,
        session: AsyncSession,
        deployment,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        assert deployment_schedules[0].active is True

        assert await models.deployments.update_deployment_schedule(
            session=session,
            deployment_id=deployment.id,
            deployment_schedule_id=deployment_schedules[0].id,
            schedule=schemas.actions.DeploymentScheduleUpdate(active=False),
        )

        schedules = await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
        )

        the_one = next(
            schedule
            for schedule in schedules
            if schedule.id == deployment_schedules[0].id
        )

        assert the_one.active is False

    async def test_update_schedule_keeps_parameters_it_does_not_set(
        self,
        session: AsyncSession,
        deployment,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        assert await models.deployments.update_deployment_schedule(
            session=session,
            deployment_id=deployment.id,
            deployment_schedule_id=deployment_schedules[0].id,
            schedule=schemas.actions.DeploymentScheduleUpdate(parameters={"x": 1}),
        )

        assert await models.deployments.update_deployment_schedule(
            session=session,
            deployment_id=deployment.id,
            deployment_schedule_id=deployment_schedules[0].id,
            schedule=schemas.actions.DeploymentScheduleUpdate(active=False),
        )

        schedules = await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
        )

        the_one = next(
            schedule
            for schedule in schedules
            if schedule.id == deployment_schedules[0].id
        )

        assert the_one.active is False
        assert the_one.parameters == {"x": 1}

    async def test_update_schedule_with_empty_parameters_clears_them(
        self,
        session: AsyncSession,
        deployment,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        for parameters in ({"x": 1}, {}):
            assert await models.deployments.update_deployment_schedule(
                session=session,
                deployment_id=deployment.id,
                deployment_schedule_id=deployment_schedules[0].id,
                schedule=schemas.actions.DeploymentScheduleUpdate(
                    parameters=parameters
                ),
            )

        schedules = await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
        )

        the_one = next(
            schedule
            for schedule in schedules
            if schedule.id == deployment_schedules[0].id
        )

        assert the_one.parameters == {}

    async def test_cannot_update_schedule_incorrect_deployment_id(
        self,
        session: AsyncSession,
        deployment_2,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        assert deployment_schedules[0].active is True
        assert deployment_schedules[0].deployment_id != deployment_2.id

        # As a security measure we require that the deployment_id also be
        # passed into the update call to prevent a user from updating a
        # schedule for a different deployment.
        result = await models.deployments.update_deployment_schedule(
            session=session,
            deployment_id=deployment_2.id,
            deployment_schedule_id=deployment_schedules[0].id,
            schedule=schemas.actions.DeploymentScheduleUpdate(active=False),
        )

        assert result is False

    async def test_can_delete_schedule(
        self,
        session: AsyncSession,
        deployment,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        assert await models.deployments.delete_deployment_schedule(
            session=session,
            deployment_id=deployment.id,
            deployment_schedule_id=deployment_schedules[0].id,
        )

        schedules = await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
        )

        assert deployment_schedules[0].id not in {s.id for s in schedules}

    async def test_cannot_delete_schedule_incorrect_deployment_id(
        self,
        session: AsyncSession,
        deployment_2,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        assert deployment_schedules[0].active is True
        assert deployment_schedules[0].deployment_id != deployment_2.id

        # As a security measure we require that the deployment_id also be
        # passed into the delete call to prevent a user from updating a
        # schedule for a different deployment.
        result = await models.deployments.delete_deployment_schedule(
            session=session,
            deployment_id=deployment_2.id,
            deployment_schedule_id=deployment_schedules[0].id,
        )
        assert result is False

    async def test_can_delete_all_schedules(
        self,
        session: AsyncSession,
        deployment,
        deployment_schedules: List[schemas.core.DeploymentSchedule],
    ):
        schedules = await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
        )
        assert len(schedules) == len(deployment_schedules) > 0

        assert await models.deployments.delete_schedules_for_deployment(
            session=session,
            deployment_id=deployment.id,
        )

        schedules = await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
        )
        assert len(schedules) == 0


class TestDeploymentLabels:
    @pytest.mark.parametrize(
        "user_supplied_labels,parent_flow_labels,expected",
        [
            (
                {"env": "prod", "label-on-flow": "from-user"},
                {"label-on-flow": "from-flow", "flow-label": 15},
                {
                    "label-on-flow": "from-user",
                    "env": "prod",
                    "flow-label": 15,
                    # "prefect.flow.id": <id> added within test
                },
            ),
            (
                {},
                {},
                {
                    # "prefect.flow.id": <id> added within test
                },
            ),
        ],
    )
    async def test_with_system_labels_for_deployment(
        self,
        user_supplied_labels,
        parent_flow_labels,
        expected,
        session: AsyncSession,
        flow: orm_models.Flow,
    ):
        deployment_data = schemas.core.Deployment(
            name="Test Deployment with labels",
            flow_id=flow.id,
            labels=user_supplied_labels,
            tags=["d-tag"],
        )
        flow.labels = parent_flow_labels
        session.add(flow)
        await session.commit()
        expected["prefect.flow.id"] = str(flow.id)

        merged_labels = await models.deployments.with_system_labels_for_deployment(
            session=session,
            deployment=deployment_data,
        )

        assert merged_labels == expected


@contextlib.contextmanager
def capture_deployment_updates(engine: sa.Engine):
    statements: list[str] = []

    def record(conn, cursor, statement, *args, **kwargs):
        if "UPDATE deployment SET" in statement:
            statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


async def set_deployment_columns(
    db: PrefectDBInterface, deployment_id: UUID, **values: Any
) -> None:
    async with db.session_context(begin_transaction=True) as session:
        await session.execute(
            sa.update(db.Deployment)
            .where(db.Deployment.id == deployment_id)
            .values(**values)
        )


class TestMarkDeploymentsReady:
    async def test_marks_not_ready_deployments_as_ready(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        assert deployment.status == DeploymentStatus.NOT_READY

        await models.deployments.mark_deployments_ready(
            db=provide_database_interface(),
            deployment_ids=[deployment.id],
        )

        await session.refresh(deployment)
        assert deployment.status == DeploymentStatus.READY
        assert deployment.last_polled is not None

    async def test_marks_ready_by_work_queue_id(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        await models.deployments.mark_deployments_ready(
            db=provide_database_interface(),
            work_queue_ids=[deployment.work_queue_id],
        )

        await session.refresh(deployment)
        assert deployment.status == DeploymentStatus.READY

    async def test_already_ready_is_idempotent(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        for _ in range(2):
            await models.deployments.mark_deployments_ready(
                db=provide_database_interface(),
                deployment_ids=[deployment.id],
            )
        await session.refresh(deployment)
        assert deployment.status == DeploymentStatus.READY

    async def test_queue_poll_refreshes_by_default(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
        monkeypatch: pytest.MonkeyPatch,
    ):
        db = provide_database_interface()
        polled = now("UTC")
        monkeypatch.setattr(models.deployments, "now", lambda _: polled)
        await set_deployment_columns(
            db,
            deployment.id,
            status=DeploymentStatus.READY,
            last_polled=polled - datetime.timedelta(seconds=1),
        )
        await models.deployments.mark_deployments_ready(
            db=db, work_queue_ids=[deployment.work_queue_id]
        )
        await session.refresh(deployment)
        assert deployment.last_polled == polled

    async def test_recently_polled_deployment_is_not_rewritten(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        # Every poll would otherwise rewrite every deployment on the queue.
        db = provide_database_interface()
        await models.deployments.mark_deployments_ready(
            db=db, work_queue_ids=[deployment.work_queue_id], skip_recently_polled=True
        )
        await session.refresh(deployment)
        first_polled = deployment.last_polled

        engine = await db.engine()
        AssertingEventsClient.reset()
        with capture_deployment_updates(engine.sync_engine) as updates:
            await models.deployments.mark_deployments_ready(
                db=db,
                work_queue_ids=[deployment.work_queue_id],
                skip_recently_polled=True,
            )

        assert updates == []
        assert AssertingEventsClient.all == []
        await session.refresh(deployment)
        assert deployment.last_polled == first_polled

    @pytest.mark.parametrize(
        "timeout,refreshed",
        [(100, True), (120, False)],
        ids=["past the refresh point", "just inside it"],
    )
    async def test_refresh_point_is_half_the_foreman_timeout(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
        monkeypatch: pytest.MonkeyPatch,
        timeout: int,
        refreshed: bool,
    ):
        # 59s is past half of 100 but not past half of 120.
        db = provide_database_interface()
        polled = now("UTC")
        monkeypatch.setattr(models.deployments, "now", lambda _: polled)
        aged = polled - datetime.timedelta(seconds=59)
        await set_deployment_columns(
            db, deployment.id, status=DeploymentStatus.READY, last_polled=aged
        )

        with temporary_settings(
            {
                PREFECT_SERVER_SERVICES_FOREMAN_DEPLOYMENT_LAST_POLLED_TIMEOUT_SECONDS: timeout
            }
        ):
            await models.deployments.mark_deployments_ready(
                db=db,
                work_queue_ids=[deployment.work_queue_id],
                skip_recently_polled=True,
            )

        await session.refresh(deployment)
        assert (deployment.last_polled > aged) == refreshed

    @pytest.mark.sqlite_only(reason="Covers SQLite BEGIN IMMEDIATE lock acquisition")
    async def test_lock_wait_does_not_suppress_a_refresh(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # Fresh when the poll starts, stale by the time it gets the lock: a
        # clock read before the wait would wrongly skip it.
        db = provide_database_interface()
        clock = now("UTC")
        monkeypatch.setattr(models.deployments, "now", lambda _: clock)
        aged = clock - datetime.timedelta(seconds=1)
        await set_deployment_columns(
            db, deployment.id, status=DeploymentStatus.READY, last_polled=aged
        )

        lock_acquired = asyncio.Event()
        lock_attempted = asyncio.Event()
        release = asyncio.Event()

        def observe_lock_attempt(
            conn: sa.Connection, cursor: Any, statement: str, *args: Any
        ) -> None:
            if statement == "BEGIN IMMEDIATE":
                lock_attempted.set()

        async def hold_write_lock() -> None:
            async with db.session_context(
                begin_transaction=True, with_for_update=True
            ) as locker:
                await locker.execute(sa.select(1))
                lock_acquired.set()
                await release.wait()

        holder = asyncio.create_task(hold_write_lock())
        await lock_acquired.wait()
        engine = await db.engine()
        sa.event.listen(
            engine.sync_engine, "before_cursor_execute", observe_lock_attempt
        )
        with temporary_settings(
            {PREFECT_SERVER_SERVICES_FOREMAN_DEPLOYMENT_LAST_POLLED_TIMEOUT_SECONDS: 4}
        ):
            marker = asyncio.create_task(
                models.deployments.mark_deployments_ready(
                    db=db,
                    work_queue_ids=[deployment.work_queue_id],
                    skip_recently_polled=True,
                )
            )
            try:
                await asyncio.wait_for(lock_attempted.wait(), timeout=5)
                clock += datetime.timedelta(seconds=3)
            finally:
                sa.event.remove(
                    engine.sync_engine, "before_cursor_execute", observe_lock_attempt
                )
                release.set()
                await holder
                await marker

        await session.refresh(deployment)
        assert deployment.last_polled == clock

    @pytest.mark.sqlite_only(
        reason="PostgreSQL's limit is too high to populate cheaply"
    )
    async def test_poll_batches_the_update_under_the_bind_limit(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        db = provide_database_interface()
        stale = now("UTC") - datetime.timedelta(days=1)
        await set_deployment_columns(
            db, deployment.id, status=DeploymentStatus.READY, last_polled=stale
        )
        async with db.session_context(begin_transaction=True) as setup:
            await setup.execute(
                sa.insert(db.Deployment),
                [
                    {
                        "id": uuid4(),
                        "name": f"bulk-{i}",
                        "flow_id": deployment.flow_id,
                        "work_queue_id": deployment.work_queue_id,
                        "status": DeploymentStatus.READY,
                        "last_polled": stale,
                    }
                    for i in range(get_max_query_parameters())
                ],
            )

        engine = await db.engine()
        with capture_deployment_updates(engine.sync_engine) as updates:
            await models.deployments.mark_deployments_ready(
                db=db,
                work_queue_ids=[deployment.work_queue_id],
                skip_recently_polled=True,
            )

        assert len(updates) > 1
        remaining = await session.execute(
            sa.select(sa.func.count())
            .select_from(db.Deployment)
            .where(
                db.Deployment.work_queue_id == deployment.work_queue_id,
                db.Deployment.last_polled == stale,
            )
        )
        assert remaining.scalar() == 0

    @pytest.mark.postgres_only(reason="Row-level locking is PostgreSQL-only")
    async def test_poll_waits_out_an_uncommitted_not_ready_transition(
        self,
        deployment: orm_models.Deployment,
    ):
        # The Foreman decides staleness in one transaction and writes it in
        # another, so its NOT_READY can rest on a poll time since refreshed.
        # A fresh poll must take the lock and overwrite it, not read around it.
        db = provide_database_interface()
        await set_deployment_columns(
            db, deployment.id, status=DeploymentStatus.READY, last_polled=now("UTC")
        )

        async with db.session_context(begin_transaction=True) as foreman:
            await foreman.execute(
                sa.update(db.Deployment)
                .where(db.Deployment.id == deployment.id)
                .values(status=DeploymentStatus.NOT_READY)
            )
            marker = asyncio.create_task(
                models.deployments.mark_deployments_ready(
                    db=db,
                    work_queue_ids=[deployment.work_queue_id],
                    skip_recently_polled=True,
                )
            )
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(marker), timeout=0.5)

        await marker

        async with db.session_context() as reader:
            refreshed = await models.deployments.read_deployment(
                session=reader, deployment_id=deployment.id
            )
            assert refreshed is not None
            assert refreshed.status == DeploymentStatus.READY

    async def test_not_ready_deployment_is_marked_ready_when_recently_polled(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        db = provide_database_interface()
        await set_deployment_columns(
            db,
            deployment.id,
            status=DeploymentStatus.NOT_READY,
            last_polled=now("UTC"),
        )

        AssertingEventsClient.reset()
        await models.deployments.mark_deployments_ready(
            db=db, work_queue_ids=[deployment.work_queue_id], skip_recently_polled=True
        )

        await session.refresh(deployment)
        assert deployment.status == DeploymentStatus.READY
        assert [
            event.event
            for client in AssertingEventsClient.all
            for event in client.events
        ] == ["prefect.deployment.ready"]

    @pytest.mark.sqlite_only(reason="Covers SQLite write-lock upgrade behavior")
    async def test_waits_for_concurrent_write_transaction_on_sqlite(
        self,
        deployment: orm_models.Deployment,
    ):
        # Regression test for "database is locked": a DEFERRED transaction
        # that reads then writes cannot upgrade its lock while another write
        # transaction is open (SQLITE_BUSY_SNAPSHOT fails immediately, the
        # busy timeout does not apply). BEGIN IMMEDIATE (with_for_update)
        # takes the write lock up front and waits instead.
        db = provide_database_interface()
        lock_acquired = asyncio.Event()
        release = asyncio.Event()

        async def hold_write_lock() -> None:
            async with db.session_context(
                begin_transaction=True, with_for_update=True
            ) as locker:
                # first statement emits BEGIN IMMEDIATE, taking the write lock
                await locker.execute(sa.select(1))
                lock_acquired.set()
                await release.wait()

        holder = asyncio.create_task(hold_write_lock())
        await lock_acquired.wait()
        marker = asyncio.create_task(
            models.deployments.mark_deployments_ready(
                db=db, deployment_ids=[deployment.id]
            )
        )
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(marker), timeout=1.0)
            assert not marker.done()
        finally:
            release.set()
            await holder
        await marker

        async with db.session_context() as session:
            refreshed = await models.deployments.read_deployment(
                session=session, deployment_id=deployment.id
            )
            assert refreshed is not None
            assert refreshed.status == DeploymentStatus.READY

    @pytest.mark.postgres_only(reason="Row-level locking is PostgreSQL-only")
    async def test_blocks_when_row_is_locked_by_concurrent_transition(
        self,
        deployment: orm_models.Deployment,
    ):
        # A concurrent transition holding the row must make us wait, not
        # silently no-op (as SKIP LOCKED would) — otherwise the other
        # transition commits and overwrites this fresh poll's state.
        db = provide_database_interface()
        async with db.session_context(begin_transaction=True) as locker:
            await locker.execute(
                sa.select(db.Deployment.id)
                .where(db.Deployment.id == deployment.id)
                .with_for_update()
            )
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    models.deployments.mark_deployments_ready(
                        db=db, deployment_ids=[deployment.id]
                    ),
                    timeout=0.5,
                )

    @pytest.mark.sqlite_only(reason="Transaction begin mode is SQLite-only")
    async def test_sqlite_write_lock_is_held_before_reading(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        # A concurrent connection committing a write between our read and
        # our update must not fail the update with "database is locked".
        # SQLite cannot upgrade a deferred (read) transaction to a write
        # transaction once another writer has committed, so the transaction
        # must start with the write lock (`BEGIN IMMEDIATE`) held.
        db = provide_database_interface()
        engine = await db.engine()
        db_path = sa.make_url(db.database_config.connection_url).database
        assert db_path
        concurrent_writer_outcomes: list[str] = []

        def commit_concurrent_write(conn, cursor, statement, *args, **kwargs):
            if "UPDATE deployment SET" not in statement:
                return
            with sqlite3.connect(db_path, timeout=0.1) as writer:
                try:
                    writer.execute(
                        "UPDATE deployment SET description = 'concurrent' WHERE id = ?",
                        (str(deployment.id),),
                    )
                    concurrent_writer_outcomes.append("committed")
                except sqlite3.OperationalError:
                    concurrent_writer_outcomes.append("blocked")

        sa.event.listen(
            engine.sync_engine, "before_cursor_execute", commit_concurrent_write
        )
        try:
            await models.deployments.mark_deployments_ready(
                db=db, deployment_ids=[deployment.id]
            )
        finally:
            sa.event.remove(
                engine.sync_engine, "before_cursor_execute", commit_concurrent_write
            )

        assert concurrent_writer_outcomes == ["blocked"]
        await session.refresh(deployment)
        assert deployment.status == DeploymentStatus.READY


class TestMarkDeploymentsNotReady:
    async def test_marks_ready_deployments_as_not_ready(
        self,
        session: AsyncSession,
        deployment: orm_models.Deployment,
    ):
        await models.deployments.mark_deployments_ready(
            db=provide_database_interface(),
            deployment_ids=[deployment.id],
        )

        await models.deployments.mark_deployments_not_ready(
            deployment_ids=[deployment.id],
        )
        await session.refresh(deployment)
        assert deployment.status == DeploymentStatus.NOT_READY

    @pytest.mark.sqlite_only(reason="Covers SQLite write-lock upgrade behavior")
    async def test_waits_for_concurrent_write_transaction_on_sqlite(
        self,
        deployment: orm_models.Deployment,
    ):
        db = provide_database_interface()
        await models.deployments.mark_deployments_ready(
            db=db, deployment_ids=[deployment.id]
        )

        lock_acquired = asyncio.Event()
        release = asyncio.Event()

        async def hold_write_lock() -> None:
            async with db.session_context(
                begin_transaction=True, with_for_update=True
            ) as locker:
                await locker.execute(sa.select(1))
                lock_acquired.set()
                await release.wait()

        holder = asyncio.create_task(hold_write_lock())
        await lock_acquired.wait()
        marker = asyncio.create_task(
            models.deployments.mark_deployments_not_ready(
                deployment_ids=[deployment.id]
            )
        )
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(marker), timeout=1.0)
            assert not marker.done()
        finally:
            release.set()
            await holder
        await marker

        async with db.session_context() as session:
            refreshed = await models.deployments.read_deployment(
                session=session, deployment_id=deployment.id
            )
            assert refreshed is not None
            assert refreshed.status == DeploymentStatus.NOT_READY


def _require_postgresql(db) -> None:
    if db.dialect.name != "postgresql":
        pytest.skip(
            "PostgreSQL row locks and deadlock cycles are not visible on SQLite"
        )


async def _get_pg_backend_pid(session: AsyncSession) -> int:
    return (await session.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()


async def _wait_for_ungranted_deployment_lock(
    db,
    holder_pid: int,
    get_waiter_pid: Callable[[], int | None],
) -> None:
    # PostgreSQL records a row-lock wait as an ungranted ShareLock on the
    # holder's transaction id. Filter by captured backend PIDs so parallel
    # test workers on the same PostgreSQL instance cannot satisfy this probe.
    deadline = asyncio.get_running_loop().time() + 8
    while asyncio.get_running_loop().time() < deadline:
        waiter_pid = get_waiter_pid()
        if waiter_pid is not None:
            async with db.session_context() as session:
                waiting = (
                    await session.execute(
                        sa.text(
                            """
                            SELECT count(*)
                            FROM pg_locks AS waiting
                            JOIN pg_locks AS held
                              ON held.granted
                             AND held.locktype = 'transactionid'
                             AND held.transactionid = waiting.transactionid
                             AND held.pid = :holder_pid
                            WHERE waiting.pid = :waiter_pid
                              AND NOT waiting.granted
                              AND waiting.locktype = 'transactionid'
                            """
                        ),
                        {"holder_pid": holder_pid, "waiter_pid": waiter_pid},
                    )
                ).scalar_one()
                await session.rollback()
            if waiting:
                return
        await asyncio.sleep(0.05)
    raise TimeoutError("timed out waiting for a deployment row lock")


def _assert_no_deadlock(results: list[Any]) -> None:
    for result in results:
        if isinstance(result, Exception):
            if "deadlock" in str(result).lower():
                pytest.fail(f"PostgreSQL deadlock: {result}")
            raise result


class TestPostgreSQLSchedulingLocks:
    """Interleavings that SQLite BEGIN IMMEDIATE cannot reproduce."""

    async def test_schedule_update_after_selectin_load_does_not_resurrect_runs(
        self, deployment, db
    ):
        _require_postgresql(db)
        generated = asyncio.Event()
        committed = asyncio.Event()
        inserted: list[UUID] = []

        async def backfill() -> None:
            async with db.session_context(begin_transaction=True) as session:
                # The same load the scheduler uses. schedules are selectin-loaded
                # into this session before the concurrent update commits.
                await session.get(orm_models.Deployment, deployment.id)
                runs = await models.deployments._generate_scheduled_flow_runs(
                    db,
                    session=session,
                    deployment_id=deployment.id,
                    start_time=now("UTC"),
                    end_time=now("UTC") + datetime.timedelta(days=30),
                    min_time=datetime.timedelta(days=1),
                    min_runs=3,
                    max_runs=10,
                )
                assert runs
                generated.set()
                await asyncio.wait_for(committed.wait(), 8)
                inserted.extend(
                    await models.deployments._insert_scheduled_flow_runs(
                        session=session, runs=runs
                    )
                )

        async def deactivate_schedule() -> None:
            await asyncio.wait_for(generated.wait(), 8)
            async with db.session_context(begin_transaction=True) as session:
                schedule = (
                    await models.deployments.read_deployment_schedules(
                        session=session, deployment_id=deployment.id
                    )
                )[0]
                await models.deployments.update_deployment_schedule(
                    session=session,
                    deployment_id=deployment.id,
                    deployment_schedule_id=schedule.id,
                    schedule=schemas.actions.DeploymentScheduleUpdate(active=False),
                )
            committed.set()

        await asyncio.wait_for(
            asyncio.gather(backfill(), deactivate_schedule()), timeout=20
        )
        assert inserted == []
        async with db.session_context() as session:
            rows = await session.execute(
                sa.select(orm_models.FlowRun).where(
                    orm_models.FlowRun.deployment_id == deployment.id
                )
            )
            assert rows.scalars().all() == []

    async def test_description_update_during_open_backfill_still_inserts_runs(
        self, deployment, db
    ):
        _require_postgresql(db)
        generated = asyncio.Event()
        committed = asyncio.Event()
        inserted: list[UUID] = []

        async def backfill() -> None:
            async with db.session_context(begin_transaction=True) as session:
                await session.get(orm_models.Deployment, deployment.id)
                runs = await models.deployments._generate_scheduled_flow_runs(
                    db,
                    session=session,
                    deployment_id=deployment.id,
                    start_time=now("UTC"),
                    end_time=now("UTC") + datetime.timedelta(days=30),
                    min_time=datetime.timedelta(days=1),
                    min_runs=3,
                    max_runs=10,
                )
                assert runs
                generated.set()
                await asyncio.wait_for(committed.wait(), 8)
                inserted.extend(
                    await models.deployments._insert_scheduled_flow_runs(
                        session=session, runs=runs
                    )
                )

        async def describe() -> None:
            await asyncio.wait_for(generated.wait(), 8)
            async with db.session_context(begin_transaction=True) as session:
                await models.deployments.update_deployment(
                    session=session,
                    deployment_id=deployment.id,
                    deployment=schemas.actions.DeploymentUpdate(
                        description="updated during backfill"
                    ),
                )
            committed.set()

        await asyncio.wait_for(asyncio.gather(backfill(), describe()), timeout=20)
        assert set(inserted)
        async with db.session_context() as session:
            refreshed = await models.deployments.read_deployment(
                session=session, deployment_id=deployment.id
            )
            assert refreshed is not None
            assert refreshed.description == "updated during backfill"

    async def test_delete_deployment_does_not_deadlock_with_scheduler_run_lock(
        self, deployment, flow, db
    ):
        _require_postgresql(db)
        async with db.session_context(begin_transaction=True) as session:
            created = await models.flow_runs.create_flow_run(
                session=session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    deployment_id=deployment.id,
                    state=schemas.states.Scheduled(
                        scheduled_time=now("UTC") + datetime.timedelta(days=1)
                    ),
                ),
            )
            run_id = created.id

        await self._assert_delete_waits_on_deployment_before_run(
            db,
            deployment_id=deployment.id,
            run_id=run_id,
            delete=models.deployments.delete_deployment,
        )
        async with db.session_context() as session:
            assert (
                await models.deployments.read_deployment(
                    session=session, deployment_id=deployment.id
                )
                is None
            )

    async def test_delete_deployments_does_not_deadlock_with_scheduler_run_lock(
        self, deployment, flow, db
    ):
        _require_postgresql(db)
        async with db.session_context(begin_transaction=True) as session:
            created = await models.flow_runs.create_flow_run(
                session=session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    deployment_id=deployment.id,
                    state=schemas.states.Scheduled(
                        scheduled_time=now("UTC") + datetime.timedelta(days=1)
                    ),
                ),
            )
            run_id = created.id

        async def delete_many(session, deployment_id):
            await models.deployments.delete_deployments(
                session=session, deployment_ids=[deployment_id]
            )

        await self._assert_delete_waits_on_deployment_before_run(
            db,
            deployment_id=deployment.id,
            run_id=run_id,
            delete=delete_many,
        )

    async def test_delete_flow_does_not_deadlock_with_scheduler_insert(
        self, deployment, flow, db
    ):
        _require_postgresql(db)
        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as session:
                pids["holder"] = await _get_pg_backend_pid(session)
                await session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == deployment.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await models.flow_runs.create_flow_run(
                    session=session,
                    flow_run=schemas.core.FlowRun(
                        flow_id=flow.id,
                        name="scheduled-during-flow-delete",
                    ),
                )

        async def delete_flow() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as session:
                pids["waiter"] = await _get_pg_backend_pid(session)
                await models.flows.delete_flow(session=session, flow_id=flow.id)

        holder = asyncio.create_task(scheduler())
        deleter = asyncio.create_task(delete_flow())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, deleter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, deleter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, deleter, return_exceptions=True)

        async with db.session_context() as session:
            assert (
                await models.flows.read_flow(session=session, flow_id=flow.id) is None
            )

    async def test_concurrent_deletes_of_shared_limit_do_not_deadlock(
        self, session, flow, db
    ):
        _require_postgresql(db)
        await self._assert_shared_limit_deletes(
            session,
            flow,
            db,
            delete_one=lambda db_session, deployment_id: (
                models.deployments.delete_deployment(
                    session=db_session, deployment_id=deployment_id
                )
            ),
        )

    async def test_concurrent_bulk_deletes_of_shared_limit_do_not_deadlock(
        self, session, flow, db
    ):
        _require_postgresql(db)

        async def delete_one(db_session, deployment_id):
            await models.deployments.delete_deployments(
                session=db_session, deployment_ids=[deployment_id]
            )

        await self._assert_shared_limit_deletes(
            session, flow, db, delete_one=delete_one
        )

    async def _assert_delete_waits_on_deployment_before_run(
        self, db, deployment_id, run_id, delete
    ) -> None:
        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as session:
                pids["holder"] = await _get_pg_backend_pid(session)
                await session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == deployment_id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await session.execute(
                    sa.select(db.FlowRun.id)
                    .where(db.FlowRun.id == run_id)
                    .with_for_update()
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as session:
                pids["waiter"] = await _get_pg_backend_pid(session)
                await delete(session=session, deployment_id=deployment_id)

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

    async def _assert_shared_limit_deletes(self, session, flow, db, delete_one) -> None:
        limit = await models.concurrency_limits_v2.create_concurrency_limit(
            session=session,
            concurrency_limit=schemas.actions.ConcurrencyLimitV2Create(
                name=f"shared-{uuid4().hex[:12]}",
                limit=1,
            ),
        )
        await session.commit()
        deployments = []
        for index in (1, 2):
            created = await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name=f"shared-limit-{uuid4().hex[:8]}-{index}",
                    flow_id=flow.id,
                    concurrency_limit_id=limit.id,
                ),
            )
            await models.flow_runs.create_flow_run(
                session=session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    deployment_id=created.id,
                    state=schemas.states.Scheduled(
                        scheduled_time=now("UTC") + datetime.timedelta(days=1)
                    ),
                ),
            )
            deployments.append(created)
        await session.commit()

        async with db.session_context(begin_transaction=True) as setup:
            await setup.execute(
                sa.text(
                    """
                    CREATE TABLE IF NOT EXISTS prefect_pr24169_pause_deployment (
                        id UUID PRIMARY KEY
                    )
                    """
                )
            )
            await setup.execute(
                sa.text(
                    """
                    CREATE OR REPLACE FUNCTION prefect_pr24169_pause_run_delete()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1
                            FROM prefect_pr24169_pause_deployment
                            WHERE id = OLD.deployment_id
                        ) THEN
                            PERFORM pg_sleep(1);
                        END IF;
                        RETURN OLD;
                    END;
                    $$
                    """
                )
            )
            await setup.execute(
                sa.text(
                    "DROP TRIGGER IF EXISTS prefect_pr24169_pause_run_delete ON flow_run"
                )
            )
            await setup.execute(
                sa.text(
                    """
                    CREATE TRIGGER prefect_pr24169_pause_run_delete
                    BEFORE DELETE ON flow_run
                    FOR EACH ROW
                    EXECUTE FUNCTION prefect_pr24169_pause_run_delete()
                    """
                )
            )
            await setup.execute(
                sa.text(
                    """
                    INSERT INTO prefect_pr24169_pause_deployment (id)
                    VALUES (:first_id), (:second_id)
                    """
                ),
                {
                    "first_id": deployments[0].id,
                    "second_id": deployments[1].id,
                },
            )
        try:

            async def run_delete(deployment_id):
                async with db.session_context(begin_transaction=True) as db_session:
                    await delete_one(db_session, deployment_id)

            _assert_no_deadlock(
                list(
                    await asyncio.gather(
                        run_delete(deployments[0].id),
                        run_delete(deployments[1].id),
                        return_exceptions=True,
                    )
                )
            )
        finally:
            async with db.session_context(begin_transaction=True) as teardown:
                await teardown.execute(
                    sa.text(
                        "DROP TRIGGER IF EXISTS prefect_pr24169_pause_run_delete "
                        "ON flow_run"
                    )
                )
                await teardown.execute(
                    sa.text(
                        "DROP FUNCTION IF EXISTS prefect_pr24169_pause_run_delete()"
                    )
                )
                await teardown.execute(
                    sa.text("DROP TABLE IF EXISTS prefect_pr24169_pause_deployment")
                )

        async with db.session_context() as db_session:
            for created in deployments:
                assert (
                    await models.deployments.read_deployment(
                        session=db_session, deployment_id=created.id
                    )
                    is None
                )

    async def test_delete_flows_does_not_deadlock_with_scheduler_locks(
        self, session, db
    ):
        _require_postgresql(db)
        flows = [
            await models.flows.create_flow(
                session=session,
                flow=schemas.core.Flow(name=f"bulk-flow-{uuid4().hex[:8]}"),
            )
            for _ in range(2)
        ]
        deployments = [
            await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name=f"bulk-dep-{uuid4().hex[:8]}",
                    flow_id=f.id,
                ),
            )
            for f in flows
        ]
        await session.commit()
        ordered_deps = sorted(deployments, key=lambda d: d.id)
        low_dep, high_dep = ordered_deps[0], ordered_deps[1]

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == low_dep.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == high_dep.id)
                    .with_for_update()
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.flows.delete_flows(
                    session=db_session,
                    flow_ids=[high_dep.flow_id, low_dep.flow_id],
                )

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            for f in flows:
                assert (
                    await models.flows.read_flow(session=db_session, flow_id=f.id)
                    is None
                )

    async def test_delete_work_queue_does_not_deadlock_with_scheduler_insert(
        self, session, flow, work_queue, db
    ):
        _require_postgresql(db)
        created = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"wq-dep-{uuid4().hex[:8]}",
                flow_id=flow.id,
                work_queue_id=work_queue.id,
            ),
        )
        await session.commit()

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == created.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await models.flow_runs.create_flow_run(
                    session=db_session,
                    flow_run=schemas.core.FlowRun(
                        flow_id=flow.id,
                        deployment_id=created.id,
                        work_queue_id=work_queue.id,
                        name="scheduled-during-wq-delete",
                    ),
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.work_queues.delete_work_queue(
                    session=db_session, work_queue_id=work_queue.id
                )

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.work_queues.read_work_queue(
                    session=db_session, work_queue_id=work_queue.id
                )
                is None
            )

    async def test_delete_work_pool_queue_does_not_deadlock_with_scheduler_insert(
        self, session, flow, work_pool, db
    ):
        _require_postgresql(db)
        pool_queue = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(
                name=f"pool-q-{uuid4().hex[:8]}"
            ),
        )
        created = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"wpq-dep-{uuid4().hex[:8]}",
                flow_id=flow.id,
                work_queue_id=pool_queue.id,
            ),
        )
        await session.commit()

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == created.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await models.flow_runs.create_flow_run(
                    session=db_session,
                    flow_run=schemas.core.FlowRun(
                        flow_id=flow.id,
                        deployment_id=created.id,
                        work_queue_id=pool_queue.id,
                        name="scheduled-during-wpq-delete",
                    ),
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.workers.delete_work_queue(
                    session=db_session, work_queue_id=pool_queue.id
                )

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.work_queues.read_work_queue(
                    session=db_session, work_queue_id=pool_queue.id
                )
                is None
            )

    async def test_delete_concurrency_limit_does_not_deadlock_with_delete_deployment(
        self, session, flow, db
    ):
        _require_postgresql(db)
        limit = await models.concurrency_limits_v2.create_concurrency_limit(
            session=session,
            concurrency_limit=schemas.actions.ConcurrencyLimitV2Create(
                name=f"direct-del-{uuid4().hex[:12]}",
                limit=1,
            ),
        )
        created = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"limit-dep-{uuid4().hex[:8]}",
                flow_id=flow.id,
                concurrency_limit_id=limit.id,
            ),
        )
        await session.commit()

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def deployment_deleter() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == created.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await db_session.execute(
                    sa.delete(db.ConcurrencyLimitV2).where(
                        db.ConcurrencyLimitV2.id == limit.id
                    )
                )

        async def limit_deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.concurrency_limits_v2.delete_concurrency_limit(
                    session=db_session, concurrency_limit_id=limit.id
                )

        holder = asyncio.create_task(deployment_deleter())
        waiter = asyncio.create_task(limit_deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.concurrency_limits_v2.read_concurrency_limit(
                    session=db_session, concurrency_limit_id=limit.id
                )
                is None
            )

    async def test_delete_block_document_does_not_deadlock_with_scheduler_insert(
        self, session, flow, block_document, db
    ):
        _require_postgresql(db)
        created = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"block-dep-{uuid4().hex[:8]}",
                flow_id=flow.id,
                infrastructure_document_id=block_document.id,
            ),
        )
        await session.commit()

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == created.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await models.flow_runs.create_flow_run(
                    session=db_session,
                    flow_run=schemas.core.FlowRun(
                        flow_id=flow.id,
                        deployment_id=created.id,
                        infrastructure_document_id=block_document.id,
                        name="scheduled-during-block-delete",
                    ),
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.block_documents.delete_block_document(
                    session=db_session, block_document_id=block_document.id
                )

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.block_documents.read_block_document_by_id(
                    session=db_session, block_document_id=block_document.id
                )
                is None
            )

    async def test_delete_storage_block_document_does_not_deadlock_with_scheduler_locks(
        self, session, flow, block_document, db
    ):
        _require_postgresql(db)
        deployments = [
            await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name=f"storage-block-dep-{uuid4().hex[:8]}",
                    flow_id=flow.id,
                    storage_document_id=block_document.id,
                ),
            )
            for _ in range(2)
        ]
        await session.commit()
        ordered_deps = sorted(deployments, key=lambda d: d.id)
        low_dep, high_dep = ordered_deps[0], ordered_deps[1]

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == low_dep.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == high_dep.id)
                    .with_for_update()
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.block_documents.delete_block_document(
                    session=db_session, block_document_id=block_document.id
                )

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.block_documents.read_block_document_by_id(
                    session=db_session, block_document_id=block_document.id
                )
                is None
            )

    async def test_delete_work_pool_does_not_deadlock_with_scheduler_insert(
        self, session, flow, work_pool, db
    ):
        _require_postgresql(db)
        pool_queue = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(
                name=f"pool-del-q-{uuid4().hex[:8]}"
            ),
        )
        created = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"wp-del-dep-{uuid4().hex[:8]}",
                flow_id=flow.id,
                work_queue_id=pool_queue.id,
            ),
        )
        await session.commit()

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == created.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await models.flow_runs.create_flow_run(
                    session=db_session,
                    flow_run=schemas.core.FlowRun(
                        flow_id=flow.id,
                        deployment_id=created.id,
                        work_queue_id=pool_queue.id,
                        name="scheduled-during-wp-delete",
                    ),
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.workers.delete_work_pool(
                    session=db_session, work_pool_id=work_pool.id
                )

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.workers.read_work_pool(
                    session=db_session, work_pool_id=work_pool.id
                )
                is None
            )

    async def test_delete_block_schema_does_not_deadlock_with_scheduler_insert(
        self, session, flow, block_document, db
    ):
        _require_postgresql(db)
        created = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"bs-del-dep-{uuid4().hex[:8]}",
                flow_id=flow.id,
                infrastructure_document_id=block_document.id,
            ),
        )
        await session.commit()

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == created.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await models.flow_runs.create_flow_run(
                    session=db_session,
                    flow_run=schemas.core.FlowRun(
                        flow_id=flow.id,
                        deployment_id=created.id,
                        infrastructure_document_id=block_document.id,
                        name="scheduled-during-bs-delete",
                    ),
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.block_schemas.delete_block_schema(
                    session=db_session,
                    block_schema_id=block_document.block_schema_id,
                )

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.block_schemas.read_block_schema(
                    session=db_session,
                    block_schema_id=block_document.block_schema_id,
                )
                is None
            )

    async def test_delete_block_type_does_not_deadlock_with_scheduler_insert(
        self, session, flow, block_document, db
    ):
        _require_postgresql(db)
        created = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"bt-del-dep-{uuid4().hex[:8]}",
                flow_id=flow.id,
                infrastructure_document_id=block_document.id,
            ),
        )
        await session.commit()

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def scheduler() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == created.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await models.flow_runs.create_flow_run(
                    session=db_session,
                    flow_run=schemas.core.FlowRun(
                        flow_id=flow.id,
                        deployment_id=created.id,
                        infrastructure_document_id=block_document.id,
                        name="scheduled-during-bt-delete",
                    ),
                )

        async def deleter() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.block_types.delete_block_type(
                    session=db_session,
                    block_type_id=block_document.block_type_id,
                )

        holder = asyncio.create_task(scheduler())
        waiter = asyncio.create_task(deleter())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.block_types.read_block_type(
                    session=db_session,
                    block_type_id=block_document.block_type_id,
                )
                is None
            )

    async def test_update_deployment_clear_limit_waits_for_ordered_sibling_locks(
        self, session, flow, db
    ):
        _require_postgresql(db)
        limit = await models.concurrency_limits_v2.create_concurrency_limit(
            session=session,
            concurrency_limit=schemas.actions.ConcurrencyLimitV2Create(
                name=f"clear-limit-{uuid4().hex[:12]}",
                limit=1,
            ),
        )
        deployments = [
            await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name=f"clear-limit-dep-{uuid4().hex[:8]}",
                    flow_id=flow.id,
                    concurrency_limit_id=limit.id,
                ),
            )
            for _ in range(2)
        ]
        await session.commit()
        ordered_deps = sorted(deployments, key=lambda d: d.id)
        low_dep, high_dep = ordered_deps[0], ordered_deps[1]

        held = asyncio.Event()
        release = asyncio.Event()
        pids: dict[str, int | None] = {"holder": None, "waiter": None}

        async def sibling_deleter() -> None:
            async with db.session_context(begin_transaction=True) as db_session:
                pids["holder"] = await _get_pg_backend_pid(db_session)
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == low_dep.id)
                    .with_for_update()
                )
                held.set()
                await release.wait()
                await db_session.execute(
                    sa.select(db.Deployment.id)
                    .where(db.Deployment.id == high_dep.id)
                    .with_for_update()
                )
                await db_session.execute(
                    sa.delete(db.ConcurrencyLimitV2).where(
                        db.ConcurrencyLimitV2.id == limit.id
                    )
                )

        async def patch_clear_limit() -> None:
            await held.wait()
            async with db.session_context(begin_transaction=True) as db_session:
                pids["waiter"] = await _get_pg_backend_pid(db_session)
                await models.deployments.update_deployment(
                    session=db_session,
                    deployment_id=high_dep.id,
                    deployment=schemas.actions.DeploymentUpdate(concurrency_limit=None),
                )

        holder = asyncio.create_task(sibling_deleter())
        waiter = asyncio.create_task(patch_clear_limit())
        try:
            await asyncio.wait_for(held.wait(), 8)
            assert pids["holder"] is not None
            await _wait_for_ungranted_deployment_lock(
                db, pids["holder"], lambda: pids["waiter"]
            )
            release.set()
            _assert_no_deadlock(
                list(await asyncio.gather(holder, waiter, return_exceptions=True))
            )
        finally:
            release.set()
            for task in (holder, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)

        async with db.session_context() as db_session:
            assert (
                await models.concurrency_limits_v2.read_concurrency_limit(
                    session=db_session, concurrency_limit_id=limit.id
                )
                is None
            )
