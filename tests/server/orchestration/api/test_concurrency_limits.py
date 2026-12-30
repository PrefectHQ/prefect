from datetime import timedelta
from pathlib import Path
from typing import Any, List
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette import status

from prefect.server import schemas
from prefect.server.api.concurrency_limits_v2 import MinimalConcurrencyLimitResponse
from prefect.server.concurrency.lease_storage import get_concurrency_lease_storage
from prefect.server.concurrency.lease_storage.filesystem import (
    ConcurrencyLeaseStorage as FileSystemConcurrencyLeaseStorage,
)
from prefect.server.database import (
    PrefectDBInterface,
    orm_models,
    provide_database_interface,
)
from prefect.server.schemas.actions import ConcurrencyLimitCreate
from prefect.server.services.repossessor import revoke_expired_lease
from prefect.settings import PREFECT_TASK_RUN_TAG_CONCURRENCY_SLOT_WAIT_SECONDS

pytestmark = pytest.mark.clear_db


class TestConcurrencyLimits:
    async def test_creating_concurrency_limits(self, session, client):
        data = ConcurrencyLimitCreate(
            tag="dummytag",
            concurrency_limit=42,
        ).model_dump(mode="json")

        response = await client.post("/concurrency_limits/", json=data)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["id"]

    @pytest.mark.parametrize("tag", ["team/etl", r"team%etl"])
    async def test_creating_concurrency_limit_with_invalid_tag_fails(
        self, client: AsyncClient, tag: str
    ):
        response = await client.post(
            "/concurrency_limits/", json={"tag": tag, "concurrency_limit": 42}
        )
        assert response.status_code == 422, response.text
        assert "String should match pattern" in response.text
        assert response.json()["exception_detail"][0]["loc"] == ["body", "tag"]

    async def test_updating_migrated_concurrency_limit_with_invalid_tag(
        self, db: PrefectDBInterface, session: AsyncSession, client: AsyncClient
    ):
        # The V1 to V2 migration copied tags without validating them
        migrated_limit = db.ConcurrencyLimitV2(name="tag:team/etl", limit=42)
        session.add(migrated_limit)
        await session.commit()

        response = await client.post(
            "/concurrency_limits/", json={"tag": "team/etl", "concurrency_limit": 4242}
        )
        assert response.status_code == status.HTTP_200_OK, response.text
        assert response.json()["id"] == str(migrated_limit.id)

        read_response = await client.get(f"/concurrency_limits/{migrated_limit.id}")
        assert read_response.json()["tag"] == "team/etl"
        assert read_response.json()["concurrency_limit"] == 4242

    async def test_upserting_concurrency_limits(self, session, client):
        insert_data = ConcurrencyLimitCreate(
            tag="upsert tag",
            concurrency_limit=42,
        ).model_dump(mode="json")

        insert_response = await client.post("/concurrency_limits/", json=insert_data)
        assert insert_response.status_code == status.HTTP_201_CREATED  # First create
        assert insert_response.json()["concurrency_limit"] == 42
        first_update = insert_response.json()["updated"]

        upsert_data = ConcurrencyLimitCreate(
            tag="upsert tag",
            concurrency_limit=4242,
        ).model_dump(mode="json")

        upsert_response = await client.post("/concurrency_limits/", json=upsert_data)
        assert upsert_response.status_code == status.HTTP_200_OK  # Update existing
        assert upsert_response.json()["concurrency_limit"] == 4242
        assert first_update < upsert_response.json()["updated"]

    async def test_creating_concurrency_limit_of_zero(self, client: AsyncClient):
        response = await client.post(
            "/concurrency_limits/", json={"tag": "zero", "concurrency_limit": 0}
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["concurrency_limit"] == 0

    async def test_creating_negative_concurrency_limit_is_rejected(
        self, client: AsyncClient
    ):
        response = await client.post(
            "/concurrency_limits/", json={"tag": "negative", "concurrency_limit": -1}
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        read_response = await client.get("/concurrency_limits/tag/negative")
        assert read_response.status_code == status.HTTP_404_NOT_FOUND

    async def test_upserting_negative_concurrency_limit_is_rejected(
        self, client: AsyncClient
    ):
        create_response = await client.post(
            "/concurrency_limits/", json={"tag": "existing", "concurrency_limit": 3}
        )
        assert create_response.status_code == status.HTTP_201_CREATED

        response = await client.post(
            "/concurrency_limits/", json={"tag": "existing", "concurrency_limit": -1}
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        read_response = await client.get("/concurrency_limits/tag/existing")
        assert read_response.json()["concurrency_limit"] == 3

    async def test_reading_concurrency_limits_by_id(self, session, client):
        data = ConcurrencyLimitCreate(
            tag="dummytag",
            concurrency_limit=42,
        ).model_dump(mode="json")

        create_response = await client.post("/concurrency_limits/", json=data)
        cl_id = create_response.json()["id"]

        read_response = await client.get(f"/concurrency_limits/{cl_id}")
        concurrency_limit = schemas.core.ConcurrencyLimit.model_validate(
            read_response.json()
        )
        assert concurrency_limit.tag == "dummytag"
        assert concurrency_limit.concurrency_limit == 42
        assert concurrency_limit.active_slots == []

    async def test_creating_and_reading_concurrency_limits_by_tag(
        self, session, client
    ):
        tag = "anothertag"
        data = ConcurrencyLimitCreate(
            tag=tag,
            concurrency_limit=4242,
        ).model_dump(mode="json")

        create_response = await client.post("/concurrency_limits/", json=data)
        cl_id = create_response.json()["id"]

        read_response = await client.get(f"/concurrency_limits/tag/{tag}")
        concurrency_limit = schemas.core.ConcurrencyLimit.model_validate(
            read_response.json()
        )
        assert str(concurrency_limit.id) == cl_id
        assert concurrency_limit.concurrency_limit == 4242
        assert concurrency_limit.active_slots == []

    async def test_resetting_concurrency_limits_by_tag(self, session, client):
        tag = "that's some tag"
        data = ConcurrencyLimitCreate(
            tag=tag,
            concurrency_limit=4242,
        ).model_dump(mode="json")

        create_response = await client.post("/concurrency_limits/", json=data)
        cl_id = create_response.json()["id"]

        override_response = await client.post(
            f"/concurrency_limits/tag/{tag}/reset",
            json=dict(slot_override=[str(uuid4()) for _ in range(50)]),
        )
        assert override_response.status_code == status.HTTP_200_OK

        pre_reset = await client.get(f"/concurrency_limits/{cl_id}")
        assert len(pre_reset.json()["active_slots"]) == 50

        reset_response = await client.post(f"/concurrency_limits/tag/{tag}/reset")
        assert reset_response.status_code == status.HTTP_200_OK

        post_reset = await client.get(f"/concurrency_limits/{cl_id}")
        assert len(post_reset.json()["active_slots"]) == 0


class TestAcquiringAndReleasing:
    @pytest.fixture
    async def tags_with_limits(
        self,
        client: AsyncClient,
    ) -> List[str]:
        tags = ["tag1", "tag2"]

        for tag in tags:
            await client.post(
                "/concurrency_limits/",
                json=ConcurrencyLimitCreate(
                    tag=tag,
                    concurrency_limit=2,
                ).model_dump(mode="json"),
            )

        return tags

    async def test_acquiring_and_releasing_limits(
        self,
        client: AsyncClient,
        tags_with_limits: List[str],
    ):
        task_run_id = uuid4()
        tags = tags_with_limits + ["does-not-exist"]

        response = await client.post(
            "/concurrency_limits/increment",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK

        for tag in tags_with_limits:
            read_response = await client.get(f"/concurrency_limits/tag/{tag}")
            concurrency_limit = schemas.core.ConcurrencyLimit.model_validate(
                read_response.json()
            )
            assert concurrency_limit.active_slots == [task_run_id]

        response = await client.post(
            "/concurrency_limits/decrement",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK

        # confirm the slots have been released

        for tag in tags_with_limits:
            read_response = await client.get(f"/concurrency_limits/tag/{tag}")
            concurrency_limit = schemas.core.ConcurrencyLimit.model_validate(
                read_response.json()
            )
            assert concurrency_limit.active_slots == []

    async def test_failing_to_acquire_one_slot(
        self,
        client: AsyncClient,
        tags_with_limits: List[str],
    ):
        task_run_id = uuid4()
        tags = tags_with_limits + ["does-not-exist"]

        # Acquire the slots by two random other task runs
        for i in range(2):
            response = await client.post(
                "/concurrency_limits/increment",
                json={"names": tags_with_limits[:1], "task_run_id": str(uuid4())},
            )
            assert response.status_code == status.HTTP_200_OK

        response = await client.post(
            "/concurrency_limits/increment",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_423_LOCKED
        assert "Retry-After" in response.headers
        assert (
            0.0
            <= float(response.headers["Retry-After"])
            <= PREFECT_TASK_RUN_TAG_CONCURRENCY_SLOT_WAIT_SECONDS.value() * 2
        )
        assert (
            "Concurrency limit for the tag1 tag has been reached"
            in response.json()["detail"]
        )

        for tag in tags_with_limits:
            read_response = await client.get(f"/concurrency_limits/tag/{tag}")
            concurrency_limit = schemas.core.ConcurrencyLimit.model_validate(
                read_response.json()
            )
            assert task_run_id not in concurrency_limit.active_slots

        response = await client.post(
            "/concurrency_limits/decrement",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK

        # confirm the slots have been released

        for tag in tags_with_limits:
            read_response = await client.get(f"/concurrency_limits/tag/{tag}")
            concurrency_limit = schemas.core.ConcurrencyLimit.model_validate(
                read_response.json()
            )
            assert task_run_id not in concurrency_limit.active_slots

    @pytest.fixture
    async def tag_with_zero_concurrency(
        self,
        client: AsyncClient,
    ) -> str:
        await client.post(
            "/concurrency_limits/",
            json=ConcurrencyLimitCreate(
                tag="zero",
                concurrency_limit=0,
            ).model_dump(mode="json"),
        )

        return "zero"

    async def test_setting_tag_to_zero_concurrency(
        self,
        client: AsyncClient,
        tags_with_limits: List[str],
        tag_with_zero_concurrency: str,
    ):
        task_run_id = uuid4()
        tags = tags_with_limits + [tag_with_zero_concurrency] + ["does-not-exist"]

        response = await client.post(
            "/concurrency_limits/increment",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_423_LOCKED
        assert "Retry-After" not in response.headers
        assert (
            'The concurrency limit on tag "zero" is 0 and will deadlock if the task '
            "tries to run again." in response.json()["detail"]
        )

        for tag in tags_with_limits + [tag_with_zero_concurrency]:
            read_response = await client.get(f"/concurrency_limits/tag/{tag}")
            concurrency_limit = schemas.core.ConcurrencyLimit.model_validate(
                read_response.json()
            )
            assert concurrency_limit.active_slots == []

        response = await client.post(
            "/concurrency_limits/decrement",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK

        # confirm the slots have been released

        for tag in tags_with_limits + [tag_with_zero_concurrency]:
            read_response = await client.get(f"/concurrency_limits/tag/{tag}")
            concurrency_limit = schemas.core.ConcurrencyLimit.model_validate(
                read_response.json()
            )
            assert concurrency_limit.active_slots == []

    async def test_acquiring_returns_limits(
        self,
        client: AsyncClient,
        tags_with_limits: List[str],
    ):
        task_run_id = uuid4()
        tags = tags_with_limits + ["does-not-exist"]

        response = await client.post(
            "/concurrency_limits/increment",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK

        limits = [
            MinimalConcurrencyLimitResponse.model_validate(limit)
            for limit in response.json()
        ]
        assert len(limits) == 2  # ignores tags that don't exist

    async def test_releasing_returns_limits(
        self,
        client: AsyncClient,
        tags_with_limits: List[str],
    ):
        task_run_id = uuid4()
        tags = tags_with_limits + ["does-not-exist"]

        response = await client.post(
            "/concurrency_limits/increment",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK

        response = await client.post(
            "/concurrency_limits/decrement",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK

        limits = [
            MinimalConcurrencyLimitResponse.model_validate(limit)
            for limit in response.json()
        ]
        assert len(limits) == 2  # ignores tags that don't exist

    async def test_acquiring_returns_empty_list_if_no_limits(
        self,
        client: AsyncClient,
        tags_with_limits: List[str],
    ):
        task_run_id = uuid4()
        tags = ["does-not-exist"]

        response = await client.post(
            "/concurrency_limits/increment",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []

    async def test_releasing_returns_empty_list_if_no_limits(
        self,
        client: AsyncClient,
        tags_with_limits: List[str],
    ):
        task_run_id = uuid4()
        tags = ["does-not-exist"]

        response = await client.post(
            "/concurrency_limits/decrement",
            json={"names": tags, "task_run_id": str(task_run_id)},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []


class TestV1ToV2Adapter:
    """Test the V1 API adapter that routes to V2 system."""

    @pytest.mark.parametrize("active", [True, False])
    async def test_decrement_preserves_v2_limit_active_status(
        self, client: AsyncClient, active: bool
    ):
        create_response = await client.post(
            "/v2/concurrency_limits/",
            json={"name": "tag:active-status", "limit": 1, "active": active},
        )
        assert create_response.status_code == status.HTTP_201_CREATED

        response = await client.post(
            "/concurrency_limits/decrement",
            json={"names": ["active-status"], "task_run_id": str(uuid4())},
        )

        assert response.status_code == status.HTTP_200_OK
        limits = response.json()
        assert len(limits) == 1
        assert limits[0]["id"] == create_response.json()["id"]
        assert limits[0]["active"] is active

    async def test_create_creates_v2_limit_only(self, session, client):
        """Creating via V1 API should only create V2 limit, no V1 record."""
        data = ConcurrencyLimitCreate(
            tag="v2-only-tag",
            concurrency_limit=5,
        ).model_dump(mode="json")

        response = await client.post("/concurrency_limits/", json=data)
        assert response.status_code == status.HTTP_201_CREATED

        # Verify V1 format response
        result = response.json()
        assert result["tag"] == "v2-only-tag"
        assert result["concurrency_limit"] == 5
        assert result["active_slots"] == []

        # Can read it back via V1 API
        read_response = await client.get("/concurrency_limits/tag/v2-only-tag")
        assert read_response.status_code == status.HTTP_200_OK
        assert read_response.json()["tag"] == "v2-only-tag"
        assert read_response.json()["concurrency_limit"] == 5

    async def test_create_update_status_codes(self, session, client):
        """Test that create returns 201 and update returns 200."""
        data = ConcurrencyLimitCreate(
            tag="status-test",
            concurrency_limit=3,
        ).model_dump(mode="json")

        # First create should return 201
        create_response = await client.post("/concurrency_limits/", json=data)
        assert create_response.status_code == status.HTTP_201_CREATED

        # Second post (update) should return 200
        data["concurrency_limit"] = 5
        update_response = await client.post("/concurrency_limits/", json=data)
        assert update_response.status_code == status.HTTP_200_OK
        assert update_response.json()["concurrency_limit"] == 5

    async def test_active_slots_from_v2_leases(self, session, client):
        """Test that active_slots are derived from V2 lease holders."""

        # Create limit
        data = ConcurrencyLimitCreate(
            tag="lease-test",
            concurrency_limit=3,
        ).model_dump(mode="json")
        response = await client.post("/concurrency_limits/", json=data)
        assert response.status_code == status.HTTP_201_CREATED

        # Acquire slots via increment (creates leases)
        task_ids = [str(uuid4()) for _ in range(2)]
        for task_id in task_ids:
            inc_response = await client.post(
                "/concurrency_limits/increment",
                json={"names": ["lease-test"], "task_run_id": task_id},
            )
            assert inc_response.status_code == status.HTTP_200_OK

        # Read and verify active_slots
        read_response = await client.get("/concurrency_limits/tag/lease-test")
        assert read_response.status_code == status.HTTP_200_OK
        data = read_response.json()
        assert len(data["active_slots"]) == 2
        assert set(data["active_slots"]) == set(task_ids)

    async def test_filter_merges_v1_and_v2(self, session, client):
        """Test that filter endpoint merges V1 and V2 limits properly."""
        from prefect.server import models, schemas

        # Create a V2 limit via adapter
        v2_data = ConcurrencyLimitCreate(
            tag="v2-filter",
            concurrency_limit=10,
        ).model_dump(mode="json")
        await client.post("/concurrency_limits/", json=v2_data)

        # Create a legacy V1 limit directly (simulating pre-migration)
        async with session as s:
            await models.concurrency_limits.create_concurrency_limit(
                session=s,
                concurrency_limit=schemas.core.ConcurrencyLimit(
                    tag="v1-filter",
                    concurrency_limit=20,
                ),
            )
            await s.commit()

        # Filter should return both
        response = await client.post("/concurrency_limits/filter", json={"limit": 100})
        assert response.status_code == status.HTTP_200_OK
        limits = response.json()

        tags = {limit["tag"] for limit in limits}
        assert "v2-filter" in tags
        assert "v1-filter" in tags

        # V2 should be preferred if same tag
        v2_limits = [lim for lim in limits if lim["tag"] == "v2-filter"]
        assert len(v2_limits) == 1
        assert v2_limits[0]["concurrency_limit"] == 10

    async def test_reset_handles_v2_limits(self, session, client):
        """Test that reset properly handles V2 limits with leases."""
        # Create limit
        data = ConcurrencyLimitCreate(
            tag="reset-v2",
            concurrency_limit=3,
        ).model_dump(mode="json")
        await client.post("/concurrency_limits/", json=data)

        # Acquire some slots
        task_ids = [str(uuid4()) for _ in range(2)]
        for task_id in task_ids:
            await client.post(
                "/concurrency_limits/increment",
                json={"names": ["reset-v2"], "task_run_id": task_id},
            )

        # Reset with override
        new_task_ids = [str(uuid4()) for _ in range(3)]
        reset_response = await client.post(
            "/concurrency_limits/tag/reset-v2/reset",
            json={"slot_override": new_task_ids},
        )
        assert reset_response.status_code == status.HTTP_200_OK

        # Verify new active slots
        read_response = await client.get("/concurrency_limits/tag/reset-v2")
        data = read_response.json()
        assert set(data["active_slots"]) == set(new_task_ids)

    async def test_reset_frees_slots_for_new_task_runs(self, client: AsyncClient):
        """Test that reset frees the slots held by the leases it revokes."""
        await client.post(
            "/concurrency_limits/", json={"tag": "reset-frees", "concurrency_limit": 1}
        )
        first, second = str(uuid4()), str(uuid4())

        async def acquire(task_run_id: str) -> Response:
            return await client.post(
                "/concurrency_limits/increment",
                json={"names": ["reset-frees"], "task_run_id": task_run_id},
            )

        assert (await acquire(first)).status_code == status.HTTP_200_OK
        assert (await acquire(second)).status_code == status.HTTP_423_LOCKED

        response = await client.post("/concurrency_limits/tag/reset-frees/reset")
        assert response.status_code == status.HTTP_200_OK

        assert (await acquire(second)).status_code == status.HTTP_200_OK

        # The first task run finishing late must not release the second's slot
        await client.post(
            "/concurrency_limits/decrement",
            json={"names": ["reset-frees"], "task_run_id": first},
        )
        limit = (await client.get("/v2/concurrency_limits/tag:reset-frees")).json()
        assert limit["active_slots"] == 1

    async def _create_limits(
        self, client: AsyncClient, *tags: str, limit: int = 1
    ) -> None:
        for tag in tags:
            await client.post(
                "/concurrency_limits/", json={"tag": tag, "concurrency_limit": limit}
            )

    async def _acquire_with_lease(self, client: AsyncClient, *tags: str) -> UUID:
        response = await client.post(
            "/v2/concurrency_limits/increment-with-lease",
            json={
                "names": [f"tag:{tag}" for tag in tags],
                "slots": 1,
                "mode": "concurrency",
            },
        )
        assert response.status_code == status.HTTP_200_OK
        return UUID(response.json()["lease_id"])

    async def _release_lease(self, client: AsyncClient, lease_id: UUID) -> None:
        await client.post(
            "/v2/concurrency_limits/decrement-with-lease",
            json={"lease_id": str(lease_id)},
        )

    async def _active_slots(self, client: AsyncClient, tag: str) -> int:
        limit = (await client.get(f"/v2/concurrency_limits/tag:{tag}")).json()
        return limit["active_slots"]

    async def test_reset_leaves_other_limits_to_the_task_run_holding_them(
        self, client: AsyncClient
    ):
        """Test that a task run's other limits are only released by the task run."""
        await self._create_limits(client, "reset-one", "keep-other")
        holder = {"names": ["reset-one", "keep-other"], "task_run_id": str(uuid4())}
        await client.post("/concurrency_limits/increment", json=holder)

        await client.post("/concurrency_limits/tag/reset-one/reset")
        assert await self._active_slots(client, "reset-one") == 0
        assert await self._active_slots(client, "keep-other") == 1

        await self._acquire_with_lease(client, "reset-one")
        await client.post("/concurrency_limits/decrement", json=holder)
        assert await self._active_slots(client, "reset-one") == 1
        assert await self._active_slots(client, "keep-other") == 0

    async def test_reset_while_a_holder_of_two_limits_is_releasing(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that an overlapping reset and release free each slot once."""
        await self._create_limits(client, "overlap-reset", "overlap-other", limit=2)
        lease_id = await self._acquire_with_lease(
            client, "overlap-reset", "overlap-other"
        )
        await self._acquire_with_lease(client, "overlap-other")

        lease_storage = get_concurrency_lease_storage()
        read_lease = lease_storage.read_lease

        async def reset_after_read(lease_id: UUID):
            lease = await read_lease(lease_id)
            monkeypatch.setattr(lease_storage, "read_lease", read_lease)
            await client.post("/concurrency_limits/tag/overlap-reset/reset")
            await self._acquire_with_lease(client, "overlap-reset")
            return lease

        monkeypatch.setattr(lease_storage, "read_lease", reset_after_read)
        await self._release_lease(client, lease_id)

        assert await self._active_slots(client, "overlap-reset") == 1
        assert await self._active_slots(client, "overlap-other") == 1

    async def test_lease_is_created_before_its_slots_are_committed(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that a reset can't see an acquisition's slots without its lease."""
        await self._create_limits(client, "acquiring")
        lease_storage = get_concurrency_lease_storage()
        create_lease = lease_storage.create_lease
        order: list[str] = []

        async def record_create(*args: Any, **kwargs: Any):
            order.append("lease")
            return await create_lease(*args, **kwargs)

        def record_commit(_: Session) -> None:
            order.append("commit")

        monkeypatch.setattr(lease_storage, "create_lease", record_create)
        event.listen(Session, "after_commit", record_commit)
        try:
            await self._acquire_with_lease(client, "acquiring")
        finally:
            event.remove(Session, "after_commit", record_commit)

        assert order == ["lease", "commit"]

    async def test_reset_from_a_server_without_the_lease(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Test a reset when the lease is in another server's memory."""
        await self._create_limits(client, "two-servers")
        lease_id = await self._acquire_with_lease(client, "two-servers")

        with monkeypatch.context() as other_server:
            other_server.setattr(
                "prefect.server.api.concurrency_limits.get_concurrency_lease_storage",
                lambda: FileSystemConcurrencyLeaseStorage(tmp_path),
            )
            await client.post("/concurrency_limits/tag/two-servers/reset")

        await self._acquire_with_lease(client, "two-servers")
        await self._release_lease(client, lease_id)

        assert await self._active_slots(client, "two-servers") == 1

    async def test_reset_while_a_deployment_run_holds_the_limit(
        self, client: AsyncClient, flow: orm_models.Flow
    ):
        """Test that a deployment's run doesn't release a slot acquired after a reset."""
        await self._create_limits(client, "shared")
        limit = (await client.get("/v2/concurrency_limits/tag:shared")).json()
        deployment = await client.post(
            "/deployments/",
            json={
                "name": "shared",
                "flow_id": str(flow.id),
                "global_concurrency_limit_id": limit["id"],
            },
        )
        flow_run = await client.post(
            f"/deployments/{deployment.json()['id']}/create_flow_run", json={}
        )
        set_state = f"/flow_runs/{flow_run.json()['id']}/set_state"
        await client.post(set_state, json={"state": {"type": "PENDING"}})
        assert await self._active_slots(client, "shared") == 1

        await client.post("/concurrency_limits/tag/shared/reset")
        await self._acquire_with_lease(client, "shared")
        await client.post(set_state, json={"state": {"type": "CRASHED"}})

        assert await self._active_slots(client, "shared") == 1

    async def test_reset_with_an_expired_lease(self, client: AsyncClient):
        """Test that reclaiming a lease that expired before a reset is a no-op."""
        await self._create_limits(client, "expired")
        lease_id = await self._acquire_with_lease(client, "expired")
        lease_storage = get_concurrency_lease_storage()
        await lease_storage.renew_lease(lease_id, timedelta(seconds=-1))

        await client.post("/concurrency_limits/tag/expired/reset")
        await self._acquire_with_lease(client, "expired")
        await revoke_expired_lease(
            lease_id, db=provide_database_interface(), lease_storage=lease_storage
        )

        assert await self._active_slots(client, "expired") == 1

    async def test_resetting_every_limit_on_a_lease_revokes_it(
        self, client: AsyncClient
    ):
        """Test that a task run's lease is revoked once no limit counts it."""
        await self._create_limits(client, "both-one", "both-two")
        await client.post(
            "/concurrency_limits/increment",
            json={"names": ["both-one", "both-two"], "task_run_id": str(uuid4())},
        )
        lease_storage = get_concurrency_lease_storage()

        await client.post("/concurrency_limits/tag/both-one/reset")
        assert len(await lease_storage.read_active_lease_ids()) == 1
        await client.post("/concurrency_limits/tag/both-two/reset")
        assert await lease_storage.read_active_lease_ids() == []

    @pytest.mark.parametrize(
        "path, body",
        [
            (
                "/v2/concurrency_limits/increment-with-lease",
                {"names": ["tag:failed-commit"], "slots": 1},
            ),
            (
                "/concurrency_limits/increment",
                {"names": ["failed-commit"], "task_run_id": str(uuid4())},
            ),
            (
                "/concurrency_limits/tag/failed-commit/reset",
                {"slot_override": [str(uuid4())]},
            ),
        ],
        ids=["v2", "v1", "reset-override"],
    )
    async def test_failed_commit_leaves_no_lease(
        self,
        client_without_exceptions: AsyncClient,
        fail_commit_after_lease: None,
        path: str,
        body: dict[str, Any],
    ):
        """Test that a lease is revoked if the slots it holds are rolled back."""
        client = client_without_exceptions
        await self._create_limits(client, "failed-commit")

        response = await client.post(path, json=body)
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

        assert await self._active_slots(client, "failed-commit") == 0
        assert await get_concurrency_lease_storage().read_active_lease_ids() == []

    async def test_failed_commit_leaves_no_deployment_lease(
        self,
        client_without_exceptions: AsyncClient,
        flow: orm_models.Flow,
        fail_commit_after_lease: None,
    ):
        """Test the same for a flow run acquiring its deployment's slot."""
        client = client_without_exceptions
        deployment = await client.post(
            "/deployments/",
            json={"name": "limited", "flow_id": str(flow.id), "concurrency_limit": 1},
        )
        flow_run = await client.post(
            f"/deployments/{deployment.json()['id']}/create_flow_run", json={}
        )

        response = await client.post(
            f"/flow_runs/{flow_run.json()['id']}/set_state",
            json={"state": {"type": "PENDING"}},
        )
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

        assert await get_concurrency_lease_storage().read_active_lease_ids() == []

    async def test_reset_only_removes_the_task_run_from_that_limit(
        self, client: AsyncClient
    ):
        """Test that a task run is listed only under the limits it still holds."""
        await self._create_limits(client, "listed-reset", "listed-kept")
        task_run_id = str(uuid4())
        await client.post(
            "/concurrency_limits/increment",
            json={"names": ["listed-reset", "listed-kept"], "task_run_id": task_run_id},
        )
        await client.post("/concurrency_limits/tag/listed-reset/reset")

        expected = {"listed-reset": [], "listed-kept": [task_run_id]}
        limits = (await client.post("/concurrency_limits/filter", json={})).json()
        assert {limit["tag"]: limit["active_slots"] for limit in limits} == expected
        for limit in limits:
            for path in (f"tag/{limit['tag']}", limit["id"]):
                response = await client.get(f"/concurrency_limits/{path}")
                assert response.json()["active_slots"] == expected[limit["tag"]]

    async def test_reset_keeps_slots_without_a_lease(self, client: AsyncClient):
        """Test that a slot without a lease is only freed by its own release."""
        await self._create_limits(client, "unleased", limit=2)
        slot = {"names": ["tag:unleased"], "slots": 1}
        await client.post("/v2/concurrency_limits/increment", json=slot)
        await self._acquire_with_lease(client, "unleased")

        await client.post("/concurrency_limits/tag/unleased/reset")
        assert await self._active_slots(client, "unleased") == 1

        await self._acquire_with_lease(client, "unleased")
        await client.post("/v2/concurrency_limits/decrement", json=slot)
        assert await self._active_slots(client, "unleased") == 1

    async def test_slot_override_cannot_exceed_the_limit(self, client: AsyncClient):
        """Test that an override gets no lease when kept slots fill the limit."""
        await self._create_limits(client, "override-full")
        slot = {"names": ["tag:override-full"], "slots": 1}
        await client.post("/v2/concurrency_limits/increment", json=slot)

        await client.post(
            "/concurrency_limits/tag/override-full/reset",
            json={"slot_override": [str(uuid4())]},
        )
        assert await self._active_slots(client, "override-full") == 1
        assert await get_concurrency_lease_storage().read_active_lease_ids() == []

    async def test_reset_ignores_unleased_slots_that_were_cleared(
        self, client: AsyncClient
    ):
        """Test that setting `active_slots` to 0 also clears slots without a lease."""
        await self._create_limits(client, "cleared")
        slot = {"names": ["tag:cleared"], "slots": 1}
        await client.post("/v2/concurrency_limits/increment", json=slot)
        await client.patch(
            "/v2/concurrency_limits/tag:cleared", json={"active_slots": 0}
        )
        await self._acquire_with_lease(client, "cleared")

        await client.post("/concurrency_limits/tag/cleared/reset")
        assert await self._active_slots(client, "cleared") == 0

    async def test_delete_cleans_up_v2_leases(self, session, client):
        """Test that delete properly cleans up V2 limits and leases."""
        # Create limit
        data = ConcurrencyLimitCreate(
            tag="delete-v2",
            concurrency_limit=2,
        ).model_dump(mode="json")
        create_response = await client.post("/concurrency_limits/", json=data)
        assert create_response.status_code == status.HTTP_201_CREATED

        # Acquire a slot
        task_id = str(uuid4())
        await client.post(
            "/concurrency_limits/increment",
            json={"names": ["delete-v2"], "task_run_id": task_id},
        )

        # Delete by tag
        delete_response = await client.delete("/concurrency_limits/tag/delete-v2")
        assert delete_response.status_code == status.HTTP_200_OK

        # Verify it's gone via V1 API
        read_response = await client.get("/concurrency_limits/tag/delete-v2")
        assert read_response.status_code == status.HTTP_404_NOT_FOUND

    async def test_pagination_when_many_leases(self, session, client):
        """Test that operations handle pagination properly with many active leases."""
        # Create a limit with high capacity
        data = ConcurrencyLimitCreate(
            tag="pagination-test",
            concurrency_limit=200,
        ).model_dump(mode="json")
        response = await client.post("/concurrency_limits/", json=data)
        assert response.status_code == status.HTTP_201_CREATED

        # Acquire 150 slots (more than typical batch size of 100)
        task_ids = []
        for i in range(150):
            task_id = str(uuid4())
            task_ids.append(task_id)
            inc_response = await client.post(
                "/concurrency_limits/increment",
                json={"names": ["pagination-test"], "task_run_id": task_id},
            )
            assert inc_response.status_code == status.HTTP_200_OK

        # Read should show all 150 active slots
        read_response = await client.get("/concurrency_limits/tag/pagination-test")
        assert read_response.status_code == status.HTTP_200_OK
        data = read_response.json()
        assert len(data["active_slots"]) == 150

        # Reset should clear all 150 leases (tests pagination in reset)
        reset_response = await client.post(
            "/concurrency_limits/tag/pagination-test/reset",
            json={"slot_override": []},
        )
        assert reset_response.status_code == status.HTTP_200_OK

        # Verify all slots cleared
        read_response = await client.get("/concurrency_limits/tag/pagination-test")
        data = read_response.json()
        assert len(data["active_slots"]) == 0

        # Re-acquire some slots for delete test
        for i in range(120):
            await client.post(
                "/concurrency_limits/increment",
                json={"names": ["pagination-test"], "task_run_id": task_ids[i]},
            )

        # Delete should clean up all 120 leases (tests pagination in delete)
        delete_response = await client.delete("/concurrency_limits/tag/pagination-test")
        assert delete_response.status_code == status.HTTP_200_OK

        # Verify it's gone
        read_response = await client.get("/concurrency_limits/tag/pagination-test")
        assert read_response.status_code == status.HTTP_404_NOT_FOUND
