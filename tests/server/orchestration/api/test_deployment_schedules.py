from datetime import timedelta
from typing import Any, Callable, Optional
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import status
from httpx2 import AsyncClient

from prefect.server import models, schemas
from prefect.server.database import PrefectDBInterface, orm_models
from prefect.types._datetime import now
from tests.server import AsyncSessionGetter

pytestmark = pytest.mark.clear_db


@pytest.fixture
def schedules_url():
    def _url_builder(deployment_id: UUID, schedule_id: Optional[UUID] = None):
        base = f"/deployments/{deployment_id}/schedules"
        if schedule_id:
            return base + f"/{schedule_id}"
        else:
            return base

    return _url_builder


@pytest.fixture
async def deployment_with_schedules(
    get_server_session: AsyncSessionGetter,
    deployment,
):
    async with get_server_session() as session:
        await models.deployments.create_deployment_schedules(
            session=session,
            deployment_id=deployment.id,
            schedules=[
                schemas.actions.DeploymentScheduleCreate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=timedelta(days=1)
                    ),
                ),
                schemas.actions.DeploymentScheduleCreate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=timedelta(days=2)
                    ),
                ),
            ],
        )

        deployment = await models.deployments.read_deployment(
            session=session, deployment_id=deployment.id
        )
        assert deployment

        await session.commit()

    return deployment


@pytest.fixture()
async def scheduled_flow_runs(
    deployment,
    get_server_session: AsyncSessionGetter,
):
    async with get_server_session() as session:
        scheduled_runs = []
        for _ in range(3):
            flow_run = await models.flow_runs.create_flow_run(
                session=session,
                flow_run=schemas.core.FlowRun(
                    auto_scheduled=True,
                    flow_id=deployment.flow_id,
                    deployment_id=deployment.id,
                    flow_version="0.1",
                    state=schemas.states.State(
                        type=schemas.states.StateType.SCHEDULED,
                        timestamp=now("UTC"),
                        state_details={
                            "scheduled_time": now("UTC") + timedelta(minutes=1)
                        },
                    ),
                ),
            )
            scheduled_runs.append(flow_run)

        await session.commit()

    return scheduled_runs


class TestCreateDeploymentSchedules:
    async def test_can_create_schedules_for_deployment(
        self,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        schedules_url: Callable[..., str],
        deployment,
    ):
        async with get_server_session() as session:
            await models.deployments.delete_schedules_for_deployment(
                session=session, deployment_id=deployment.id
            )
            await session.commit()

        url = schedules_url(deployment.id)

        response = await client.post(
            url,
            json=[
                schemas.actions.DeploymentScheduleCreate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=timedelta(days=1)
                    ),
                    slug="test-schedule-1",
                ).model_dump(mode="json"),
                schemas.actions.DeploymentScheduleCreate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=timedelta(days=2)
                    ),
                    slug="test-schedule-2",
                ).model_dump(mode="json"),
            ],
        )

        assert response.status_code == status.HTTP_201_CREATED

        created = [schemas.core.DeploymentSchedule(**s) for s in response.json()]

        schedules = await models.deployments.read_deployment_schedules(
            session=session, deployment_id=deployment.id
        )
        assert len(created) == 2
        assert {s.id for s in schedules} == {s.id for s in created}

        # asserting on base response for the purposes of isolating server changes from client
        schedule_slugs = {ds["slug"] for ds in response.json()}
        assert schedule_slugs == {"test-schedule-1", "test-schedule-2"}

    async def test_schedule_slug_must_be_unique_within_deployment(
        self,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        schedules_url: Callable[..., str],
        deployment,
    ):
        async with get_server_session() as session:
            await models.deployments.delete_schedules_for_deployment(
                session=session, deployment_id=deployment.id
            )
            await session.commit()

        url = schedules_url(deployment.id)

        response = await client.post(
            url,
            json=[
                schemas.actions.DeploymentScheduleCreate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=timedelta(days=1)
                    ),
                    slug="test-schedule-1",
                ).model_dump(mode="json"),
                schemas.actions.DeploymentScheduleCreate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=timedelta(days=2)
                    ),
                    slug="test-schedule-1",
                ).model_dump(mode="json"),
            ],
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert (
            response.json()["detail"]
            == "Schedule slugs must be unique within a deployment."
        )

    async def test_create_hydrates_parameters(
        self,
        client: AsyncClient,
        schedules_url: Callable[..., str],
        deployment: orm_models.Deployment,
    ):
        # The UI sends parameters edited in JSON mode in their dehydrated form
        response = await client.post(
            schedules_url(deployment.id),
            json=[
                {
                    "schedule": {"interval": 3600},
                    "parameters": {
                        "tables_to_fetch": {
                            "__prefect_kind": "json",
                            "value": '[{"prop": "value", "some_arr": []}]',
                        }
                    },
                }
            ],
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()[0]["parameters"] == {
            "tables_to_fetch": [{"prop": "value", "some_arr": []}]
        }

    async def test_404_non_existent_deployment(
        self,
        client: AsyncClient,
        schedules_url: Callable[..., str],
    ):
        url = schedules_url(uuid4())

        response = await client.post(
            url,
            json=[
                schemas.actions.DeploymentScheduleCreate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=timedelta(days=1)
                    ),
                ).model_dump(mode="json"),
                schemas.actions.DeploymentScheduleCreate(
                    schedule=schemas.schedules.IntervalSchedule(
                        interval=timedelta(days=2)
                    ),
                ).model_dump(mode="json"),
            ],
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert b"Deployment" in response.content


class TestReadDeploymentSchedules:
    async def test_can_read_schedules_for_deployment(
        self,
        client: AsyncClient,
        deployment_with_schedules,
        schedules_url: Callable[..., str],
        get_server_session: AsyncSessionGetter,
    ):
        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment_with_schedules.id,
            )

        url = schedules_url(deployment_with_schedules.id)
        response = await client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert [
            schemas.core.DeploymentSchedule(**schedule) for schedule in response.json()
        ] == schedules

    async def test_404_non_existent_deployment(
        self,
        client: AsyncClient,
        schedules_url: Callable[..., str],
    ):
        url = schedules_url(uuid4())
        response = await client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert b"Deployment" in response.content


class TestUpdateDeploymentSchedule:
    @pytest.fixture
    async def schedule_to_update(
        self,
        get_server_session: AsyncSessionGetter,
        deployment_with_schedules,
    ):
        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment_with_schedules.id,
            )
        return schedules[0]

    async def test_can_update_schedules_for_deployment(
        self,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        deployment_with_schedules,
        schedules_url: Callable[..., str],
        schedule_to_update: schemas.core.DeploymentSchedule,
    ):
        assert schedule_to_update.active is True

        url = schedules_url(
            deployment_with_schedules.id, schedule_id=schedule_to_update.id
        )
        response = await client.patch(
            url,
            json=schemas.actions.DeploymentScheduleUpdate(
                active=False, slug="new-slug"
            ).model_dump(exclude_unset=True),
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT

        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment_with_schedules.id,
            )

        the_schedule = next(
            schedule for schedule in schedules if schedule.id == schedule_to_update.id
        )

        assert the_schedule.active is False
        assert the_schedule.slug == "new-slug"

    async def test_update_to_duplicate_slug_returns_409(
        self,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        deployment,
        schedules_url: Callable[..., str],
    ):
        async with get_server_session() as session:
            await models.deployments.delete_schedules_for_deployment(
                session=session, deployment_id=deployment.id
            )
            schedules = await models.deployments.create_deployment_schedules(
                session=session,
                deployment_id=deployment.id,
                schedules=[
                    schemas.actions.DeploymentScheduleCreate(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=timedelta(days=1)
                        ),
                        slug="test-schedule-1",
                    ),
                    schemas.actions.DeploymentScheduleCreate(
                        schedule=schemas.schedules.IntervalSchedule(
                            interval=timedelta(days=2)
                        ),
                        slug="test-schedule-2",
                    ),
                ],
            )
            await session.commit()

        schedule_to_rename = next(s for s in schedules if s.slug == "test-schedule-2")
        response = await client.patch(
            schedules_url(deployment.id, schedule_id=schedule_to_rename.id),
            json={"slug": "test-schedule-1"},
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert (
            response.json()["detail"]
            == "Schedule slugs must be unique within a deployment."
        )

    @pytest.mark.parametrize(
        "update",
        [
            {"active": False},
            {"schedule": {"interval": 3600}},
            {"slug": "new-slug"},
            {"max_scheduled_runs": 5},
            {},
        ],
        ids=["active", "schedule", "slug", "max_scheduled_runs", "empty"],
    )
    async def test_update_keeps_parameters_it_does_not_set(
        self,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        deployment_with_schedules,
        schedules_url: Callable[..., str],
        schedule_to_update: schemas.core.DeploymentSchedule,
        update: dict,
    ):
        async with get_server_session() as session:
            await models.deployments.update_deployment_schedule(
                session=session,
                deployment_id=deployment_with_schedules.id,
                deployment_schedule_id=schedule_to_update.id,
                schedule=schemas.actions.DeploymentScheduleUpdate(
                    parameters={"foo": "bar"}
                ),
            )
            await session.commit()

        url = schedules_url(
            deployment_with_schedules.id, schedule_id=schedule_to_update.id
        )
        response = await client.patch(url, json=update)

        assert response.status_code == status.HTTP_204_NO_CONTENT

        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment_with_schedules.id,
            )

        the_schedule = next(
            schedule for schedule in schedules if schedule.id == schedule_to_update.id
        )

        assert the_schedule.parameters == {"foo": "bar"}

    async def test_update_hydrates_parameters(
        self,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        deployment_with_schedules: orm_models.Deployment,
        schedules_url: Callable[..., str],
        schedule_to_update: schemas.core.DeploymentSchedule,
    ):
        url = schedules_url(
            deployment_with_schedules.id, schedule_id=schedule_to_update.id
        )
        response = await client.patch(
            url,
            json={
                "parameters": {
                    "tables_to_fetch": {
                        "__prefect_kind": "json",
                        "value": '[{"prop": "value", "some_arr": []}]',
                    }
                }
            },
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT

        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment_with_schedules.id,
            )

        the_schedule = next(
            schedule for schedule in schedules if schedule.id == schedule_to_update.id
        )

        assert the_schedule.parameters == {
            "tables_to_fetch": [{"prop": "value", "some_arr": []}]
        }

    @pytest.mark.parametrize(
        "parameters, error",
        [
            (
                {"x": {"__prefect_kind": "json", "value": '{"invalid": json}'}},
                "Invalid JSON: Expecting value:",
            ),
            (
                {"__prefect_kind": "json", "value": "[1, 2]"},
                "Parameters must be a JSON object",
            ),
            (
                {"x": {"__prefect_kind": []}},
                "Invalid __prefect_kind: expected a string, got list",
            ),
        ],
        ids=["invalid-json", "not-an-object", "list-kind"],
    )
    async def test_update_with_parameters_that_fail_to_hydrate(
        self,
        client: AsyncClient,
        deployment_with_schedules: orm_models.Deployment,
        schedules_url: Callable[..., str],
        schedule_to_update: schemas.core.DeploymentSchedule,
        parameters: dict[str, Any],
        error: str,
    ):
        url = schedules_url(
            deployment_with_schedules.id, schedule_id=schedule_to_update.id
        )
        response = await client.patch(url, json={"parameters": parameters})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            f"Error hydrating schedule parameters: {error}" in response.json()["detail"]
        )

    async def test_404_non_existent_deployment(
        self,
        client: AsyncClient,
        schedules_url: Callable[..., str],
        schedule_to_update: schemas.core.DeploymentSchedule,
    ):
        assert schedule_to_update.active is True

        url = schedules_url(uuid4(), schedule_id=schedule_to_update.id)
        response = await client.patch(
            url,
            json=schemas.actions.DeploymentScheduleUpdate(active=False).model_dump(
                exclude_unset=True
            ),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert b"Deployment" in response.content

    async def test_404_non_existent_schedule(
        self,
        deployment,
        client: AsyncClient,
        schedules_url: Callable[..., str],
    ):
        url = schedules_url(deployment.id, schedule_id=uuid4())
        response = await client.patch(
            url,
            json=schemas.actions.DeploymentScheduleUpdate(active=False).model_dump(
                exclude_unset=True
            ),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert b"Schedule" in response.content

    async def test_updating_schedule_removes_scheduled_runs(
        self,
        db: PrefectDBInterface,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        deployment_with_schedules,
        schedules_url: Callable[..., str],
        schedule_to_update: schemas.core.DeploymentSchedule,
        scheduled_flow_runs,
    ):
        assert schedule_to_update.active is True

        url = schedules_url(
            deployment_with_schedules.id, schedule_id=schedule_to_update.id
        )
        response = await client.patch(
            url,
            json=schemas.actions.DeploymentScheduleUpdate(active=False).model_dump(
                exclude_unset=True
            ),
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT

        async with get_server_session() as session:
            result = await session.execute(
                sa.select(db.FlowRun).where(
                    db.FlowRun.deployment_id == deployment_with_schedules.id,
                    db.FlowRun.auto_scheduled.is_(True),
                )
            )
            flow_runs = result.scalars().all()

        # Deleting the schedule should remove all scheduled runs
        assert len(flow_runs) == 0


class TestLegacyInvalidRRuleTimezone:
    @pytest.fixture
    def legacy_timezone(self) -> str:
        return "UTC+2"

    @pytest.fixture
    async def legacy_schedule(
        self,
        db: PrefectDBInterface,
        get_server_session: AsyncSessionGetter,
        deployment,
        legacy_timezone: str,
    ) -> UUID:
        # Stored before RRule timezones were validated on write, with the
        # `DTSTART` that writes add (#21362).
        async with get_server_session() as session:
            await models.deployments.delete_schedules_for_deployment(
                session=session, deployment_id=deployment.id
            )
            schedule = db.DeploymentSchedule(
                deployment_id=deployment.id,
                schedule=schemas.schedules.RRuleSchedule(
                    rrule="DTSTART:20200101T000000\nRRULE:FREQ=DAILY",
                    timezone=legacy_timezone,
                ),
                active=False,
            )
            session.add(schedule)
            await session.commit()
            return schedule.id

    async def test_legacy_schedule_stays_readable(
        self,
        client: AsyncClient,
        schedules_url: Callable[..., str],
        deployment,
        legacy_schedule: UUID,
    ):
        response = await client.get(f"/deployments/{deployment.id}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["schedules"][0]["schedule"]["timezone"] == "UTC+2"

        response = await client.get(schedules_url(deployment.id))
        assert response.status_code == status.HTTP_200_OK
        assert [s["id"] for s in response.json()] == [str(legacy_schedule)]

    async def test_legacy_schedule_can_be_repaired(
        self,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        schedules_url: Callable[..., str],
        deployment,
        legacy_schedule: UUID,
    ):
        url = schedules_url(deployment.id, schedule_id=legacy_schedule)
        response = await client.patch(
            url,
            json={"schedule": {"rrule": "FREQ=DAILY", "timezone": "UTC+2"}},
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        response = await client.patch(
            url,
            json={"schedule": {"rrule": "FREQ=DAILY", "timezone": "Etc/GMT-2"}},
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT

        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session, deployment_id=deployment.id
            )
        assert [s.schedule.timezone for s in schedules] == ["Etc/GMT-2"]

    @pytest.mark.parametrize(
        "legacy_timezone",
        # the second is too long to be a file name
        ["UTC+2", "UTC" + "x" * 300],
        ids=["UTC+2", "long"],
    )
    async def test_legacy_schedule_can_be_replaced_by_upsert(
        self,
        client: AsyncClient,
        deployment: orm_models.Deployment,
        legacy_schedule: UUID,
    ):
        response = await client.post(
            "/deployments/",
            json={
                "name": deployment.name,
                "flow_id": str(deployment.flow_id),
                "schedules": [{"schedule": {"cron": "0 9 * * *"}}],
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.text
        assert [
            (s["schedule"]["cron"], s["active"]) for s in response.json()["schedules"]
        ] == [("0 9 * * *", True)]

    @pytest.mark.parametrize(
        "legacy_timezone",
        # the second is too long to be a file name
        ["UTC+2", "UTC" + "x" * 300],
        ids=["UTC+2", "long"],
    )
    async def test_legacy_schedule_can_be_replaced_by_update(
        self,
        client: AsyncClient,
        deployment: orm_models.Deployment,
        legacy_schedule: UUID,
    ):
        response = await client.patch(
            f"/deployments/{deployment.id}",
            json={"schedules": [{"schedule": {"cron": "0 9 * * *"}}]},
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

        response = await client.get(f"/deployments/{deployment.id}")
        assert [
            (s["schedule"]["cron"], s["active"]) for s in response.json()["schedules"]
        ] == [("0 9 * * *", True)]


class TestStoredZeroIntervalRRule:
    @pytest.fixture
    async def zero_interval_schedule(
        self,
        db: PrefectDBInterface,
        get_server_session: AsyncSessionGetter,
        deployment,
    ) -> UUID:
        # Writes keep an explicit `DTSTART`, so this rule is accepted and stored
        async with get_server_session() as session:
            await models.deployments.delete_schedules_for_deployment(
                session=session, deployment_id=deployment.id
            )
            schedule = db.DeploymentSchedule(
                deployment_id=deployment.id,
                schedule=schemas.schedules.RRuleSchedule(
                    rrule="DTSTART:20261110T080000\nRRULE:FREQ=MINUTELY;INTERVAL=0"
                ),
                active=False,
            )
            session.add(schedule)
            await session.commit()
            return schedule.id

    async def test_zero_interval_schedule_can_be_replaced_by_upsert(
        self,
        client: AsyncClient,
        deployment: orm_models.Deployment,
        zero_interval_schedule: UUID,
    ):
        response = await client.post(
            "/deployments/",
            json={
                "name": deployment.name,
                "flow_id": str(deployment.flow_id),
                "schedules": [{"schedule": {"cron": "0 9 * * *"}}],
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.text
        assert [
            (s["schedule"]["cron"], s["active"]) for s in response.json()["schedules"]
        ] == [("0 9 * * *", True)]

    async def test_zero_interval_schedule_can_be_replaced_by_update(
        self,
        client: AsyncClient,
        deployment: orm_models.Deployment,
        zero_interval_schedule: UUID,
    ):
        response = await client.patch(
            f"/deployments/{deployment.id}",
            json={"schedules": [{"schedule": {"cron": "0 9 * * *"}}]},
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

        response = await client.get(f"/deployments/{deployment.id}")
        assert [
            (s["schedule"]["cron"], s["active"]) for s in response.json()["schedules"]
        ] == [("0 9 * * *", True)]


class TestDeleteDeploymentSchedule:
    @pytest.fixture
    async def schedule_to_delete(
        self,
        get_server_session: AsyncSessionGetter,
        deployment_with_schedules,
    ):
        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment_with_schedules.id,
            )
        return schedules[0]

    async def test_can_delete_schedule(
        self,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        deployment_with_schedules,
        schedules_url: Callable[..., str],
        schedule_to_delete: schemas.core.DeploymentSchedule,
    ):
        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment_with_schedules.id,
            )

        assert schedule_to_delete.id in [schedule.id for schedule in schedules]

        url = schedules_url(
            deployment_with_schedules.id, schedule_id=schedule_to_delete.id
        )
        response = await client.delete(url)

        assert response.status_code == status.HTTP_204_NO_CONTENT

        async with get_server_session() as session:
            schedules = await models.deployments.read_deployment_schedules(
                session=session,
                deployment_id=deployment_with_schedules.id,
            )

        assert schedule_to_delete.id not in [schedule.id for schedule in schedules]

    async def test_404_non_existent_deployment(
        self,
        client: AsyncClient,
        schedules_url: Callable[..., str],
        schedule_to_delete: schemas.core.DeploymentSchedule,
    ):
        url = schedules_url(uuid4(), schedule_id=schedule_to_delete.id)
        response = await client.delete(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert b"Deployment" in response.content

    async def test_404_non_existent_schedule(
        self,
        deployment,
        client: AsyncClient,
        schedules_url: Callable[..., str],
    ):
        url = schedules_url(deployment.id, schedule_id=uuid4())
        response = await client.delete(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert b"Schedule" in response.content

    async def test_deletes_schedule_runs(
        self,
        db: PrefectDBInterface,
        get_server_session: AsyncSessionGetter,
        client: AsyncClient,
        deployment_with_schedules,
        schedules_url: Callable[..., str],
        schedule_to_delete: schemas.core.DeploymentSchedule,
        scheduled_flow_runs,
    ):
        url = schedules_url(
            deployment_with_schedules.id, schedule_id=schedule_to_delete.id
        )
        response = await client.delete(url)
        assert response.status_code == status.HTTP_204_NO_CONTENT

        async with get_server_session() as session:
            result = await session.execute(
                sa.select(db.FlowRun).where(
                    db.FlowRun.deployment_id == deployment_with_schedules.id,
                    db.FlowRun.auto_scheduled.is_(True),
                )
            )
            flow_runs = result.scalars().all()

        # Deleting the schedule should remove all scheduled runs
        assert len(flow_runs) == 0
