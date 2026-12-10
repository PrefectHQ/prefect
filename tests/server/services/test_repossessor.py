import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from docket import Docket
from sqlalchemy.ext.asyncio import AsyncSession

from prefect.server.concurrency.lease_storage import ConcurrencyLimitLeaseMetadata
from prefect.server.concurrency.lease_storage.filesystem import (
    ConcurrencyLeaseStorage as FileSystemConcurrencyLeaseStorage,
)
from prefect.server.concurrency.lease_storage.memory import (
    ConcurrencyLeaseStorage,
)
from prefect.server.database import orm_models
from prefect.server.database.dependencies import provide_database_interface
from prefect.server.models.concurrency_limits_v2 import (
    bulk_increment_active_slots,
    bulk_read_concurrency_limits,
    create_concurrency_limit,
)
from prefect.server.schemas.core import ConcurrencyLimitV2
from prefect.server.services.repossessor import (
    monitor_expired_leases,
    revoke_expired_lease,
)
from prefect.server.utilities.leasing import ResourceLease

pytestmark = pytest.mark.clear_db


class ExpectedDuplicateLeaseReaperRace(AssertionError):
    """Duplicate reapers consumed replacement capacity."""


class TestRevokeExpiredLease:
    @pytest.fixture
    def lease_storage(self):
        """Create a fresh concurrency lease storage for testing"""
        storage = ConcurrencyLeaseStorage()
        storage.leases.clear()
        storage.expirations.clear()
        storage.repossessed_leases.clear()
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

    @pytest.mark.xfail(
        strict=True,
        raises=ExpectedDuplicateLeaseReaperRace,
        reason="Duplicate queued reapers can decrement replacement capacity",
    )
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

        limits = await bulk_read_concurrency_limits(session, [concurrency_limit.name])
        replacement = await original_read_lease(replacement_lease.id)
        if replacement is None or limits[0].active_slots != 1:
            raise ExpectedDuplicateLeaseReaperRace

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

    async def test_revoke_expired_lease_commit_failure_preserves_lease_for_retry(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A failed commit must leave the lease and repossessed marker untouched so retry reclaims the slot."""
        limit_name = concurrency_limit.name
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()

        lease = await lease_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        db = provide_database_interface()
        original_session_context = db.session_context

        @asynccontextmanager
        async def failing_commit_session_context(*args, **kwargs):
            async with original_session_context(*args, **kwargs) as tx_session:
                yield tx_session
                await tx_session.rollback()
                raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(db, "session_context", failing_commit_session_context)

        with pytest.raises(RuntimeError, match="simulated commit failure"):
            await revoke_expired_lease(
                lease.id,
                db=db,
                lease_storage=lease_storage,
            )

        assert await lease_storage.read_lease(lease.id) is not None
        assert not await lease_storage.is_lease_repossessed(lease.id)
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 1

        # Once the database recovers, retrying reclaims the slot and marks the lease.
        monkeypatch.setattr(db, "session_context", original_session_context)
        await revoke_expired_lease(
            lease.id,
            db=db,
            lease_storage=lease_storage,
        )

        assert await lease_storage.read_lease(lease.id) is None
        assert await lease_storage.is_lease_repossessed(lease.id)
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 0

    async def test_revoke_expired_lease_post_commit_revoke_failure_is_retry_safe(
        self,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        """If revoke_lease fails after commit, retry must clean up without decrementing a replacement slot."""
        fs_storage = FileSystemConcurrencyLeaseStorage(storage_path=tmp_path)
        limit_name = concurrency_limit.name
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()

        lease_a = await fs_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        original_revoke = fs_storage.revoke_lease

        async def failing_revoke(lease_id: UUID) -> None:
            raise OSError("simulated unlink failure")

        monkeypatch.setattr(fs_storage, "revoke_lease", failing_revoke)
        db = provide_database_interface()

        with pytest.raises(OSError, match="simulated unlink failure"):
            await revoke_expired_lease(lease_a.id, db=db, lease_storage=fs_storage)

        # Decrement committed and marker was written, even though the lease file remains.
        assert await fs_storage.read_lease(lease_a.id) is not None
        assert await fs_storage.is_lease_repossessed(lease_a.id)
        assert not await fs_storage.renew_lease(lease_a.id, timedelta(minutes=5))
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 0

        # A replacement run legitimately acquires the freed slot before retry runs.
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()
        lease_b = await fs_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(minutes=5),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        # Retrying revokes the stale lease file without decrementing lease_b's slot.
        monkeypatch.setattr(fs_storage, "revoke_lease", original_revoke)
        await revoke_expired_lease(lease_a.id, db=db, lease_storage=fs_storage)

        assert await fs_storage.read_lease(lease_a.id) is None
        assert await fs_storage.read_lease(lease_b.id) is not None
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 1

    async def test_revoke_expired_lease_mark_failure_rolls_back_decrement(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """If mark_lease_repossessed fails, the SQL decrement must roll back so retry is safe."""
        limit_name = concurrency_limit.name
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()

        lease = await lease_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        original_mark = lease_storage.mark_lease_repossessed

        async def failing_mark(lease_id: UUID) -> None:
            raise OSError("simulated marker write failure")

        monkeypatch.setattr(lease_storage, "mark_lease_repossessed", failing_mark)
        db = provide_database_interface()

        with pytest.raises(OSError, match="simulated marker write failure"):
            await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)

        assert await lease_storage.read_lease(lease.id) is not None
        assert not await lease_storage.is_lease_repossessed(lease.id)
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 1

        monkeypatch.setattr(lease_storage, "mark_lease_repossessed", original_mark)
        await revoke_expired_lease(lease.id, db=db, lease_storage=lease_storage)

        assert await lease_storage.read_lease(lease.id) is None
        assert await lease_storage.is_lease_repossessed(lease.id)
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 0

    async def test_revoke_expired_lease_without_marker_support_rolls_back_on_revoke_error(
        self,
        lease_storage: ConcurrencyLeaseStorage,
        concurrency_limit: orm_models.ConcurrencyLimitV2,
        session: AsyncSession,
    ):
        """Storages without repossession markers (e.g. Redis) keep transactional rollback on revoke errors."""
        limit_name = concurrency_limit.name
        await bulk_increment_active_slots(session, [concurrency_limit.id], 1)
        await session.commit()

        lease = await lease_storage.create_lease(
            resource_ids=[concurrency_limit.id],
            ttl=timedelta(seconds=-1),
            metadata=ConcurrencyLimitLeaseMetadata(slots=1),
        )

        class LegacyStorageWrapper:
            def __init__(self, inner: ConcurrencyLeaseStorage):
                self._inner = inner
                self.fail_revoke = True

            async def read_lease(
                self, lease_id: UUID
            ) -> ResourceLease[ConcurrencyLimitLeaseMetadata] | None:
                return await self._inner.read_lease(lease_id)

            async def revoke_lease(self, lease_id: UUID) -> None:
                if self.fail_revoke:
                    raise RuntimeError("simulated redis error")
                await self._inner.revoke_lease(lease_id)

        legacy_storage = LegacyStorageWrapper(lease_storage)
        db = provide_database_interface()

        with pytest.raises(RuntimeError, match="simulated redis error"):
            await revoke_expired_lease(
                lease.id,
                db=db,
                lease_storage=legacy_storage,  # type: ignore[arg-type]
            )

        assert await lease_storage.read_lease(lease.id) is not None
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 1

        legacy_storage.fail_revoke = False
        await revoke_expired_lease(
            lease.id,
            db=db,
            lease_storage=legacy_storage,  # type: ignore[arg-type]
        )

        assert await lease_storage.read_lease(lease.id) is None
        session.expire_all()
        limits = await bulk_read_concurrency_limits(session, [limit_name])
        assert limits[0].active_slots == 0


class TestMonitorExpiredLeases:
    @pytest.fixture
    def lease_storage(self):
        """Create a fresh concurrency lease storage for testing"""
        storage = ConcurrencyLeaseStorage()
        storage.leases.clear()
        storage.expirations.clear()
        storage.repossessed_leases.clear()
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

            await monitor_expired_leases(docket=docket, lease_storage=lease_storage)
            await monitor_expired_leases(docket=docket, lease_storage=lease_storage)

            snapshot = await docket.snapshot()
            assert snapshot.total_tasks == 1
