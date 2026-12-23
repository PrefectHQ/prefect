import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from docket import Docket
from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from prefect.server import models
from prefect.server.api.concurrency_limits_v2 import (
    bulk_decrement_active_slots_with_lease,
    renew_concurrency_lease,
)
from prefect.server.concurrency.lease_storage import ConcurrencyLimitLeaseMetadata
from prefect.server.concurrency.lease_storage.memory import (
    ConcurrencyLeaseStorage,
)
from prefect.server.database import orm_models
from prefect.server.database.dependencies import provide_database_interface
from prefect.server.models.concurrency_limits_v2 import (
    bulk_increment_active_slots,
    bulk_read_concurrency_limits,
    create_concurrency_limit,
    delete_expired_repossessed_lease_markers,
    is_lease_repossessed,
    update_concurrency_limit,
)
from prefect.server.orchestration.core_policy import _release_concurrency_lease
from prefect.server.schemas import states
from prefect.server.schemas.actions import ConcurrencyLimitV2Update
from prefect.server.schemas.core import ConcurrencyLimitV2, Deployment, FlowRun
from prefect.server.services.repossessor import (
    monitor_expired_leases,
    revoke_expired_lease,
)
from prefect.server.utilities.leasing import ResourceLease
from prefect.types._datetime import now

pytestmark = pytest.mark.clear_db


async def _is_repossessed(lease_id: UUID) -> bool:
    async with provide_database_interface().session_context() as session:
        return await is_lease_repossessed(session, lease_id)


async def _active_slots(session: AsyncSession, name: str) -> int:
    session.expire_all()
    limits = await bulk_read_concurrency_limits(session, [name])
    return limits[0].active_slots


class TestRevokeExpiredLease:
    @pytest.fixture
    def lease_storage(self):
        """Create a fresh concurrency lease storage for testing"""
        storage = ConcurrencyLeaseStorage()
        storage.leases.clear()
        storage.expirations.clear()
        return storage

    @pytest.fixture
    async def concurrency_limit(self, session: AsyncSession):
        """Create a concurrency limit in the database"""
        limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(
                name="test_limit",
                limit=10,
                avg_slot_occupancy_seconds=0.5,
            ),
        )
        await session.commit()
        return limit

    async def test_revoke_expired_lease(
        self, lease_storage, concurrency_limit, session: AsyncSession
    ):
        """Test revoking an expired lease successfully"""
        # Take a couple of slots
        await bulk_increment_active_slots(session, [concurrency_limit.id], 2)
        await session.commit()

        # Create a lease with metadata
        resource_ids = [concurrency_limit.id]
        metadata = ConcurrencyLimitLeaseMetadata(slots=2)
        lease = await lease_storage.create_lease(
            resource_ids=resource_ids,
            ttl=timedelta(seconds=-1),  # Already expired
            metadata=metadata,
        )

        # Verify initial state - lease should exist
        assert len(lease_storage.leases) == 1

        # Revoke the lease
        db = provide_database_interface()
        await revoke_expired_lease(
            lease.id,
            db=db,
            lease_storage=lease_storage,
        )

        # Verify the lease was processed and removed
        assert len(lease_storage.leases) == 0

        # Verify the slots were decremented
        limits = await bulk_read_concurrency_limits(session, [concurrency_limit.name])
        assert len(limits) == 1
        assert limits[0].active_slots == 0

    async def test_does_not_revoke_lease_renewed_after_expiry_scan(
        self, lease_storage, concurrency_limit, session: AsyncSession
    ):
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()

        lease = await lease_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        assert await lease_storage.read_expired_lease_ids() == [lease.id]

        renewed = await lease_storage.renew_lease(lease.id, timedelta(minutes=5))
        assert renewed is True

        await revoke_expired_lease(
            lease.id,
            db=provide_database_interface(),
            lease_storage=lease_storage,
        )

        lease_after_reap = await lease_storage.read_lease(lease.id)
        await session.refresh(concurrency_limit)
        assert lease_after_reap is not None
        assert concurrency_limit.active_slots == 1

    async def test_duplicate_reapers_preserve_replacement_capacity(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()

        expired_lease = await lease_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        original_read_lease = lease_storage.read_lease
        first_read = asyncio.Event()
        both_read = asyncio.Event()
        release_second = asyncio.Event()
        read_count = 0

        async def read_lease(
            lease_id: UUID,
        ) -> ResourceLease[ConcurrencyLimitLeaseMetadata] | None:
            nonlocal read_count
            lease = await original_read_lease(lease_id)
            read_count += 1
            read_number = read_count
            if read_number == 1:
                first_read.set()
            else:
                both_read.set()
            await both_read.wait()
            if read_number == 2:
                await release_second.wait()
            return lease

        monkeypatch.setattr(lease_storage, "read_lease", read_lease)
        db = provide_database_interface()

        first_reaper = asyncio.create_task(
            revoke_expired_lease(
                expired_lease.id,
                db=db,
                lease_storage=lease_storage,
            )
        )
        second_reaper: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(first_read.wait(), timeout=5)
            second_reaper = asyncio.create_task(
                revoke_expired_lease(
                    expired_lease.id,
                    db=db,
                    lease_storage=lease_storage,
                )
            )

            await asyncio.wait_for(first_reaper, timeout=5)
            await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
            await session.commit()
            replacement_lease = await lease_storage.create_lease(
                resource_ids=[concurrency_limit.id],
                ttl=timedelta(minutes=5),
                metadata=ConcurrencyLimitLeaseMetadata(slots=1),
            )
        finally:
            release_second.set()
            if second_reaper is not None:
                await asyncio.wait_for(second_reaper, timeout=5)
            if not first_reaper.done():
                first_reaper.cancel()
            await asyncio.gather(first_reaper, return_exceptions=True)

        name = concurrency_limit.name
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [name])
        replacement = await original_read_lease(replacement_lease.id)
        assert replacement is not None
        assert limits[0].active_slots == 1

    async def test_revoke_expired_lease_missing_lease(
        self, lease_storage, concurrency_limit
    ):
        """Test handling of missing lease (lease returns None)"""
        # Create a lease but manually remove it to simulate missing lease
        resource_ids = [concurrency_limit.id]
        metadata = ConcurrencyLimitLeaseMetadata(slots=1)
        lease = await lease_storage.create_lease(
            resource_ids=resource_ids,
            ttl=timedelta(seconds=-1),  # Already expired
            metadata=metadata,
        )

        # Manually remove the lease to simulate it being missing
        lease_storage.leases.clear()

        # Revoke the lease - should handle gracefully
        db = provide_database_interface()
        await revoke_expired_lease(
            lease.id,
            db=db,
            lease_storage=lease_storage,
        )

        # Verify no error was raised and no leases remain
        assert len(lease_storage.leases) == 0
        # The stale expiration entry is cleared so the lease isn't reported as
        # expired forever
        assert lease_storage.expirations == {}

    async def test_revoke_expired_lease_skips_renewed_lease(
        self, lease_storage, session: AsyncSession
    ):
        """A lease that is no longer expired must keep its slots and its file"""
        # A limit without decay so active_slots only changes on revocation
        limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(
                name="test_limit_without_decay",
                limit=10,
                slot_decay_per_second=0.0,
                avg_slot_occupancy_seconds=2.0,
            ),
        )
        await session.commit()
        limit_id, limit_name = limit.id, limit.name

        await bulk_increment_active_slots(session, [limit_id], 2)
        await session.commit()

        lease = await lease_storage.create_lease(
            resource_ids=[limit_id],
            ttl=timedelta(minutes=5),  # Not expired
            metadata=ConcurrencyLimitLeaseMetadata(slots=2),
        )

        db = provide_database_interface()
        await revoke_expired_lease(
            lease.id,
            db=db,
            lease_storage=lease_storage,
        )

        assert await lease_storage.read_lease(lease.id) is not None

        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 2

    async def test_revoke_expired_lease_missing_metadata(
        self, lease_storage, concurrency_limit
    ):
        """Test handling of lease with missing metadata"""
        # Create a lease without metadata
        resource_ids = [concurrency_limit.id]
        lease = await lease_storage.create_lease(
            resource_ids=resource_ids,
            ttl=timedelta(seconds=-1),  # Already expired
            metadata=None,  # No metadata
        )

        # Verify initial state - lease should exist
        assert len(lease_storage.leases) == 1

        # Revoke the lease - should handle gracefully and not revoke
        db = provide_database_interface()
        await revoke_expired_lease(
            lease.id,
            db=db,
            lease_storage=lease_storage,
        )

        # Verify lease was not processed due to missing metadata
        assert len(lease_storage.leases) == 1  # Lease should still exist

    async def _expired_lease(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        session: AsyncSession,
        limit_ids: list[UUID],
    ) -> ResourceLease[ConcurrencyLimitLeaseMetadata]:
        await bulk_increment_active_slots(session, limit_ids, 1)
        await session.commit()
        return await lease_storage.create_lease(
            resource_ids=limit_ids,
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

    async def test_commit_failure_keeps_lease_for_retry(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        name = concurrency_limit.name
        lease = await self._expired_lease(
            lease_storage, session, [concurrency_limit.id]
        )
        db = provide_database_interface()
        original_session_context = db.session_context

        @asynccontextmanager
        async def failing_commit(*args, **kwargs):
            async with original_session_context(*args, **kwargs) as tx_session:
                yield tx_session
                await tx_session.rollback()
                raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(db, "session_context", failing_commit)
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        monkeypatch.setattr(db, "session_context", original_session_context)

        assert await lease_storage.read_lease(lease.id) is not None
        assert not await _is_repossessed(lease.id)
        assert await _active_slots(session, name) == 1

        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)

        assert await lease_storage.read_lease(lease.id) is None
        assert await _is_repossessed(lease.id)
        assert await _active_slots(session, name) == 0

    async def test_marker_write_failure_rolls_back_decrement(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        name = concurrency_limit.name
        lease = await self._expired_lease(
            lease_storage, session, [concurrency_limit.id]
        )

        async def failing_mark(*args: object, **kwargs: object) -> None:
            raise OSError("simulated marker write failure")

        db = provide_database_interface()
        with monkeypatch.context() as patch:
            patch.setattr(
                "prefect.server.services.repossessor.mark_lease_repossessed",
                failing_mark,
            )
            with pytest.raises(OSError, match="simulated marker write failure"):
                await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)

        assert await lease_storage.read_lease(lease.id) is not None
        assert await _active_slots(session, name) == 1

        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)

        assert await _is_repossessed(lease.id)
        assert await _active_slots(session, name) == 0

    async def test_revoke_failure_never_releases_reclaimed_slots_again(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        name = concurrency_limit.name
        lease = await self._expired_lease(
            lease_storage, session, [concurrency_limit.id]
        )
        original_revoke = lease_storage.revoke_lease

        async def failing_revoke(lease_id: UUID) -> None:
            raise OSError("simulated unlink failure")

        monkeypatch.setattr(lease_storage, "revoke_lease", failing_revoke)
        db = provide_database_interface()
        with pytest.raises(OSError, match="simulated unlink failure"):
            await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)

        # The decrement and marker committed; the stale lease is still readable.
        assert await lease_storage.read_lease(lease.id) is not None
        assert await _is_repossessed(lease.id)
        assert await _active_slots(session, name) == 0

        # A replacement takes the reclaimed slot.
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()
        monkeypatch.setattr(lease_storage, "revoke_lease", original_revoke)

        with pytest.raises(HTTPException) as exc_info:
            await renew_concurrency_lease(lease_id=lease.id, lease_duration=300, db=db)
        assert exc_info.value.status_code == 410

        # Each path that meets the stale lease skips the release.
        await bulk_decrement_active_slots_with_lease(lease_id=lease.id, db=db)
        assert await _active_slots(session, name) == 1

        lease_storage.leases[lease.id] = lease  # the endpoint revoked it
        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        assert await _active_slots(session, name) == 1
        assert await lease_storage.read_lease(lease.id) is None

        async with db.session_context(begin_transaction=True) as tx_session:
            await _release_concurrency_lease(
                session=tx_session,
                lease_id=lease.id,
                fallback_concurrency_limit_ids=[concurrency_limit.id],
            )
        assert await _active_slots(session, name) == 1
        # Markers are append-only, so a later retry or release still skips.
        assert await _is_repossessed(lease.id)

    async def test_repossessed_marker_persists_until_ninety_day_retention(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        session: AsyncSession,
        flow: orm_models.Flow,
    ):
        """An orphaned run can stay non-terminal for weeks after repossession."""
        limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="deployment-limit", limit=1),
        )
        await models.deployments.create_deployment(
            session=session,
            deployment=Deployment(
                name=f"dep-{uuid4()}", flow_id=flow.id, concurrency_limit_id=limit.id
            ),
        )
        limit_id, name = limit.id, limit.name
        deployment_lease = await self._expired_lease(lease_storage, session, [limit_id])
        db = provide_database_interface()
        await revoke_expired_lease(
            deployment_lease.id, db=db, lease_storage=lease_storage
        )

        async with db.session_context(begin_transaction=True) as tx_session:
            await tx_session.execute(
                sa.update(orm_models.Configuration).values(
                    updated=now("UTC") - timedelta(days=30)
                )
            )
            await delete_expired_repossessed_lease_markers(tx_session)
        assert await _is_repossessed(deployment_lease.id)

        # A replacement takes the slot, then the run orphaned 30 days ago ends.
        await bulk_increment_active_slots(session, [limit_id], 1)
        await session.commit()
        async with db.session_context(begin_transaction=True) as tx_session:
            await _release_concurrency_lease(
                session=tx_session,
                lease_id=deployment_lease.id,
                fallback_concurrency_limit_ids=[limit_id],
            )
        assert await _active_slots(session, name) == 1

        # The 90-day backstop bounds the table.
        async with db.session_context(begin_transaction=True) as tx_session:
            await tx_session.execute(
                sa.update(orm_models.Configuration).values(
                    updated=now("UTC") - timedelta(days=91)
                )
            )
            await delete_expired_repossessed_lease_markers(tx_session)
        assert not await _is_repossessed(deployment_lease.id)

    async def test_other_integrity_errors_keep_lease_for_retry(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Only a duplicate marker means another reaper won; anything else must retry."""
        limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="lowered", limit=1),
        )
        limit_id, name = limit.id, limit.name
        lease = await self._expired_lease(lease_storage, session, [limit_id])
        db = provide_database_interface()

        # First verify a dialect-agnostic IntegrityError (unrelated unique key)
        # rolls back the decrement and keeps the lease on both SQLite and Postgres.
        async with db.session_context(begin_transaction=True) as tx_session:
            tx_session.add(orm_models.Configuration(key="existing-key", value={}))

        async def colliding_mark(tx_session: AsyncSession, _lease_id: UUID) -> None:
            tx_session.add(orm_models.Configuration(key="existing-key", value={}))
            await tx_session.flush()

        with monkeypatch.context() as patch:
            patch.setattr(
                "prefect.server.services.repossessor.mark_lease_repossessed",
                colliding_mark,
            )
            with pytest.raises(IntegrityError):
                await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        assert await lease_storage.read_lease(lease.id) is not None
        assert not await _is_repossessed(lease.id)
        assert await _active_slots(session, name) == 1

        # Lowering an occupied limit to 0 raises IntegrityError on SQLite (NULL
        # occupancy average) and DBAPIError on Postgres/asyncpg (division by
        # zero); both keep the lease for retry after the limit is restored.
        await update_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2Update(limit=0),
            concurrency_limit_id=limit_id,
        )
        await session.commit()

        expected_error = IntegrityError if db.dialect.name == "sqlite" else DBAPIError
        with pytest.raises(expected_error):
            await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        assert await lease_storage.read_lease(lease.id) is not None
        assert await _active_slots(session, name) == 1

        await update_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2Update(limit=1),
            concurrency_limit_id=limit_id,
        )
        await session.commit()
        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        assert await lease_storage.read_lease(lease.id) is None
        assert await _active_slots(session, name) == 0

    async def test_duplicate_marker_integrity_error_rolls_back_decrement(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A losing concurrent reaper hits unique-key IntegrityError and rolls back."""
        name = concurrency_limit.name
        lease = await self._expired_lease(
            lease_storage, session, [concurrency_limit.id]
        )
        db = provide_database_interface()

        # First reaper commits decrement + marker, then a replacement takes the slot.
        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()
        lease_storage.leases[lease.id] = lease

        # Simulate a second reaper under READ COMMITTED whose pre-check ran
        # before the first reaper committed, so it hits uq_configuration__key.
        calls = 0

        async def stale_first_check(tx_session: AsyncSession, lease_id: UUID) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                return False
            return await is_lease_repossessed(tx_session, lease_id)

        monkeypatch.setattr(
            "prefect.server.services.repossessor.is_lease_repossessed",
            stale_first_check,
        )
        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)

        assert calls == 2
        assert await lease_storage.read_lease(lease.id) is None
        assert await _active_slots(session, name) == 1

    async def test_deleted_limit_is_marked_to_protect_replacement_limit(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        session: AsyncSession,
    ):
        """Replacing/deleting an orphaned lease's limit must not let fallback hit the new limit."""
        old_limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="old-dep-limit", limit=1),
        )
        new_limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="new-dep-limit", limit=1),
        )
        old_id, new_id, new_name = old_limit.id, new_limit.id, new_limit.name
        lease = await self._expired_lease(lease_storage, session, [old_id])
        await models.concurrency_limits_v2.delete_concurrency_limit(
            session=session, concurrency_limit_id=old_id
        )
        await bulk_increment_active_slots(session, [new_id], 1)
        await session.commit()

        db = provide_database_interface()
        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        assert await _is_repossessed(lease.id)

        async with db.session_context(begin_transaction=True) as tx_session:
            await _release_concurrency_lease(
                session=tx_session,
                lease_id=lease.id,
                fallback_concurrency_limit_ids=[new_id],
            )
        assert await _active_slots(session, new_name) == 1

    async def test_disabled_limit_is_reclaimed_and_marked_atomically(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        session: AsyncSession,
    ):
        """An occupied limit disabled before expiry is reclaimed immediately and marked."""
        limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="inactive", limit=1),
        )
        limit_id, name = limit.id, limit.name
        lease = await self._expired_lease(lease_storage, session, [limit_id])
        await update_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2Update(active=False),
            concurrency_limit_id=limit_id,
        )
        await session.commit()

        db = provide_database_interface()
        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        assert await _is_repossessed(lease.id)
        assert await _active_slots(session, name) == 0

        await update_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2Update(active=True),
            concurrency_limit_id=limit_id,
        )
        await session.commit()

        # Re-enabling finds the reclaimed slot free; if a replacement takes it,
        # the orphaned run's terminal fallback still skips the marked lease.
        assert await bulk_increment_active_slots(session, [limit_id], 1)
        await session.commit()
        async with db.session_context(begin_transaction=True) as tx_session:
            await _release_concurrency_lease(
                session=tx_session,
                lease_id=lease.id,
                fallback_concurrency_limit_ids=[limit_id],
            )
        assert await _active_slots(session, name) == 1

    async def test_repossessed_between_marker_check_and_read_lease_skips_fallback(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """If repossession commits and unlinks between the first marker check and read_lease, fallback must skip."""
        limit_id, name = concurrency_limit.id, concurrency_limit.name
        lease = await self._expired_lease(lease_storage, session, [limit_id])
        db = provide_database_interface()
        original_read_lease = lease_storage.read_lease

        intercepted = False

        async def read_after_concurrent_reap(
            lease_id: UUID,
        ) -> ResourceLease[ConcurrencyLimitLeaseMetadata] | None:
            nonlocal intercepted
            if not intercepted:
                intercepted = True
                await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
                async with db.session_context(begin_transaction=True) as replacement_tx:
                    await bulk_increment_active_slots(replacement_tx, [limit_id], 1)
            return await original_read_lease(lease_id)

        with monkeypatch.context() as patch:
            patch.setattr(
                "prefect.server.orchestration.core_policy.get_concurrency_lease_storage",
                lambda: lease_storage,
            )
            patch.setattr(lease_storage, "read_lease", read_after_concurrent_reap)
            async with db.session_context() as release_session:
                await _release_concurrency_lease(
                    session=release_session,
                    lease_id=lease.id,
                    fallback_concurrency_limit_ids=[limit_id],
                )
                await release_session.commit()

        assert await _active_slots(session, name) == 1

    async def test_multi_resource_lease_with_disabled_limit_reclaims_all_across_revoke_failure(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Disabling one resource of a multi-limit lease must not strand its slot across a revoke retry."""
        active = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="multi-active", limit=1),
        )
        inactive = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="multi-inactive", limit=1),
        )
        active_id, active_name = active.id, active.name
        inactive_id, inactive_name = inactive.id, inactive.name
        lease = await self._expired_lease(
            lease_storage, session, [active_id, inactive_id]
        )
        await update_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2Update(active=False),
            concurrency_limit_id=inactive_id,
        )
        await session.commit()

        db = provide_database_interface()
        original_revoke = lease_storage.revoke_lease

        async def failing_revoke(_lease_id: UUID) -> None:
            raise OSError("simulated unlink failure")

        monkeypatch.setattr(lease_storage, "revoke_lease", failing_revoke)
        with pytest.raises(OSError, match="simulated unlink failure"):
            await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)

        assert await _is_repossessed(lease.id)
        assert await _active_slots(session, active_name) == 0
        assert await _active_slots(session, inactive_name) == 0

        # Re-enable the disabled limit before the revocation retry runs.
        await update_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2Update(active=True),
            concurrency_limit_id=inactive_id,
        )
        await session.commit()
        monkeypatch.setattr(lease_storage, "revoke_lease", original_revoke)

        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)
        assert await lease_storage.read_lease(lease.id) is None
        assert await _active_slots(session, active_name) == 0
        assert await _active_slots(session, inactive_name) == 0

        # A disabled limit simultaneously zeroed (`active=False, limit=0`) also
        # reclaims cleanly without dividing by zero on occupancy averaging.
        disabled_zero = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="multi-disabled-zero", limit=1),
        )
        disabled_zero_id, disabled_zero_name = disabled_zero.id, disabled_zero.name
        zero_lease = await self._expired_lease(
            lease_storage, session, [active_id, disabled_zero_id]
        )
        await update_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2Update(active=False, limit=0),
            concurrency_limit_id=disabled_zero_id,
        )
        await session.commit()

        await revoke_expired_lease(zero_lease.id, db=db, lease_storage=lease_storage)
        assert await lease_storage.read_lease(zero_lease.id) is None
        assert await _active_slots(session, active_name) == 0
        assert await _active_slots(session, disabled_zero_name) == 0

    async def test_empty_resource_lease_revokes_without_marker(
        self,
        lease_storage: ConcurrencyLeaseStorage,
    ):
        """Empty leases from inactive-at-acquisition calls hold no slots and write no marker."""
        lease = await lease_storage.create_lease(
            resource_ids=[],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        await revoke_expired_lease(
            lease.id, db=provide_database_interface(), lease_storage=lease_storage
        )
        assert await lease_storage.read_lease(lease.id) is None
        assert not await _is_repossessed(lease.id)

    async def test_deleting_orphaned_run_keeps_replacement_slot(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        session: AsyncSession,
        flow: orm_models.Flow,
    ):
        limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(name="orphan", limit=1),
        )
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=Deployment(
                name=f"dep-{uuid4()}", flow_id=flow.id, concurrency_limit_id=limit.id
            ),
        )
        limit_id, name = limit.id, limit.name
        lease = await self._expired_lease(lease_storage, session, [limit_id])
        orphan = await models.flow_runs.create_flow_run(
            session=session,
            flow_run=FlowRun(
                flow_id=flow.id,
                deployment_id=deployment.id,
                state=states.State(
                    type=states.StateType.RUNNING,
                    state_details=states.StateDetails(
                        deployment_concurrency_lease_id=lease.id
                    ),
                ),
            ),
        )
        await session.commit()
        orphan_id = orphan.id

        await revoke_expired_lease(
            lease.id, db=provide_database_interface(), lease_storage=lease_storage
        )
        await bulk_increment_active_slots(session, [limit_id], 1)
        await session.commit()

        assert await models.flow_runs.delete_flow_run(
            session=session, flow_run_id=orphan_id
        )
        await session.commit()
        assert await _active_slots(session, name) == 1


class TestMonitorExpiredLeases:
    @pytest.fixture
    def lease_storage(self):
        """Create a fresh concurrency lease storage for testing"""
        storage = ConcurrencyLeaseStorage()
        storage.leases.clear()
        storage.expirations.clear()
        return storage

    @pytest.fixture
    async def concurrency_limit(self, session: AsyncSession):
        """Create a concurrency limit in the database"""
        limit = await create_concurrency_limit(
            session=session,
            concurrency_limit=ConcurrencyLimitV2(
                name="test_limit",
                limit=10,
                avg_slot_occupancy_seconds=0.5,
            ),
        )
        await session.commit()
        return limit

    async def test_monitor_finds_expired_leases(self, lease_storage, concurrency_limit):
        """Test that monitor_expired_leases finds expired leases"""
        # Create an expired lease
        resource_ids = [concurrency_limit.id]
        metadata = ConcurrencyLimitLeaseMetadata(slots=2)
        await lease_storage.create_lease(
            resource_ids=resource_ids,
            ttl=timedelta(seconds=-1),  # Already expired
            metadata=metadata,
        )

        # Verify initial state
        assert len(lease_storage.leases) == 1

        # Use a real Docket instance with unique name for isolation
        async with Docket(name=f"test-{uuid4()}", url="memory://") as docket:
            docket.register(revoke_expired_lease)

            await monitor_expired_leases(
                docket=docket,
                lease_storage=lease_storage,
            )

            # Verify a task was scheduled via snapshot
            snapshot = await docket.snapshot()
            assert snapshot.total_tasks == 1

    async def test_monitor_prunes_markers_at_most_hourly(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        await bulk_increment_active_slots(session, [concurrency_limit.id], 2)
        await session.commit()
        old = await lease_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        new = await lease_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )
        db = provide_database_interface()
        await revoke_expired_lease(old.id, db=db, lease_storage=lease_storage)
        async with db.session_context(begin_transaction=True) as tx_session:
            await tx_session.execute(
                sa.update(orm_models.Configuration).values(
                    updated=now("UTC") - timedelta(days=91)
                )
            )
        await revoke_expired_lease(new.id, db=db, lease_storage=lease_storage)

        monkeypatch.setattr(
            "prefect.server.services.repossessor._next_marker_prune", 0.0
        )
        async with Docket(name=f"test-{uuid4()}", url="memory://") as docket:
            docket.register(revoke_expired_lease)

            # A transient pruning error must neither block lease scheduling nor
            # suppress pruning for the next hour.
            async def failing_prune(
                _session: AsyncSession, limit: int | None = None
            ) -> int:
                raise RuntimeError("transient prune error")

            monkeypatch.setattr(
                "prefect.server.services.repossessor.delete_expired_repossessed_lease_markers",
                failing_prune,
            )
            await monitor_expired_leases(docket=docket, lease_storage=lease_storage)
            assert await _is_repossessed(old.id)
            monkeypatch.setattr(
                "prefect.server.services.repossessor.delete_expired_repossessed_lease_markers",
                delete_expired_repossessed_lease_markers,
            )

            await monitor_expired_leases(docket=docket, lease_storage=lease_storage)
            assert not await _is_repossessed(old.id)
            assert await _is_repossessed(new.id)

            # Within the hour, the next loop does not scan again.
            async with db.session_context(begin_transaction=True) as tx_session:
                await tx_session.execute(
                    sa.update(orm_models.Configuration).values(
                        updated=now("UTC") - timedelta(days=91)
                    )
                )
            await monitor_expired_leases(docket=docket, lease_storage=lease_storage)
            assert await _is_repossessed(new.id)

    async def test_marker_pruning_uses_updated_index(self):
        db = provide_database_interface()
        if db.dialect.name != "sqlite":
            pytest.skip("SQLite query-plan regression")

        selects: list[tuple[str, object]] = []
        engine = await db.engine()

        def record_selects(
            _conn: object,
            _cursor: object,
            statement: str,
            parameters: object,
            _context: object,
            _executemany: object,
        ) -> None:
            upper = statement.lstrip().upper()
            if upper.startswith("SELECT ") and "FROM CONFIGURATION" in upper:
                selects.append((statement, parameters))

        sa.event.listen(engine.sync_engine, "before_cursor_execute", record_selects)
        try:
            async with db.session_context(begin_transaction=True) as tx_session:
                await delete_expired_repossessed_lease_markers(tx_session)
                conn = await tx_session.connection()
                plans = [
                    (
                        await conn.exec_driver_sql(
                            f"EXPLAIN QUERY PLAN {sql}",
                            params,  # type: ignore[arg-type]
                        )
                    ).fetchall()
                    for sql, params in selects
                ]
        finally:
            sa.event.remove(engine.sync_engine, "before_cursor_execute", record_selects)

        assert len(plans) == 1
        assert any(
            "USING INDEX ix_configuration__updated" in str(row) for row in plans[0]
        )

    async def test_monitor_ignores_non_expired_leases(
        self, lease_storage, concurrency_limit
    ):
        """Test that monitor_expired_leases ignores non-expired leases"""
        # Create a non-expired lease
        resource_ids = [concurrency_limit.id]
        metadata = ConcurrencyLimitLeaseMetadata(slots=2)
        await lease_storage.create_lease(
            resource_ids=resource_ids,
            ttl=timedelta(minutes=5),  # Not expired
            metadata=metadata,
        )

        # Verify initial state
        assert len(lease_storage.leases) == 1

        # Use a real Docket instance with unique name for isolation
        async with Docket(name=f"test-{uuid4()}", url="memory://") as docket:
            docket.register(revoke_expired_lease)

            await monitor_expired_leases(
                docket=docket,
                lease_storage=lease_storage,
            )

            # Verify no tasks were scheduled
            snapshot = await docket.snapshot()
            assert snapshot.total_tasks == 0

    async def test_monitor_schedules_multiple_tasks(
        self, lease_storage, session: AsyncSession
    ):
        """Test that monitor schedules tasks for multiple expired leases"""
        # Create multiple concurrency limits
        limits = []
        for i in range(3):
            limit = await create_concurrency_limit(
                session=session,
                concurrency_limit=ConcurrencyLimitV2(
                    name=f"test_limit_{i}",
                    limit=10,
                    slot_decay_per_second=0.0,
                    avg_slot_occupancy_seconds=2.0,
                ),
            )
            limits.append(limit)

        await session.commit()

        # Create multiple expired leases
        for i, limit in enumerate(limits):
            slots = i + 1
            metadata = ConcurrencyLimitLeaseMetadata(slots=slots)
            await lease_storage.create_lease(
                resource_ids=[limit.id],
                ttl=timedelta(seconds=-1),  # Already expired
                metadata=metadata,
            )

        # Verify initial state
        assert len(lease_storage.leases) == 3

        # Use a real Docket instance with unique name for isolation
        async with Docket(name=f"test-{uuid4()}", url="memory://") as docket:
            docket.register(revoke_expired_lease)

            await monitor_expired_leases(
                docket=docket,
                lease_storage=lease_storage,
            )

            # Verify all tasks were scheduled
            snapshot = await docket.snapshot()
            assert snapshot.total_tasks == 3

    async def test_monitor_does_not_enqueue_a_lease_twice(
        self, lease_storage, concurrency_limit
    ):
        """A second pass before the first task runs must not enqueue a duplicate"""
        await lease_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),  # Already expired
            metadata=ConcurrencyLimitLeaseMetadata(slots=2),
        )

        async with Docket(name=f"test-{uuid4()}", url="memory://") as docket:
            docket.register(revoke_expired_lease)

            await monitor_expired_leases(
                docket=docket,
                lease_storage=lease_storage,
            )
            await monitor_expired_leases(
                docket=docket,
                lease_storage=lease_storage,
            )

            snapshot = await docket.snapshot()
            assert snapshot.total_tasks == 1
