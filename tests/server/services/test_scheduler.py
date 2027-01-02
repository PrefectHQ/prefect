import asyncio
import datetime
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

import prefect.server.services.scheduler as scheduler_module
from prefect.server import models, schemas
from prefect.server.database import PrefectDBInterface
from prefect.server.services.scheduler import (
    _get_current_schedule_snapshots_query,
    _get_parent_lock_query,
    _get_select_deployments_to_schedule_query,
    schedule_deployments,
    schedule_recent_deployments,
)
from prefect.settings import (
    PREFECT_API_SERVICES_SCHEDULER_INSERT_BATCH_SIZE,
    PREFECT_API_SERVICES_SCHEDULER_MAX_RUNS,
    PREFECT_API_SERVICES_SCHEDULER_MAX_SCHEDULED_TIME,
    PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS,
    PREFECT_API_SERVICES_SCHEDULER_MIN_SCHEDULED_TIME,
    PREFECT_SERVER_SERVICES_SCHEDULER_RECENT_DEPLOYMENTS_LOOP_SECONDS,
    temporary_settings,
)
from prefect.settings.context import get_current_settings
from prefect.types._datetime import now
from prefect.utilities.callables import parameter_schema

pytestmark = pytest.mark.clear_db


@pytest.mark.parametrize("schedule_type", ["cron", "interval"])
async def test_berlin_fall_back_scheduler_refill(
    flow: schemas.core.Flow,
    session: AsyncSession,
    db: PrefectDBInterface,
    monkeypatch: pytest.MonkeyPatch,
    schedule_type: str,
):
    """Refilling a persisted queue preserves cron's first-occurrence policy."""
    zone = ZoneInfo("Europe/Berlin")
    before = datetime.datetime(2026, 10, 25, 2, 31, tzinfo=zone)
    refill = datetime.datetime(2026, 10, 25, 2, 31, tzinfo=zone, fold=1).astimezone(
        datetime.timezone.utc
    )
    schedule = (
        schemas.schedules.CronSchedule(cron="*/15 * * * *", timezone=zone.key)
        if schedule_type == "cron"
        else schemas.schedules.IntervalSchedule(
            interval=datetime.timedelta(minutes=15),
            anchor_date=before.replace(hour=0, minute=0),
            timezone=zone.key,
        )
    )
    deployment = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name="berlin-fall-back",
            flow_id=flow.id,
            schedules=[schemas.core.DeploymentSchedule(schedule=schedule)],
        ),
    )
    await session.commit()

    with temporary_settings(
        {
            PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS: 3,
            PREFECT_API_SERVICES_SCHEDULER_MAX_RUNS: 100,
            PREFECT_API_SERVICES_SCHEDULER_MIN_SCHEDULED_TIME: datetime.timedelta(
                hours=1
            ),
            PREFECT_API_SERVICES_SCHEDULER_MAX_SCHEDULED_TIME: datetime.timedelta(
                days=100
            ),
        }
    ):
        monkeypatch.setattr(
            "prefect.server.services.scheduler.now",
            lambda *_: before.astimezone(datetime.timezone.utc),
        )
        await schedule_deployments()
        initial_runs = await models.flow_runs.read_flow_runs(session)
        assert initial_runs
        initial_ids = {run.id for run in initial_runs}

        monkeypatch.setattr("prefect.server.services.scheduler.now", lambda *_: refill)
        query = _get_select_deployments_to_schedule_query(
            db, 100, 3, datetime.timedelta(hours=1)
        )
        assert deployment.id in (await session.execute(query)).scalars().all()
        await schedule_deployments()

        runs = await models.flow_runs.read_flow_runs(session)
        dates = [run.expected_start_time.astimezone(zone) for run in runs]
        repeated = [date for date in dates if date.hour == 2 and date.fold == 1]
        assert len(repeated) == (0 if schedule_type == "cron" else 4)
        assert initial_ids <= {run.id for run in runs}
        assert len(runs) > len(initial_runs)
        assert all(
            run.expected_start_time.timestamp() >= refill.timestamp()
            for run in runs
            if run.id not in initial_ids
        )
        assert len({run.expected_start_time.timestamp() for run in runs}) == len(runs)

        await schedule_deployments()
        assert {run.id for run in await models.flow_runs.read_flow_runs(session)} == {
            run.id for run in runs
        }


@pytest.fixture
async def deployment_without_schedules(flow: schemas.core.Flow, session: AsyncSession):
    deployment = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name="no schedules",
            flow_id=flow.id,
        ),
    )
    await session.commit()
    return deployment


@pytest.fixture
async def deployment_with_inactive_schedules(
    flow: schemas.core.Flow, session: AsyncSession
):
    deployment = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name="inactive schedules",
            flow_id=flow.id,
            schedules=[
                schemas.core.DeploymentSchedule(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(hours=1)
                    ),
                    active=False,
                ),
                schemas.core.DeploymentSchedule(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(hours=2)
                    ),
                    active=False,
                ),
                schemas.core.DeploymentSchedule(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(hours=4)
                    ),
                    active=False,
                ),
            ],
        ),
    )
    await session.commit()
    return deployment


@pytest.fixture
async def deployment_with_active_schedules(
    flow: schemas.core.Flow, session: AsyncSession
):
    deployment = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name="active schedules",
            flow_id=flow.id,
            schedules=[
                schemas.core.DeploymentSchedule(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(hours=1)
                    ),
                    active=True,
                ),
                schemas.core.DeploymentSchedule(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(hours=2)
                    ),
                    active=True,
                ),
                schemas.core.DeploymentSchedule(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(hours=4)
                    ),
                    active=False,
                ),
            ],
        ),
    )
    await session.commit()
    return deployment


async def test_create_schedules_from_deployment(
    session: AsyncSession,
    deployment_with_active_schedules: schemas.core.Deployment,
):
    settings = get_current_settings().server.services.scheduler
    min_runs = settings.min_runs

    active_schedules = [
        s.schedule
        for s in await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment_with_active_schedules.id,
            deployment_schedule_filter=schemas.filters.DeploymentScheduleFilter(
                active=schemas.filters.DeploymentScheduleFilterActive(eq_=True)
            ),
        )
    ]
    num_active_schedules = len(active_schedules)

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 0

    await schedule_deployments()
    runs = await models.flow_runs.read_flow_runs(session)
    assert len(runs) == min_runs * num_active_schedules

    expected_dates: set[datetime.datetime] = set()
    for schedule in active_schedules:
        expected_dates.update(await schedule.get_dates(min_runs))
    assert set(expected_dates) == {r.state.state_details.scheduled_time for r in runs}

    assert all([r.state_name == "Scheduled" for r in runs]), (
        "Scheduler sets flow_run.state_name"
    )


async def test_create_parametrized_schedules_from_deployment(
    flow: schemas.core.Flow, session: AsyncSession
):
    settings = get_current_settings().server.services.scheduler
    min_runs = settings.min_runs

    schedule = schemas.schedules.IntervalSchedule(
        interval=datetime.timedelta(days=30),
        anchor_date=now("UTC"),
    )

    def func_for_params(name: str, x: int = 42):
        pass

    param_schema = parameter_schema(func_for_params).model_dump_for_openapi()

    await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name="test",
            flow_id=flow.id,
            parameters={"name": "deployment-test", "x": 11},
            parameter_openapi_schema=param_schema,
            schedules=[
                schemas.core.DeploymentSchedule(
                    schedule=schedule,
                    parameters={"name": "whoami"},
                    active=True,
                ),
                schemas.core.DeploymentSchedule(
                    schedule=schedule,  # Same schedule/timing
                    parameters={"name": "whoami2"},  # Different parameters
                    active=True,
                ),
            ],
        ),
    )
    await session.commit()

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 0

    await schedule_deployments()
    runs = await models.flow_runs.read_flow_runs(session)

    # Should have min_runs from each of the two schedules
    assert len(runs) == 2 * min_runs

    expected_dates = await schedule.get_dates(min_runs)

    for schedule_param_name in ("whoami", "whoami2"):
        schedule_runs = [
            r for r in runs if r.parameters.get("name") == schedule_param_name
        ]
        assert len(schedule_runs) == min_runs

        # Each schedule has overwritten the deployment parameter `name`
        assert all(r.parameters["name"] == schedule_param_name for r in schedule_runs)

        # Each schedule has not changed the other deployment parameters
        assert all(r.parameters["x"] == 11 for r in schedule_runs)

        # Each schedule has scheduled the same datetimes
        assert set(expected_dates) == {
            r.state.state_details.scheduled_time for r in schedule_runs
        }


async def test_create_parametrized_schedules_with_slugs(
    flow: schemas.core.Flow, session: AsyncSession
):
    """Test that schedules with slugs use them in idempotency keys, and schedules without slugs fall back to ID"""
    settings = get_current_settings().server.services.scheduler
    min_runs = settings.min_runs

    schedule = schemas.schedules.IntervalSchedule(
        interval=datetime.timedelta(days=30),
        anchor_date=now("UTC"),
    )

    deployment = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name="test",
            flow_id=flow.id,
            parameters={"name": "deployment-test", "x": 11},
            schedules=[
                schemas.core.DeploymentSchedule(
                    schedule=schedule,
                    parameters={"name": "whoami"},
                    slug="my-schedule",
                    active=True,
                ),
                schemas.core.DeploymentSchedule(
                    schedule=schedule,  # Same schedule/timing
                    parameters={"name": "whoami2"},  # Different parameters
                    active=True,  # No slug on this one
                ),
            ],
        ),
    )
    await session.commit()

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 0

    await schedule_deployments()
    runs = await models.flow_runs.read_flow_runs(session)

    # We should get min_runs * 2 because we have two schedules
    assert len(runs) == min_runs * 2

    # Check that we have runs with both sets of parameters
    run_params = {(r.parameters["name"], r.parameters["x"]) for r in runs}
    assert run_params == {("whoami", 11), ("whoami2", 11)}

    # Get the deployment schedules to check their IDs/slugs
    schedules = await models.deployments.read_deployment_schedules(
        session=session,
        deployment_id=deployment.id,
    )
    schedule_with_slug = next(s for s in schedules if s.slug == "my-schedule")
    schedule_without_slug = next(s for s in schedules if not s.slug)

    # Verify the schedule with slug has the expected properties
    assert schedule_with_slug.slug == "my-schedule"
    assert schedule_with_slug.parameters == {"name": "whoami"}
    assert schedule_with_slug.active is True

    # Check that idempotency keys use slugs when available and IDs when not
    expected_dates = await schedule.get_dates(min_runs)
    for date in expected_dates:
        # Find runs for this date
        date_runs = [r for r in runs if r.state.state_details.scheduled_time == date]
        assert len(date_runs) == 2  # Should have two runs per date

        # One run should use the schedule ID in its idempotency key
        assert any(
            f"scheduled {deployment.id} {schedule_with_slug.id} {date}"
            == r.idempotency_key
            for r in date_runs
        )
        # The other run should use its schedule ID
        assert any(
            f"scheduled {deployment.id} {schedule_without_slug.id} {date}"
            == r.idempotency_key
            for r in date_runs
        )


async def test_create_schedule_respects_max_future_time(
    flow: schemas.core.Flow, session: AsyncSession
):
    settings = get_current_settings().server.services.scheduler
    max_scheduled_time = settings.max_scheduled_time
    min_runs = settings.min_runs

    deployment = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name="test",
            flow_id=flow.id,
            schedules=[
                schemas.core.DeploymentSchedule(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(days=30)
                    ),
                    active=True,
                )
            ],
        ),
    )
    await session.commit()

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 0

    await schedule_deployments()
    runs = await models.flow_runs.read_flow_runs(session)
    # the schedule would generate 100 runs, but we limit it to min_runs
    # since they would all be past the max_scheduled_time
    assert len(runs) == min_runs

    # runs for this deployment should be no more than max_scheduled_time in the future
    deployment_runs = [r for r in runs if r.deployment_id == deployment.id]
    assert all(
        r.state.state_details.scheduled_time < now("UTC") + max_scheduled_time
        for r in deployment_runs
    )


async def test_create_schedules_from_multiple_deployments(
    flow: schemas.core.Flow,
    session: AsyncSession,
    deployment_without_schedules,
    deployment_with_active_schedules,
    deployment_with_inactive_schedules,
):
    settings = get_current_settings().server.services.scheduler
    min_runs = settings.min_runs

    active_schedules = [
        s.schedule
        for s in await models.deployments.read_deployment_schedules(
            session=session,
            deployment_id=deployment_with_active_schedules.id,
            deployment_schedule_filter=schemas.filters.DeploymentScheduleFilter(
                active=schemas.filters.DeploymentScheduleFilterActive(eq_=True)
            ),
        )
    ]
    num_active_schedules = len(active_schedules)

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 0

    await schedule_deployments()
    runs = await models.flow_runs.read_flow_runs(session)
    # min_runs per active schedule - only the active deployment had active schedules
    assert len(runs) == min_runs * num_active_schedules

    # confirm that the runs are for the active deployment
    assert all(r.deployment_id == deployment_with_active_schedules.id for r in runs)


async def test_create_schedules_from_multiple_deployments_in_batches(flow, session):
    settings = get_current_settings().server.services.scheduler
    min_runs = settings.min_runs

    for i in range(10):
        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name=f"test-{i}",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(hours=1)
                        ),
                        active=True,
                    )
                ],
            ),
        )
    await session.commit()

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 0

    with temporary_settings(
        {
            PREFECT_API_SERVICES_SCHEDULER_INSERT_BATCH_SIZE: 7,
        }
    ):
        await schedule_deployments()

    runs = await models.flow_runs.read_flow_runs(session)
    assert len(runs) == 10 * min_runs


async def test_scheduler_respects_paused(
    session: AsyncSession,
    deployment_with_active_schedules: schemas.core.Deployment,
):
    # pause the deployment
    await models.deployments.update_deployment(
        session=session,
        deployment_id=deployment_with_active_schedules.id,
        deployment=schemas.actions.DeploymentUpdate(paused=True),
    )
    await session.commit()

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 0

    await schedule_deployments()
    runs = await models.flow_runs.read_flow_runs(session)
    assert len(runs) == 0


async def test_scheduler_runs_when_too_few_scheduled_runs_but_doesnt_overwrite(
    flow: schemas.core.Flow,
    session: AsyncSession,
):
    """
    Create 3 runs, cancel one, and check that the scheduler doesn't overwrite the cancelled run
    """
    deployment = await models.deployments.create_deployment(
        session=session,
        deployment=schemas.core.Deployment(
            name="test",
            flow_id=flow.id,
            schedules=[
                schemas.core.DeploymentSchedule(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=datetime.timedelta(hours=1)
                    ),
                    active=True,
                )
            ],
        ),
    )
    await session.commit()

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 0

    # run multiple loops
    await schedule_deployments()
    await schedule_deployments()

    n_runs = await models.flow_runs.count_flow_runs(session)
    assert n_runs == 3

    runs = await models.flow_runs.read_flow_runs(
        session,
        limit=1,
        flow_run_filter=schemas.filters.FlowRunFilter(
            state=dict(type=dict(any_=["SCHEDULED"]))
        ),
    )

    # cancel one run
    await models.flow_runs.set_flow_run_state(
        session, runs[0].id, state=schemas.states.Cancelled()
    )
    await session.commit()

    # run scheduler again
    await schedule_deployments()
    runs = await models.flow_runs.read_flow_runs(
        session,
        flow_run_filter=schemas.filters.FlowRunFilter(
            deployment_id=dict(any_=[deployment.id])
        ),
    )
    assert len(runs) == 3
    assert {r.state_type for r in runs} == {"SCHEDULED", "SCHEDULED", "CANCELLED"}


async def test_only_looks_at_deployments_with_active_schedules(
    session: AsyncSession,
    deployment_with_active_schedules: schemas.core.Deployment,
    deployment_with_inactive_schedules: schemas.core.Deployment,
    deployment_without_schedules: schemas.core.Deployment,
):
    await schedule_deployments()
    runs = await models.flow_runs.read_flow_runs(session)
    # only the active deployment should have runs
    assert all(r.deployment_id == deployment_with_active_schedules.id for r in runs)


class TestRecentDeploymentsScheduler:
    async def test_recent_scheduler_picks_up_recent_deployments(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
    ):
        settings = get_current_settings().server.services.scheduler
        min_runs = settings.min_runs

        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="new deployment",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(hours=1)
                        ),
                        active=True,
                    )
                ],
            ),
        )
        await session.commit()

        n_runs = await models.flow_runs.count_flow_runs(session)
        assert n_runs == 0

        await schedule_recent_deployments()
        runs = await models.flow_runs.read_flow_runs(session)
        assert len(runs) == min_runs

    async def test_recent_scheduler_ignores_deployments_with_inactive_schedules(
        self, session, deployment_with_inactive_schedules
    ):
        n_runs = await models.flow_runs.count_flow_runs(session)
        assert n_runs == 0

        await schedule_recent_deployments()
        runs = await models.flow_runs.read_flow_runs(session)
        assert len(runs) == 0

    async def test_recent_scheduler_ignores_old_deployments(
        self,
        db: PrefectDBInterface,
        flow: schemas.core.Flow,
        session: AsyncSession,
    ):
        settings = get_current_settings().server.services.scheduler
        recent_loop_seconds = settings.recent_deployments_loop_seconds

        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="old deployment",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(hours=1)
                        ),
                        active=True,
                    )
                ],
            ),
        )
        # Set the deployment's updated time to be older than the recent loop
        old_time = now("UTC") - datetime.timedelta(seconds=recent_loop_seconds + 10)
        await session.execute(
            sa.update(db.Deployment)
            .where(db.Deployment.id == deployment.id)
            .values(updated=old_time)
        )
        await session.commit()

        n_runs = await models.flow_runs.count_flow_runs(session)
        assert n_runs == 0

        await schedule_recent_deployments()
        runs = await models.flow_runs.read_flow_runs(session)
        # Should not pick up old deployment
        assert len(runs) == 0

    async def test_recent_scheduler_works_within_expected_loop_interval(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
    ):
        """
        Verifies that the recent scheduler picks up deployments created within
        PREFECT_SERVER_SERVICES_SCHEDULER_RECENT_DEPLOYMENTS_LOOP_SECONDS + 1 seconds
        """
        settings = get_current_settings().server.services.scheduler
        min_runs = settings.min_runs

        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="new deployment",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(hours=1)
                        ),
                        active=True,
                    )
                ],
            ),
        )
        await session.commit()

        n_runs = await models.flow_runs.count_flow_runs(session)
        assert n_runs == 0

        # Use a long loop interval to ensure the deployment is picked up
        with temporary_settings(
            {PREFECT_SERVER_SERVICES_SCHEDULER_RECENT_DEPLOYMENTS_LOOP_SECONDS: 60}
        ):
            await schedule_recent_deployments()

        runs = await models.flow_runs.read_flow_runs(session)
        assert len(runs) == min_runs


class TestScheduleRulesWaterfall:
    """
    These tests verify the scheduling waterfall, which is:

    - Runs will be generated starting on or after the `start_time`
    - No more than `max_runs` runs will be generated
    - No runs will be generated after `end_time` is reached
    - At least `min_runs` runs will be generated
    - Runs will be generated until at least `start_time + min_time` is reached
    """

    @pytest.fixture
    async def deployment(self, flow: schemas.core.Flow, session: AsyncSession):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="hourly",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=datetime.timedelta(hours=1)
                        ),
                        active=True,
                    )
                ],
            ),
        )
        await session.commit()
        return deployment

    @pytest.mark.parametrize(
        "interval,n",
        [
            # schedule until we at least exceed an hour
            (datetime.timedelta(minutes=1), 61),
            # schedule at least 3 runs
            (datetime.timedelta(hours=1), 3),
            # schedule until we at least exceed an hour
            (datetime.timedelta(minutes=5), 13),
            # schedule until at most 100 days
            (datetime.timedelta(days=60), 2),
        ],
    )
    async def test_create_schedule_respects_max_future_time(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        interval: datetime.timedelta,
        n: int,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # Freeze the scheduler's clock so a slow run can't move its `now()` past
        # the anchor, which would push the first run out by a full interval.
        frozen_now = now("UTC")
        monkeypatch.setattr(
            "prefect.server.services.scheduler.now", lambda *_: frozen_now
        )
        await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="test",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=interval,
                            anchor_date=frozen_now + datetime.timedelta(seconds=1),
                        ),
                        active=True,
                    )
                ],
            ),
        )
        await session.commit()

        # assert clean slate
        assert (await models.flow_runs.count_flow_runs(session)) == 0

        # run scheduler
        await schedule_deployments()

        runs = await models.flow_runs.read_flow_runs(session)
        assert len(runs) == n

    async def test_min_runs_honored_when_min_time_reached(
        self, session: AsyncSession, deployment: schemas.core.Deployment
    ):
        """When min_time would not produce enough runs, min_runs takes precedence."""
        settings = get_current_settings().server.services.scheduler
        min_runs = settings.min_runs

        await schedule_deployments()

        runs = await models.flow_runs.read_flow_runs(session)
        # With hourly schedule and min_runs=3 (default), we should have at least 3 runs
        assert len(runs) >= min_runs


class TestMultiScheduleDeployments:
    """Regression tests for multi-schedule deployments where high-frequency
    schedules stop producing runs because the scheduler's deployment
    selection query checked aggregate run counts across all schedules
    instead of per-schedule counts."""

    async def test_scheduler_selects_deployment_when_one_schedule_exhausted(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
    ):
        """
        When a deployment has multiple schedules with different frequencies,
        and the high-frequency schedule's runs are consumed (no longer SCHEDULED),
        the scheduler query should still select the deployment for re-scheduling.

        Previously, the query checked aggregate count/max_time across ALL schedules,
        so a deployment would not be re-selected if other schedules still had plenty
        of future runs - even though one schedule was completely starved.
        """
        with temporary_settings(
            {
                PREFECT_API_SERVICES_SCHEDULER_MAX_RUNS: 5,
                PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS: 3,
                PREFECT_API_SERVICES_SCHEDULER_MIN_SCHEDULED_TIME: datetime.timedelta(
                    hours=1
                ),
                PREFECT_API_SERVICES_SCHEDULER_MAX_SCHEDULED_TIME: datetime.timedelta(
                    days=100
                ),
            }
        ):
            deployment = await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name="three-schedules",
                    flow_id=flow.id,
                    schedules=[
                        schemas.core.DeploymentSchedule(
                            schedule=schemas.schedules.IntervalSchedule(
                                interval=datetime.timedelta(minutes=15),
                            ),
                            active=True,
                        ),
                        schemas.core.DeploymentSchedule(
                            schedule=schemas.schedules.IntervalSchedule(
                                interval=datetime.timedelta(hours=2),
                            ),
                            active=True,
                        ),
                        schemas.core.DeploymentSchedule(
                            schedule=schemas.schedules.IntervalSchedule(
                                interval=datetime.timedelta(hours=6),
                            ),
                            active=True,
                        ),
                    ],
                ),
            )
            await session.commit()

            dep_schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment.id,
                deployment_schedule_filter=schemas.filters.DeploymentScheduleFilter(
                    active=schemas.filters.DeploymentScheduleFilterActive(eq_=True)
                ),
            )

            freq_schedule = next(
                s
                for s in dep_schedules
                if s.schedule.interval == datetime.timedelta(minutes=15)
            )

            await schedule_deployments()

            runs = await models.flow_runs.read_flow_runs(session)
            assert len(runs) == 11  # 5 + 3 + 3

            settings = get_current_settings().server.services.scheduler
            query = _get_select_deployments_to_schedule_query(
                db,
                settings.deployment_batch_size,
                settings.min_runs,
                settings.min_scheduled_time,
            )
            result = await session.execute(query)
            assert len(result.scalars().all()) == 0

            freq_runs = [
                r for r in runs if r.created_by and r.created_by.id == freq_schedule.id
            ]
            assert len(freq_runs) == 5

            for r in freq_runs:
                await models.flow_runs.set_flow_run_state(
                    session, r.id, state=schemas.states.Completed()
                )
            await session.commit()

            query2 = _get_select_deployments_to_schedule_query(
                db,
                settings.deployment_batch_size,
                settings.min_runs,
                settings.min_scheduled_time,
            )
            result2 = await session.execute(query2)
            selected = result2.scalars().all()
            assert len(selected) == 1, (
                "Deployment should be selected when one schedule has no SCHEDULED runs"
            )
            assert selected[0] == deployment.id

    async def test_scheduler_generates_new_runs_after_time_passes(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
    ):
        """
        End-to-end test: after a high-frequency schedule's runs are consumed
        and time has passed, the scheduler should generate new future runs
        for that schedule.

        We simulate time passing by deleting the completed runs (so idempotency
        keys don't conflict) - in the real world, new dates would be generated
        because start_time=now() would have advanced.
        """
        with temporary_settings(
            {
                PREFECT_API_SERVICES_SCHEDULER_MAX_RUNS: 5,
                PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS: 3,
                PREFECT_API_SERVICES_SCHEDULER_MIN_SCHEDULED_TIME: datetime.timedelta(
                    hours=1
                ),
                PREFECT_API_SERVICES_SCHEDULER_MAX_SCHEDULED_TIME: datetime.timedelta(
                    days=100
                ),
            }
        ):
            deployment = await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name="three-schedules-e2e",
                    flow_id=flow.id,
                    schedules=[
                        schemas.core.DeploymentSchedule(
                            schedule=schemas.schedules.IntervalSchedule(
                                interval=datetime.timedelta(minutes=15),
                            ),
                            active=True,
                        ),
                        schemas.core.DeploymentSchedule(
                            schedule=schemas.schedules.IntervalSchedule(
                                interval=datetime.timedelta(hours=6),
                            ),
                            active=True,
                        ),
                    ],
                ),
            )
            await session.commit()

            dep_schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment.id,
                deployment_schedule_filter=schemas.filters.DeploymentScheduleFilter(
                    active=schemas.filters.DeploymentScheduleFilterActive(eq_=True)
                ),
            )

            freq_schedule = next(
                s
                for s in dep_schedules
                if s.schedule.interval == datetime.timedelta(minutes=15)
            )

            await schedule_deployments()

            runs = await models.flow_runs.read_flow_runs(session)
            freq_runs = [
                r for r in runs if r.created_by and r.created_by.id == freq_schedule.id
            ]
            assert len(freq_runs) == 5

            for r in freq_runs:
                await session.execute(
                    sa.delete(db.FlowRun).where(db.FlowRun.id == r.id)
                )
            await session.commit()

            await schedule_deployments()

            all_runs = await models.flow_runs.read_flow_runs(session)
            scheduled = [
                r
                for r in all_runs
                if r.state_type == schemas.states.StateType.SCHEDULED
            ]
            freq_scheduled = [
                r
                for r in scheduled
                if r.created_by and r.created_by.id == freq_schedule.id
            ]

            assert len(freq_scheduled) > 0, (
                "After deleting consumed runs, the scheduler should create new runs "
                "for the frequent schedule."
            )


class TestSchedulerQueryUsesPartialIndex:
    """The per-schedule deployment-selection query relies on the partial index
    `ix_flow_run__schedule_id_scheduler`, whose predicate is
    `... AND auto_scheduled = true` (Postgres) / `... AND auto_scheduled = 1`
    (SQLite).

    The query's `auto_scheduled` filter must compile to the same equality form.
    `.is_(True)` compiles to `auto_scheduled IS true` / `IS 1`, which neither
    planner accepts as implying the index's `= true` / `= 1` predicate, so the
    index is silently disqualified and the query falls back to a full scan.
    """

    @pytest.mark.parametrize(
        "dialect, expected, forbidden",
        [
            ("postgresql", "auto_scheduled = true", "auto_scheduled IS true"),
            ("sqlite", "auto_scheduled = 1", "auto_scheduled IS 1"),
        ],
    )
    def test_auto_scheduled_predicate_matches_partial_index(
        self, db: PrefectDBInterface, dialect: str, expected: str, forbidden: str
    ):
        query = _get_select_deployments_to_schedule_query(
            db,
            deployment_batch_size=100,
            min_runs=3,
            min_scheduled_time=datetime.timedelta(hours=1),
        )
        compiled = str(query.compile(dialect=sa.dialects.registry.load(dialect)()))

        assert expected in compiled
        assert forbidden not in compiled


class TestConcurrentDeploymentMutationDuringScheduling:
    """Regression tests for PrefectHQ/prefect#17538.

    When a deployment or its schedule changes between the scheduler's read
    session and its insert transaction, stale runs generated from the old
    deployment/schedule state must not be inserted.
    """

    @staticmethod
    def _intercept_before_insert(
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
        mutate: Callable[[AsyncSession], Awaitable[None]],
        *,
        on_insert_call: int = 1,
    ) -> Callable[[], bool]:
        original_session_context = db.session_context
        insert_calls = 0
        mutated = False

        @asynccontextmanager
        async def session_context_with_interleaved_edit(*args, **kwargs):
            nonlocal insert_calls, mutated
            if kwargs.get("begin_transaction"):
                insert_calls += 1
                if insert_calls == on_insert_call and not mutated:
                    mutated = True
                    async with original_session_context(
                        begin_transaction=True
                    ) as edit_session:
                        await mutate(edit_session)
            async with original_session_context(*args, **kwargs) as ctx_session:
                yield ctx_session

        monkeypatch.setattr(
            db, "session_context", session_context_with_interleaved_edit
        )
        return lambda: mutated

    @pytest.mark.parametrize(
        "run_scheduler",
        [schedule_deployments, schedule_recent_deployments],
        ids=["main-scheduler", "recent-deployments-scheduler"],
    )
    async def test_redeploy_replacing_schedule_does_not_insert_stale_runs(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
        run_scheduler: Callable[[], Awaitable[None]],
    ):
        def deployment_at(minute: int) -> schemas.core.Deployment:
            return schemas.core.Deployment(
                name="rescheduled",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron=f"{minute} * * * *", timezone="UTC"
                        )
                    )
                ],
            )

        await models.deployments.create_deployment(
            session=session, deployment=deployment_at(30)
        )
        await session.commit()

        async def redeploy(edit_session: AsyncSession) -> None:
            await models.deployments.create_deployment(
                session=edit_session, deployment=deployment_at(5)
            )

        with monkeypatch.context() as patch:
            intercepted = self._intercept_before_insert(db, patch, redeploy)
            await run_scheduler()
        assert intercepted()

        await run_scheduler()

        runs = await models.flow_runs.read_flow_runs(session)
        assert runs
        assert {run.expected_start_time.minute for run in runs} == {5}

    async def test_redeploy_with_identical_frequent_cron_does_not_create_duplicates(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        def every_minute_deployment() -> schemas.core.Deployment:
            return schemas.core.Deployment(
                name="every-minute",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="* * * * *", timezone="UTC"
                        )
                    )
                ],
            )

        await models.deployments.create_deployment(
            session=session, deployment=every_minute_deployment()
        )
        await session.commit()

        async def redeploy(edit_session: AsyncSession) -> None:
            await models.deployments.create_deployment(
                session=edit_session, deployment=every_minute_deployment()
            )

        with monkeypatch.context() as patch:
            intercepted = self._intercept_before_insert(db, patch, redeploy)
            await schedule_deployments()
        assert intercepted()

        await schedule_deployments()

        runs = await models.flow_runs.read_flow_runs(session)
        assert runs
        scheduled_times = [run.expected_start_time for run in runs]
        assert len(scheduled_times) == len(set(scheduled_times))

    async def test_in_place_schedule_update_skips_stale_runs(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="in-place-schedule-edit",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="30 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        await session.commit()
        assert deployment is not None
        schedule_id = deployment.schedules[0].id

        async def update_schedule(edit_session: AsyncSession) -> None:
            await models.deployments.update_deployment_schedule(
                session=edit_session,
                deployment_id=deployment.id,
                deployment_schedule_id=schedule_id,
                schedule=schemas.actions.DeploymentScheduleUpdate(
                    schedule=schemas.schedules.CronSchedule(
                        cron="5 * * * *", timezone="UTC"
                    )
                ),
            )
            await models.deployments._delete_scheduled_runs(
                session=edit_session,
                deployment_id=deployment.id,
                auto_scheduled_only=True,
                future_only=True,
            )

        with monkeypatch.context() as patch:
            intercepted = self._intercept_before_insert(db, patch, update_schedule)
            await schedule_deployments()
        assert intercepted()

        await schedule_deployments()

        runs = await models.flow_runs.read_flow_runs(session)
        assert runs
        assert {run.expected_start_time.minute for run in runs} == {5}

    async def test_paused_deployment_and_deactivated_schedule_skip_stale_runs(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployment_to_pause = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="will-pause",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="10 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        deployment_to_deactivate = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="will-deactivate",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="20 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        untouched_deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="untouched",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="45 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        await session.commit()
        assert deployment_to_pause is not None
        assert deployment_to_deactivate is not None
        assert untouched_deployment is not None
        schedule_to_deactivate = deployment_to_deactivate.schedules[0].id

        async def mutate_two(edit_session: AsyncSession) -> None:
            await models.deployments.update_deployment(
                session=edit_session,
                deployment_id=deployment_to_pause.id,
                deployment=schemas.actions.DeploymentUpdate(paused=True),
            )
            await models.deployments.update_deployment_schedule(
                session=edit_session,
                deployment_id=deployment_to_deactivate.id,
                deployment_schedule_id=schedule_to_deactivate,
                schedule=schemas.actions.DeploymentScheduleUpdate(active=False),
            )

        with monkeypatch.context() as patch:
            intercepted = self._intercept_before_insert(db, patch, mutate_two)
            await schedule_deployments()
        assert intercepted()

        runs = await models.flow_runs.read_flow_runs(session)
        assert runs
        assert {run.deployment_id for run in runs} == {untouched_deployment.id}

    async def test_deployment_parameter_update_skips_stale_runs(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="param-update",
                flow_id=flow.id,
                parameters={"env": "old"},
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="15 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        await session.commit()
        assert deployment is not None

        async def update_params(edit_session: AsyncSession) -> None:
            await models.deployments.update_deployment(
                session=edit_session,
                deployment_id=deployment.id,
                deployment=schemas.actions.DeploymentUpdate(parameters={"env": "new"}),
            )

        with monkeypatch.context() as patch:
            intercepted = self._intercept_before_insert(db, patch, update_params)
            await schedule_deployments()
        assert intercepted()

        await schedule_deployments()

        runs = await models.flow_runs.read_flow_runs(session)
        assert runs
        assert all(run.parameters == {"env": "new"} for run in runs)

    async def test_deleted_schedule_and_deleted_deployment_skip_stale_runs(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        dep_delete_schedule = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="delete-schedule",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="12 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        dep_delete_self = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="delete-deployment",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="24 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        await session.commit()
        assert dep_delete_schedule is not None
        assert dep_delete_self is not None
        schedule_id = dep_delete_schedule.schedules[0].id

        async def delete_both(edit_session: AsyncSession) -> None:
            await models.deployments.delete_deployment_schedule(
                session=edit_session,
                deployment_id=dep_delete_schedule.id,
                deployment_schedule_id=schedule_id,
            )
            await models.deployments.delete_deployment(
                session=edit_session,
                deployment_id=dep_delete_self.id,
            )

        with monkeypatch.context() as patch:
            intercepted = self._intercept_before_insert(db, patch, delete_both)
            await schedule_deployments()
        assert intercepted()

        runs = await models.flow_runs.read_flow_runs(session)
        assert runs == []

    async def test_mutation_between_insert_batches_skips_remaining_stale_batches(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        def deployment_at(minute: int) -> schemas.core.Deployment:
            return schemas.core.Deployment(
                name="multi-batch",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron=f"{minute} * * * *", timezone="UTC"
                        )
                    )
                ],
            )

        await models.deployments.create_deployment(
            session=session, deployment=deployment_at(30)
        )
        await session.commit()

        async def redeploy(edit_session: AsyncSession) -> None:
            await models.deployments.create_deployment(
                session=edit_session, deployment=deployment_at(5)
            )

        with temporary_settings(
            {
                PREFECT_API_SERVICES_SCHEDULER_MIN_RUNS: 6,
                PREFECT_API_SERVICES_SCHEDULER_INSERT_BATCH_SIZE: 2,
            }
        ):
            with monkeypatch.context() as patch:
                intercepted = self._intercept_before_insert(
                    db, patch, redeploy, on_insert_call=2
                )
                await schedule_deployments()
            assert intercepted()

            await schedule_deployments()

        runs = await models.flow_runs.read_flow_runs(session)
        assert runs
        assert {run.expected_start_time.minute for run in runs} == {5}

    async def test_snapshot_validation_batches_ids_across_query_parameter_limit(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployments = []
        for idx, minute in enumerate((10, 20, 30)):
            dep = await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name=f"chunked-{idx}",
                    flow_id=flow.id,
                    schedules=[
                        schemas.core.DeploymentSchedule(
                            schedule=schemas.schedules.CronSchedule(
                                cron=f"{minute} * * * *", timezone="UTC"
                            )
                        )
                    ],
                ),
            )
            assert dep is not None
            deployments.append(dep)
        await session.commit()

        async def pause_middle(edit_session: AsyncSession) -> None:
            await models.deployments.update_deployment(
                session=edit_session,
                deployment_id=deployments[1].id,
                deployment=schemas.actions.DeploymentUpdate(paused=True),
            )

        monkeypatch.setattr(
            "prefect.server.services.scheduler.get_max_query_parameters",
            lambda: 2,
        )
        with monkeypatch.context() as patch:
            intercepted = self._intercept_before_insert(db, patch, pause_middle)
            await schedule_deployments()
        assert intercepted()

        runs = await models.flow_runs.read_flow_runs(session)
        assert {run.deployment_id for run in runs} == {
            deployments[0].id,
            deployments[2].id,
        }

    @pytest.mark.parametrize(
        "dialect, expect_locks",
        [
            ("postgresql", True),
            ("sqlite", False),
        ],
    )
    def test_snapshot_and_parent_lock_queries_compile_expected_clauses(
        self, db: PrefectDBInterface, dialect: str, expect_locks: bool
    ):
        sa_dialect = sa.dialects.registry.load(dialect)()
        snapshot_sql = str(
            _get_current_schedule_snapshots_query(db, [uuid4()]).compile(
                dialect=sa_dialect
            )
        )
        parent_sql = str(
            _get_parent_lock_query(db.Flow.id, [uuid4()]).compile(dialect=sa_dialect)
        )

        assert "FROM deployment JOIN deployment_schedule" in snapshot_sql
        assert "ORDER BY deployment.id, deployment_schedule.id" in snapshot_sql
        assert ("FOR SHARE" in snapshot_sql) is expect_locks

        assert "ORDER BY flow.id" in parent_sql
        assert ("FOR KEY SHARE" in parent_sql) is expect_locks

    @pytest.mark.postgres_only(reason="Row-level locking is PostgreSQL-only")
    async def test_postgres_concurrent_deployment_delete_has_no_deadlock_or_orphans(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="pg-delete-race",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="15 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        await session.commit()
        assert deployment is not None

        # Seed existing runs so the deletion path removes runs with matching
        # idempotency keys while racing the scheduler.
        await schedule_deployments()

        original_insert = models.deployments._insert_scheduled_flow_runs
        insert_started = asyncio.Event()
        allow_insert = asyncio.Event()

        async def paused_insert(*, session, runs):
            insert_started.set()
            await allow_insert.wait()
            return await original_insert(session=session, runs=runs)

        monkeypatch.setattr(
            models.deployments, "_insert_scheduled_flow_runs", paused_insert
        )
        # Use schedule_recent_deployments so the deployment is re-scheduled
        # even though it already has future runs with the same idempotency keys.
        sched_task = asyncio.create_task(schedule_recent_deployments())
        await asyncio.wait_for(insert_started.wait(), timeout=5.0)

        async def run_delete() -> bool:
            async with db.session_context(begin_transaction=True) as del_session:
                return await models.deployments.delete_deployment(
                    session=del_session, deployment_id=deployment.id
                )

        delete_task = asyncio.create_task(run_delete())
        # Deletion must wait for the scheduler's FOR SHARE lock on deployment.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(delete_task), timeout=0.3)

        allow_insert.set()
        await asyncio.wait_for(sched_task, timeout=5.0)
        assert await asyncio.wait_for(delete_task, timeout=5.0) is True

        async with db.session_context() as verify_session:
            remaining = await models.flow_runs.read_flow_runs(verify_session)
            assert remaining == []

    @pytest.mark.postgres_only(reason="Row-level locking is PostgreSQL-only")
    async def test_postgres_concurrent_flow_delete_does_not_deadlock(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="pg-flow-delete-race",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="25 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        await session.commit()
        assert deployment is not None

        original_insert = models.deployments._insert_scheduled_flow_runs
        insert_started = asyncio.Event()
        allow_insert = asyncio.Event()

        async def paused_insert(*, session, runs):
            insert_started.set()
            await allow_insert.wait()
            return await original_insert(session=session, runs=runs)

        monkeypatch.setattr(
            models.deployments, "_insert_scheduled_flow_runs", paused_insert
        )
        sched_task = asyncio.create_task(schedule_deployments())
        await asyncio.wait_for(insert_started.wait(), timeout=5.0)

        async def delete_flow() -> bool:
            async with db.session_context(begin_transaction=True) as del_session:
                return await models.flows.delete_flow(
                    session=del_session, flow_id=flow.id
                )

        delete_task = asyncio.create_task(delete_flow())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(delete_task), timeout=0.3)

        allow_insert.set()
        await asyncio.wait_for(sched_task, timeout=5.0)
        assert await asyncio.wait_for(delete_task, timeout=5.0) is True

        async with db.session_context() as verify_session:
            remaining = await models.flow_runs.read_flow_runs(verify_session)
            assert remaining == []

    @pytest.mark.postgres_only(reason="Row-level locking is PostgreSQL-only")
    async def test_postgres_concurrent_bulk_flow_delete_does_not_deadlock(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="pg-bulk-flow-delete-race",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron="35 * * * *", timezone="UTC"
                        )
                    )
                ],
            ),
        )
        await session.commit()
        assert deployment is not None

        original_lock_parents = scheduler_module._lock_referenced_parent_rows
        parent_locked = asyncio.Event()
        allow_deployment_lock = asyncio.Event()

        async def pause_after_parent_locks(**kwargs):
            await original_lock_parents(**kwargs)
            parent_locked.set()
            await allow_deployment_lock.wait()

        monkeypatch.setattr(
            scheduler_module, "_lock_referenced_parent_rows", pause_after_parent_locks
        )
        sched_task = asyncio.create_task(schedule_deployments())
        await asyncio.wait_for(parent_locked.wait(), timeout=5.0)

        async def bulk_delete() -> list[UUID]:
            async with db.session_context(begin_transaction=True) as del_session:
                return await models.flows.delete_flows(
                    session=del_session, flow_ids=[flow.id]
                )

        delete_task = asyncio.create_task(bulk_delete())
        # Bulk flow delete must wait for the scheduler's FOR KEY SHARE lock on
        # flow before deleting deployments, preventing a flow/deployment cycle.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(delete_task), timeout=0.3)

        allow_deployment_lock.set()
        await asyncio.wait_for(sched_task, timeout=5.0)
        assert await asyncio.wait_for(delete_task, timeout=5.0) == [flow.id]

        async with db.session_context() as verify_session:
            remaining = await models.flow_runs.read_flow_runs(verify_session)
            assert remaining == []

    @pytest.mark.postgres_only(reason="Row-level locking is PostgreSQL-only")
    async def test_postgres_scheduler_waits_for_uncommitted_redeploy_and_skips_stale(
        self,
        flow: schemas.core.Flow,
        session: AsyncSession,
        db: PrefectDBInterface,
        monkeypatch: pytest.MonkeyPatch,
    ):
        def deployment_at(minute: int) -> schemas.core.Deployment:
            return schemas.core.Deployment(
                name="pg-redeploy-wait",
                flow_id=flow.id,
                schedules=[
                    schemas.core.DeploymentSchedule(
                        schedule=schemas.schedules.CronSchedule(
                            cron=f"{minute} * * * *", timezone="UTC"
                        )
                    )
                ],
            )

        await models.deployments.create_deployment(
            session=session, deployment=deployment_at(30)
        )
        await session.commit()

        edit_ready = asyncio.Event()
        release_edit = asyncio.Event()

        async def hold_uncommitted_redeploy() -> None:
            async with db.session_context(begin_transaction=True) as edit_session:
                await models.deployments.create_deployment(
                    session=edit_session, deployment=deployment_at(5)
                )
                edit_ready.set()
                await release_edit.wait()

        original_session_context = db.session_context
        redeploy_task: asyncio.Task[None] | None = None

        @asynccontextmanager
        async def start_redeploy_before_insert(*args, **kwargs):
            nonlocal redeploy_task
            if kwargs.get("begin_transaction") and redeploy_task is None:
                redeploy_task = asyncio.create_task(hold_uncommitted_redeploy())
                await asyncio.wait_for(edit_ready.wait(), timeout=5.0)
            async with original_session_context(*args, **kwargs) as ctx_session:
                yield ctx_session

        with monkeypatch.context() as patch:
            patch.setattr(db, "session_context", start_redeploy_before_insert)
            sched_task = asyncio.create_task(schedule_deployments())
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(sched_task), timeout=0.3)

            release_edit.set()
            assert redeploy_task is not None
            await asyncio.wait_for(redeploy_task, timeout=5.0)
            await asyncio.wait_for(sched_task, timeout=5.0)

        await schedule_deployments()
        async with db.session_context() as verify_session:
            runs = await models.flow_runs.read_flow_runs(verify_session)
            assert runs
            assert {run.expected_start_time.minute for run in runs} == {5}
