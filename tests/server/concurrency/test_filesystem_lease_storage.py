import asyncio
import json
import multiprocessing
import tempfile
from datetime import datetime, timedelta, timezone
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Literal
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from prefect.locking import _filelock
from prefect.server.concurrency.lease_storage import ConcurrencyLimitLeaseMetadata
from prefect.server.concurrency.lease_storage.filesystem import (
    ConcurrencyLeaseStorage,
)
from prefect.types._concurrency import ConcurrencyLeaseHolder


def _update_index_in_process(
    storage_path: Path,
    operation: str,
    lease_id: UUID | None,
    pause_after_read: bool,
    connection: Connection,
) -> None:
    """Expose a read or lock contention so the parent can order two writers."""
    storage = ConcurrencyLeaseStorage(storage_path)
    original_load = storage._load_expiration_index
    original_write_lock = _filelock._write_lock
    reported_contention = False

    async def load_index() -> dict[str, str]:
        index = await original_load()
        connection.send("read")
        if pause_after_read:
            assert await asyncio.to_thread(connection.recv) == "continue"
        return index

    def write_lock(path: Path) -> None:
        nonlocal reported_contention
        try:
            original_write_lock(path)
        except FileExistsError:
            if not reported_contention:
                connection.send("blocked")
                reported_contention = True
            raise

    async def update() -> None:
        if operation == "create":
            await storage.create_lease([uuid4()], timedelta(minutes=5))
        elif operation == "renew":
            assert lease_id is not None
            assert await storage.renew_lease(lease_id, timedelta(minutes=5))
        else:
            assert lease_id is not None
            await storage.revoke_lease(lease_id)

    with (
        patch.object(storage, "_load_expiration_index", load_index),
        patch.object(_filelock, "_write_lock", write_lock),
    ):
        asyncio.run(update())
    connection.close()


def _receive_process_message(connection: Connection) -> str:
    # This timeout only bounds a broken worker; it does not order the race.
    assert connection.poll(30), "Lease writer did not reach its checkpoint"
    return connection.recv()


class TestFilesystemConcurrencyLeaseStorage:
    @pytest.fixture
    def temp_dir(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            yield Path(temp_dir)

    @pytest.fixture
    def storage(self, temp_dir: Path) -> ConcurrencyLeaseStorage:
        return ConcurrencyLeaseStorage(storage_path=temp_dir)

    @pytest.fixture
    def sample_resource_ids(self) -> list[UUID]:
        return [uuid4(), uuid4()]

    @pytest.fixture
    def sample_metadata(self) -> ConcurrencyLimitLeaseMetadata:
        return ConcurrencyLimitLeaseMetadata(slots=5)

    @pytest.fixture
    def sample_metadata_with_holder(self) -> ConcurrencyLimitLeaseMetadata:
        return ConcurrencyLimitLeaseMetadata(
            slots=3,
            holder=ConcurrencyLeaseHolder(type="task_run", id=uuid4()),
        )

    async def test_create_lease_without_metadata(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        ttl = timedelta(minutes=5)
        lease = await storage.create_lease(sample_resource_ids, ttl)

        assert lease.resource_ids == sample_resource_ids
        assert lease.metadata is None

        # Verify lease file was created (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 1

    async def test_create_lease_with_metadata(
        self,
        storage: ConcurrencyLeaseStorage,
        sample_resource_ids: list[UUID],
        sample_metadata: ConcurrencyLimitLeaseMetadata,
    ):
        ttl = timedelta(minutes=5)
        lease = await storage.create_lease(sample_resource_ids, ttl, sample_metadata)

        assert lease.resource_ids == sample_resource_ids
        assert lease.metadata == sample_metadata

        # Verify lease file was created with correct data (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 1

        with open(lease_files[0], "r") as f:
            data = json.load(f)

        assert data["metadata"]["slots"] == 5
        assert len(data["resource_ids"]) == 2

    async def test_create_lease_with_holder(
        self,
        storage: ConcurrencyLeaseStorage,
        sample_resource_ids: list[UUID],
        sample_metadata_with_holder: ConcurrencyLimitLeaseMetadata,
    ):
        ttl = timedelta(minutes=5)
        lease = await storage.create_lease(
            sample_resource_ids, ttl, sample_metadata_with_holder
        )

        assert lease.resource_ids == sample_resource_ids
        assert lease.metadata is not None
        assert lease.metadata == sample_metadata_with_holder
        assert lease.metadata.holder is not None
        assert lease.metadata.holder.model_dump() == {
            "type": "task_run",
            "id": lease.metadata.holder.id,
        }

        # Verify lease file was created with correct data
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 1

        with open(lease_files[0], "r") as f:
            data = json.load(f)

        assert data["metadata"]["slots"] == 3
        assert data["metadata"]["holder"] == {
            "type": "task_run",
            "id": str(lease.metadata.holder.id),
        }

    async def test_read_lease_existing(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)

        # Get the lease ID from the file (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        lease_id = UUID(lease_files[0].stem)

        read_lease = await storage.read_lease(lease_id)

        assert read_lease is not None
        assert read_lease.resource_ids == sample_resource_ids
        assert read_lease.metadata is None

    async def test_read_lease_with_holder(
        self,
        storage: ConcurrencyLeaseStorage,
        sample_resource_ids: list[UUID],
        sample_metadata_with_holder: ConcurrencyLimitLeaseMetadata,
    ):
        ttl = timedelta(minutes=5)
        created_lease = await storage.create_lease(
            sample_resource_ids, ttl, sample_metadata_with_holder
        )

        read_lease = await storage.read_lease(created_lease.id)

        assert read_lease is not None
        assert read_lease.resource_ids == sample_resource_ids
        assert read_lease.metadata is not None
        assert read_lease.metadata.slots == 3
        assert read_lease.metadata.holder is not None
        assert read_lease.metadata.holder.model_dump() == {
            "type": "task_run",
            "id": read_lease.metadata.holder.id,
        }

    async def test_read_lease_non_existing(self, storage: ConcurrencyLeaseStorage):
        non_existing_id = uuid4()
        lease = await storage.read_lease(non_existing_id)
        assert lease is None

    async def test_read_lease_expired(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        # Create an expired lease
        expired_ttl = timedelta(seconds=-1)
        await storage.create_lease(sample_resource_ids, expired_ttl)

        # Get the lease ID from the file (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        lease_id = UUID(lease_files[0].stem)

        # Reading should return return the lease
        read_lease = await storage.read_lease(lease_id)
        assert read_lease is not None
        assert read_lease.expiration < datetime.now(timezone.utc)

    async def test_read_lease_corrupted_file(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        # Create a valid lease first
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)

        # Get the lease ID and corrupt the file (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        lease_id = UUID(lease_files[0].stem)

        with open(lease_files[0], "w") as f:
            f.write("invalid json content")

        # Reading should return None and clean up the corrupted file
        read_lease = await storage.read_lease(lease_id)
        assert read_lease is None

        # File should be cleaned up (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 0

    async def test_renew_lease(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)

        # Get the lease ID and original expiration (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        lease_id = UUID(lease_files[0].stem)

        with open(lease_files[0], "r") as f:
            original_data = json.load(f)
        original_expiration = datetime.fromisoformat(original_data["expiration"])

        # Renew the lease
        new_ttl = timedelta(minutes=10)
        renewed = await storage.renew_lease(lease_id, new_ttl)

        assert renewed is True

        # Check that expiration was updated
        with open(lease_files[0], "r") as f:
            updated_data = json.load(f)
        new_expiration = datetime.fromisoformat(updated_data["expiration"])

        assert new_expiration > original_expiration

    async def test_renew_lease_non_existing(self, storage: ConcurrencyLeaseStorage):
        non_existing_id = uuid4()
        renewed = await storage.renew_lease(non_existing_id, timedelta(minutes=5))
        assert renewed is False

    async def test_renew_lease_corrupted_file(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        # Create a valid lease first
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)

        # Get the lease ID and corrupt the file (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        lease_id = UUID(lease_files[0].stem)

        with open(lease_files[0], "w") as f:
            f.write("invalid json content")

        # Renewing should clean up the corrupted file and return False
        renewed = await storage.renew_lease(lease_id, timedelta(minutes=10))
        assert renewed is False

        # File should be cleaned up (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 0

    async def test_revoke_lease(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)

        # Verify file exists (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 1
        lease_id = UUID(lease_files[0].stem)

        # Release the lease
        await storage.revoke_lease(lease_id)

        # File should be deleted (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 0

    async def test_revoke_lease_non_existing(self, storage: ConcurrencyLeaseStorage):
        non_existing_id = uuid4()
        # Should not raise an exception
        await storage.revoke_lease(non_existing_id)

    async def test_read_expired_lease_ids_no_expired(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)

        expired_ids = await storage.read_expired_lease_ids()
        assert expired_ids == []

    async def test_read_expired_lease_ids_with_expired(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        expired_ttl = timedelta(seconds=-1)
        await storage.create_lease(sample_resource_ids, expired_ttl)

        expired_ids = await storage.read_expired_lease_ids()
        assert len(expired_ids) == 1

        # Verify the lease ID is correct
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 1
        expected_lease_id = UUID(lease_files[0].stem)
        assert expired_ids[0] == expected_lease_id

    async def test_read_expired_lease_ids_with_limit(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        expired_ttl = timedelta(seconds=-1)
        await storage.create_lease(sample_resource_ids, expired_ttl)
        await storage.create_lease(sample_resource_ids, expired_ttl)
        await storage.create_lease(sample_resource_ids, expired_ttl)

        expired_ids = await storage.read_expired_lease_ids(limit=2)
        assert len(expired_ids) == 2

    async def test_read_expired_lease_ids_mixed_expiration(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        expired_ttl = timedelta(seconds=-1)
        valid_ttl = timedelta(minutes=5)

        await storage.create_lease(sample_resource_ids, expired_ttl)
        await storage.create_lease(sample_resource_ids, valid_ttl)
        await storage.create_lease(sample_resource_ids, expired_ttl)

        expired_ids = await storage.read_expired_lease_ids()
        assert len(expired_ids) == 2

    async def test_read_expired_lease_ids_corrupted_files(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        # Create a valid lease and a corrupted file
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)

        # Create a corrupted file
        corrupted_file = storage.storage_path / f"{uuid4()}.json"
        with open(corrupted_file, "w") as f:
            f.write("invalid json content")

        # Should return no expired leases (corrupted files are ignored)
        expired_ids = await storage.read_expired_lease_ids()
        assert expired_ids == []

        # Corrupted file still exists (only cleaned up when accessed)
        assert corrupted_file.exists()

    async def test_storage_path_creation(self, temp_dir: Path):
        # Test that storage path is created only when needed
        storage_path = temp_dir / "nested" / "path"
        assert not storage_path.exists()

        # Creating the storage instance should not create the directory
        storage = ConcurrencyLeaseStorage(storage_path=storage_path)
        assert not storage_path.exists()

        # Creating a lease should create the directory
        sample_resource_ids = [uuid4(), uuid4()]
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)
        assert storage_path.exists()
        assert storage_path.is_dir()

    async def test_multiple_leases_persistence(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        # Create multiple leases
        ttl = timedelta(minutes=5)
        await storage.create_lease(sample_resource_ids, ttl)
        await storage.create_lease(sample_resource_ids, ttl)
        await storage.create_lease(sample_resource_ids, ttl)

        # Verify all files exist (excluding expiration index)
        lease_files = [
            f
            for f in storage.storage_path.glob("*.json")
            if f.name != "expirations.json"
        ]
        assert len(lease_files) == 3

        # Verify we can read all leases
        lease_ids = [UUID(f.stem) for f in lease_files]
        for lease_id in lease_ids:
            read_lease = await storage.read_lease(lease_id)
            assert read_lease is not None
            assert read_lease.resource_ids == sample_resource_ids

    async def test_list_holders_for_limit_empty(self, storage: ConcurrencyLeaseStorage):
        limit_id = uuid4()
        holders = await storage.list_holders_for_limit(limit_id)
        assert holders == []

    async def test_list_holders_for_limit_no_holders(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        # Create a lease without a holder
        ttl = timedelta(minutes=5)
        metadata = ConcurrencyLimitLeaseMetadata(slots=2)
        await storage.create_lease(sample_resource_ids, ttl, metadata)

        holders = await storage.list_holders_for_limit(sample_resource_ids[0])
        assert holders == []

    async def test_list_holders_for_limit_with_holders(
        self, storage: ConcurrencyLeaseStorage
    ):
        limit_id = uuid4()

        # Create leases with different holders
        holder1 = ConcurrencyLeaseHolder(type="task_run", id=uuid4())
        holder2 = ConcurrencyLeaseHolder(type="flow_run", id=uuid4())

        metadata1 = ConcurrencyLimitLeaseMetadata(slots=2, holder=holder1)
        metadata2 = ConcurrencyLimitLeaseMetadata(slots=1, holder=holder2)

        ttl = timedelta(minutes=5)
        await storage.create_lease([limit_id], ttl, metadata1)
        await storage.create_lease([limit_id], ttl, metadata2)

        # Create a lease for a different limit to ensure it's not included
        other_limit_id = uuid4()
        metadata3 = ConcurrencyLimitLeaseMetadata(
            slots=1, holder=ConcurrencyLeaseHolder(type="task_run", id=uuid4())
        )
        await storage.create_lease([other_limit_id], ttl, metadata3)

        holders_with_leases = await storage.list_holders_for_limit(limit_id)
        assert len(holders_with_leases) == 2
        holders = [holder for _, holder in holders_with_leases]

        assert holder1 in holders
        assert holder2 in holders

    async def test_list_holders_for_limit_expired_leases(
        self, storage: ConcurrencyLeaseStorage
    ):
        limit_id = uuid4()

        # Create an expired lease with a holder
        expired_ttl = timedelta(seconds=-1)
        holder = ConcurrencyLeaseHolder(type="task_run", id=uuid4())
        metadata = ConcurrencyLimitLeaseMetadata(slots=1, holder=holder)
        await storage.create_lease([limit_id], expired_ttl, metadata)

        # Create an active lease with a holder
        active_ttl = timedelta(minutes=5)
        active_holder = ConcurrencyLeaseHolder(type="flow_run", id=uuid4())
        active_metadata = ConcurrencyLimitLeaseMetadata(slots=1, holder=active_holder)
        active_lease = await storage.create_lease(
            [limit_id], active_ttl, active_metadata
        )

        holders = await storage.list_holders_for_limit(limit_id)
        assert len(holders) == 1
        lease_id, holder = holders[0]
        assert lease_id == active_lease.id
        assert holder == active_holder

    async def test_read_active_lease_ids_with_pagination(
        self, storage: ConcurrencyLeaseStorage
    ):
        # Create 10 active leases
        active_ttl = timedelta(minutes=5)
        lease_ids: list[UUID] = []
        for _ in range(10):
            lease = await storage.create_lease([uuid4()], active_ttl)
            lease_ids.append(lease.id)

        # Test getting first page
        first_page = await storage.read_active_lease_ids(limit=3, offset=0)
        assert len(first_page) == 3
        assert all(lid in lease_ids for lid in first_page)

        # Test getting second page
        second_page = await storage.read_active_lease_ids(limit=3, offset=3)
        assert len(second_page) == 3
        assert all(lid in lease_ids for lid in second_page)

        # Ensure no overlap between pages
        assert set(first_page).isdisjoint(set(second_page))

        # Test getting third page
        third_page = await storage.read_active_lease_ids(limit=3, offset=6)
        assert len(third_page) == 3
        assert all(lid in lease_ids for lid in third_page)

        # Test getting partial last page
        fourth_page = await storage.read_active_lease_ids(limit=3, offset=9)
        assert len(fourth_page) == 1
        assert all(lid in lease_ids for lid in fourth_page)

        # Test offset beyond available items
        empty_page = await storage.read_active_lease_ids(limit=3, offset=100)
        assert empty_page == []

    async def test_read_active_lease_ids_default_pagination(
        self, storage: ConcurrencyLeaseStorage
    ):
        # Create 150 active leases (more than default limit)
        active_ttl = timedelta(minutes=5)
        lease_ids: list[UUID] = []
        for _ in range(150):
            lease = await storage.create_lease([uuid4()], active_ttl)
            lease_ids.append(lease.id)

        # Test default limit of 100
        default_page = await storage.read_active_lease_ids()
        assert len(default_page) == 100
        assert all(lid in lease_ids for lid in default_page)

        # Test with offset
        offset_page = await storage.read_active_lease_ids(offset=100)
        assert len(offset_page) == 50  # remaining leases
        assert all(lid in lease_ids for lid in offset_page)

        # Ensure no overlap with first page
        assert set(default_page).isdisjoint(set(offset_page))

    async def test_atomic_write_produces_valid_json(
        self, storage: ConcurrencyLeaseStorage, temp_dir: Path
    ):
        """Test that _atomic_write_json produces valid, readable JSON files."""
        test_file = temp_dir / "test_atomic.json"
        test_data = {"key": "value", "nested": {"a": 1, "b": [1, 2, 3]}}

        storage._atomic_write_json(test_file, test_data)

        # Verify file exists and contains valid JSON
        assert test_file.exists()
        with open(test_file, "r") as f:
            loaded_data = json.load(f)
        assert loaded_data == test_data

    async def test_atomic_write_no_temp_files_left_behind(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        """Test that no temporary files are left behind after lease operations."""
        ttl = timedelta(minutes=5)

        # Create multiple leases
        for _ in range(5):
            await storage.create_lease(sample_resource_ids, ttl)

        # Check for any temp files (they start with .lease_ and end with .tmp)
        temp_files = list(storage.storage_path.glob(".lease_*.tmp"))
        assert len(temp_files) == 0, f"Found leftover temp files: {temp_files}"

    async def test_atomic_write_overwrites_existing_file(
        self, storage: ConcurrencyLeaseStorage, temp_dir: Path
    ):
        """Test that _atomic_write_json correctly overwrites existing files."""
        test_file = temp_dir / "test_overwrite.json"

        # Write initial data
        initial_data = {"version": 1}
        storage._atomic_write_json(test_file, initial_data)

        # Overwrite with new data
        new_data = {"version": 2, "extra": "field"}
        storage._atomic_write_json(test_file, new_data)

        # Verify file contains new data
        with open(test_file, "r") as f:
            loaded_data = json.load(f)
        assert loaded_data == new_data

    async def test_atomic_write_cleans_up_temp_on_error(
        self, storage: ConcurrencyLeaseStorage, temp_dir: Path
    ):
        """Test that temp files are cleaned up when an error occurs during write."""
        test_file = temp_dir / "test_error.json"

        # Create an object that will fail JSON serialization
        class NonSerializable:
            pass

        non_serializable_data = {"bad": NonSerializable()}

        # Attempt to write non-serializable data
        with pytest.raises(TypeError):
            storage._atomic_write_json(test_file, non_serializable_data)

        # Verify no temp files are left behind
        temp_files = list(temp_dir.glob(".lease_*.tmp"))
        assert len(temp_files) == 0, f"Found leftover temp files: {temp_files}"

        # Verify target file was not created
        assert not test_file.exists()

    async def test_renew_lease_no_temp_files_left_behind(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        """Test that renewing leases doesn't leave temp files behind."""
        ttl = timedelta(minutes=5)
        lease = await storage.create_lease(sample_resource_ids, ttl)

        # Renew the lease multiple times
        for _ in range(5):
            await storage.renew_lease(lease.id, ttl)

        # Check for any temp files
        temp_files = list(storage.storage_path.glob(".lease_*.tmp"))
        assert len(temp_files) == 0, f"Found leftover temp files: {temp_files}"

    async def test_expiration_index_atomic_write(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        """Test that expiration index updates use atomic writes."""
        ttl = timedelta(minutes=5)

        # Create multiple leases to trigger multiple index updates
        lease_ids = []
        for _ in range(5):
            lease = await storage.create_lease(sample_resource_ids, ttl)
            lease_ids.append(lease.id)

        # Verify expiration index exists and is valid JSON
        expiration_file = storage.storage_path / "expirations.json"
        assert expiration_file.exists()

        with open(expiration_file, "r") as f:
            index_data = json.load(f)

        # Verify all lease IDs are in the index
        for lease_id in lease_ids:
            assert str(lease_id) in index_data

        # Verify no temp files left behind
        temp_files = list(storage.storage_path.glob(".lease_*.tmp"))
        assert len(temp_files) == 0

    @pytest.mark.parametrize(
        "operations", [("create", "create"), ("renew", "renew"), ("renew", "revoke")]
    )
    async def test_processes_preserve_expiration_index(
        self,
        storage: ConcurrencyLeaseStorage,
        sample_resource_ids: list[UUID],
        operations: tuple[str, str],
    ):
        """Writers in separate processes must not overwrite each other's entries."""
        lease_ids: list[UUID | None] = [None, None]
        if operations[0] != "create":
            lease_ids = [
                (
                    await storage.create_lease(
                        sample_resource_ids, timedelta(seconds=-1)
                    )
                ).id
                for _ in range(2)
            ]

        context = multiprocessing.get_context("spawn")
        connections = [context.Pipe() for _ in range(2)]
        processes = [
            context.Process(
                target=_update_index_in_process,
                args=(storage.storage_path, operation, lease_id, i == 0, child),
            )
            for i, (operation, lease_id, (_, child)) in enumerate(
                zip(operations, lease_ids, connections)
            )
        ]
        try:
            processes[0].start()
            assert (
                await asyncio.to_thread(_receive_process_message, connections[0][0])
                == "read"
            )
            processes[1].start()
            # With locking the second writer is blocked. Without locking it has
            # read the same old snapshot. Either checkpoint deterministically
            # puts the second writer inside the first writer's update window.
            assert await asyncio.to_thread(
                _receive_process_message, connections[1][0]
            ) in {"blocked", "read"}
            connections[0][0].send("continue")
            for process in processes:
                await asyncio.to_thread(process.join, 30)
                assert process.exitcode == 0
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    await asyncio.to_thread(process.join, 10)
                process.close()
            for parent, child in connections:
                parent.close()
                child.close()

        index = await storage._load_expiration_index()
        expected_count = 1 if operations[1] == "revoke" else 2
        assert len(index) == expected_count
        lease_files = list(storage.storage_path.glob("*.json"))
        assert len(lease_files) == expected_count + 1  # includes the index
        for lease_file in lease_files:
            if lease_file.name == "expirations.json":
                continue
            lease = await storage.read_lease(UUID(lease_file.stem))
            assert lease is not None
            assert index[str(lease.id)] == lease.expiration.isoformat()
        assert len(await storage.read_active_lease_ids()) == expected_count
        assert await storage.read_expired_lease_ids() == []

    @pytest.mark.parametrize("error", [OSError, asyncio.CancelledError])
    async def test_failed_index_update_releases_lock(
        self,
        storage: ConcurrencyLeaseStorage,
        sample_resource_ids: list[UUID],
        monkeypatch: pytest.MonkeyPatch,
        error: type[BaseException],
    ):
        """A failed or cancelled writer must not block another storage instance."""
        lease = await storage.create_lease(sample_resource_ids, timedelta(seconds=-1))

        async def fail_load() -> dict[str, str]:
            raise error()

        with monkeypatch.context() as patcher:
            patcher.setattr(storage, "_load_expiration_index", fail_load)
            with pytest.raises(error):
                await storage.renew_lease(lease.id, timedelta(minutes=5))

        other = ConcurrencyLeaseStorage(storage.storage_path)
        assert await asyncio.wait_for(
            other.renew_lease(lease.id, timedelta(minutes=10)), timeout=5
        )
        assert await other.read_active_lease_ids() == [lease.id]
        assert await other.read_expired_lease_ids() == []

    @pytest.mark.parametrize("operation", ["renew", "shorten", "revoke"])
    async def test_index_repair_preserves_intervening_update(
        self,
        storage: ConcurrencyLeaseStorage,
        sample_resource_ids: list[UUID],
        monkeypatch: pytest.MonkeyPatch,
        operation: Literal["renew", "shorten", "revoke"],
    ):
        """Repair must not undo a renewal or recreate an entry removed after scan."""
        lease = await storage.create_lease(sample_resource_ids, timedelta(minutes=5))
        storage._save_expiration_index(
            {
                str(lease.id): (
                    datetime.now(timezone.utc) - timedelta(minutes=1)
                ).isoformat()
            }
        )
        other = ConcurrencyLeaseStorage(storage.storage_path)
        original_repair = storage._repair_expiration_index

        async def update_before_repair(
            repairs: dict[UUID, tuple[str, datetime]],
        ) -> None:
            if operation == "renew":
                assert await other.renew_lease(lease.id, timedelta(minutes=10))
            elif operation == "shorten":
                assert await other.renew_lease(lease.id, timedelta(minutes=1))
            else:
                await other.revoke_lease(lease.id)
            await original_repair(repairs)

        monkeypatch.setattr(storage, "_repair_expiration_index", update_before_repair)
        assert await storage.read_expired_lease_ids() == []
        current = await other.read_lease(lease.id)
        index = await other._load_expiration_index()
        if operation in ("renew", "shorten"):
            assert current is not None
            if operation == "renew":
                assert current.expiration > lease.expiration
            else:
                assert current.expiration < lease.expiration
            assert index[str(lease.id)] == current.expiration.isoformat()
            assert await other.read_active_lease_ids() == [lease.id]
        else:
            assert current is None
            assert index == {}
            assert await other.read_active_lease_ids() == []

    async def test_read_expired_lease_ids_ignores_stale_index_entry(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        """A live lease with a stale index entry is not reported as expired."""
        lease = await storage.create_lease(sample_resource_ids, timedelta(minutes=5))

        stale_expiration = datetime.now(timezone.utc) - timedelta(minutes=1)
        storage._save_expiration_index(
            {str(lease.id): stale_expiration.isoformat()},
        )

        assert await storage.read_expired_lease_ids() == []

        # The index entry is repaired from the lease file
        index = await storage._load_expiration_index()
        assert index[str(lease.id)] == lease.expiration.isoformat()

    async def test_read_expired_lease_ids_repairs_stale_entries_in_one_write(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        """Stale entries are repaired together instead of one write per lease."""
        leases = [
            await storage.create_lease(sample_resource_ids, timedelta(minutes=5))
            for _ in range(3)
        ]

        stale_expiration = datetime.now(timezone.utc) - timedelta(minutes=1)
        storage._save_expiration_index(
            {str(lease.id): stale_expiration.isoformat() for lease in leases}
        )

        writes = 0
        original_save = storage._save_expiration_index

        def counting_save(index: dict[str, str]) -> None:
            nonlocal writes
            writes += 1
            original_save(index)

        storage._save_expiration_index = counting_save

        assert await storage.read_expired_lease_ids() == []

        storage._save_expiration_index = original_save

        assert writes == 1

        index = await storage._load_expiration_index()
        for lease in leases:
            assert index[str(lease.id)] == lease.expiration.isoformat()

    async def test_read_expired_lease_ids_skips_naive_index_entry(
        self, storage: ConcurrencyLeaseStorage, sample_resource_ids: list[UUID]
    ):
        """A timezone-naive index entry must not stop the scan."""
        expired = await storage.create_lease(sample_resource_ids, timedelta(seconds=-1))

        index = await storage._load_expiration_index()
        index[str(uuid4())] = (
            (datetime.now(timezone.utc) - timedelta(minutes=1))
            .replace(tzinfo=None)
            .isoformat()
        )
        storage._save_expiration_index(index)

        assert await storage.read_expired_lease_ids() == [expired.id]

    async def test_read_expired_lease_ids_reports_orphaned_index_entry(
        self, storage: ConcurrencyLeaseStorage
    ):
        """An index entry without a lease file is reported so it gets cleaned up."""
        orphan_id = uuid4()
        expired = datetime.now(timezone.utc) - timedelta(minutes=1)
        storage._save_expiration_index({str(orphan_id): expired.isoformat()})

        assert await storage.read_expired_lease_ids() == [orphan_id]

    async def test_mark_lease_repossessed_persists_and_prunes_expired(
        self, storage: ConcurrencyLeaseStorage
    ):
        """Repossessed lease markers persist across storage instances and drop expired entries."""
        lease_id = uuid4()
        stale_id = uuid4()
        expired = datetime.now(timezone.utc) - timedelta(seconds=1)
        storage._atomic_write_json(
            storage.storage_path / "repossessed.json",
            {str(stale_id): expired.isoformat(), "corrupt": "not-a-date"},
        )

        assert not await storage.is_lease_repossessed(stale_id)
        await storage.mark_lease_repossessed(lease_id)

        other_instance = ConcurrencyLeaseStorage(storage_path=storage.storage_path)
        assert await other_instance.is_lease_repossessed(lease_id)
        assert not await other_instance.is_lease_repossessed(stale_id)
        assert not await other_instance.is_lease_repossessed(uuid4())
        assert set(await other_instance._load_repossessed_index()) == {str(lease_id)}

        # Repeated reads hit the stat cache and reflect updates written by other instances.
        second_id = uuid4()
        await storage.mark_lease_repossessed(second_id)
        assert await other_instance.is_lease_repossessed(second_id)

    async def test_read_and_renew_handle_concurrent_unlink(
        self,
        storage: ConcurrencyLeaseStorage,
        sample_resource_ids: list[UUID],
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Concurrent lease unlink between exists() and open() must return None/False instead of raising."""
        lease = await storage.create_lease(sample_resource_ids, timedelta(minutes=5))
        lease_file = storage._lease_file_path(lease.id)

        original_is_repossessed = storage.is_lease_repossessed

        async def unlink_during_check(
            lease_id: UUID, *, use_cache: bool = True
        ) -> bool:
            lease_file.unlink(missing_ok=True)
            return await original_is_repossessed(lease_id, use_cache=use_cache)

        monkeypatch.setattr(storage, "is_lease_repossessed", unlink_during_check)
        assert await storage.read_lease(lease.id) is None

        lease2 = await storage.create_lease(sample_resource_ids, timedelta(minutes=5))
        lease_file2 = storage._lease_file_path(lease2.id)

        async def unlink_before_open(lease_id: UUID, *, use_cache: bool = True) -> bool:
            lease_file2.unlink(missing_ok=True)
            return False

        monkeypatch.setattr(storage, "is_lease_repossessed", unlink_before_open)
        assert await storage.renew_lease(lease2.id, timedelta(minutes=5)) is False
