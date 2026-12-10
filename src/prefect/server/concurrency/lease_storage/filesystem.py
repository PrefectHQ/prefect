from __future__ import annotations

import json
import os
import tempfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypedDict
from uuid import UUID

import anyio

from prefect.locking._filelock import FileLock
from prefect.server.concurrency.lease_storage import (
    ConcurrencyLeaseHolder,
    ConcurrencyLimitLeaseMetadata,
)
from prefect.server.concurrency.lease_storage import (
    ConcurrencyLeaseStorage as _ConcurrencyLeaseStorage,
)
from prefect.server.utilities.leasing import ResourceLease
from prefect.settings.context import get_current_settings


class _LeaseFile(TypedDict):
    id: str
    resource_ids: list[str]
    metadata: dict[str, Any] | None
    expiration: str
    created_at: str


# shortcut: bounded file-backed retention (7d / 10k IDs); replace with durable SQL claims when claim authority lands
_REPOSSESSED_LEASE_MAXSIZE = 10_000
_REPOSSESSED_LEASE_TTL = timedelta(days=7)


class ConcurrencyLeaseStorage(_ConcurrencyLeaseStorage):
    """
    A file-based concurrency lease storage implementation that stores leases on disk.
    """

    def __init__(self, storage_path: Path | None = None):
        prefect_home = get_current_settings().home
        self.storage_path: Path = Path(
            storage_path or prefect_home / "concurrency_leases"
        )
        self._repossessed_cache: (
            tuple[tuple[int, int, int, int, int], dict[str, str]] | None
        ) = None

    def _ensure_storage_path(self) -> None:
        """Ensure the storage path exists, creating it if necessary."""
        self.storage_path.mkdir(parents=True, exist_ok=True)

    def _lease_file_path(self, lease_id: UUID) -> Path:
        return self.storage_path / f"{lease_id}.json"

    def _expiration_index_path(self) -> anyio.Path:
        return anyio.Path(self.storage_path / "expirations.json")

    def _repossessed_index_path(self) -> anyio.Path:
        return anyio.Path(self.storage_path / "repossessed.json")

    def _atomic_write_json(self, file_path: Path, data: Any) -> None:
        """
        Atomically write JSON data to a file.

        Uses write-to-temp-then-rename pattern to ensure readers never see
        partial/corrupted data, even when multiple processes write the same
        file. Note that this makes each write atomic; it does not make a
        read-modify-write of the file atomic, so callers that update part of a
        file must serialize themselves.
        """
        self._ensure_storage_path()
        # Create temp file in same directory to ensure atomic rename works
        # (rename across filesystems is not atomic)
        fd, temp_path = tempfile.mkstemp(
            dir=self.storage_path, suffix=".tmp", prefix=".lease_"
        )
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            # Atomic rename - readers will either see old file or new file,
            # never partial content
            os.replace(temp_path, file_path)
        except Exception:
            # Clean up temp file on error
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    async def _load_expiration_index(self) -> dict[str, str]:
        """Load the expiration index from disk."""
        expiration_file = self._expiration_index_path()
        if not await expiration_file.exists():
            return {}

        try:
            return json.loads(await expiration_file.read_text())
        except (json.JSONDecodeError, KeyError, ValueError):
            return {}

    def _save_expiration_index(self, index: dict[str, str]) -> None:
        """Save the expiration index to disk atomically."""
        expiration_file = Path(self._expiration_index_path())
        self._atomic_write_json(expiration_file, index)

    @asynccontextmanager
    async def _lock_expiration_index(self) -> AsyncGenerator[None, None]:
        """Serialize index writers across instances and processes sharing a directory."""
        lock = FileLock(self.storage_path / "expirations.lock")
        await lock.aacquire()
        try:
            yield
        finally:
            lock.release()

    async def _update_expiration_index(
        self, lease_id: UUID, expiration: datetime
    ) -> None:
        """Update a single lease's expiration in the index."""
        async with self._lock_expiration_index():
            index = await self._load_expiration_index()
            index[str(lease_id)] = expiration.isoformat()
            self._save_expiration_index(index)

    async def _remove_from_expiration_index(self, lease_id: UUID) -> None:
        """Remove a lease from the expiration index."""
        async with self._lock_expiration_index():
            index = await self._load_expiration_index()
            index.pop(str(lease_id), None)
            self._save_expiration_index(index)

    async def _repair_expiration_index(
        self, repairs: dict[UUID, tuple[str, datetime]]
    ) -> None:
        """
        Fix index entries that disagree with their lease files, in one write.

        Each repair carries the index value the scan read. An entry is only
        rewritten while it still holds that value, so a renewal that landed
        during the scan is never undone, whether it lengthened or shortened
        the lease. Entries that have since been removed are left removed.
        """
        async with self._lock_expiration_index():
            index = await self._load_expiration_index()
            changed = False

            for lease_id, (observed, expiration) in repairs.items():
                key = str(lease_id)
                if index.get(key) != observed:
                    continue
                index[key] = expiration.isoformat()
                changed = True

            if changed:
                self._save_expiration_index(index)

    def _serialize_lease(
        self, lease: ResourceLease[ConcurrencyLimitLeaseMetadata]
    ) -> _LeaseFile:
        metadata_dict: dict[str, Any] | None = None
        if lease.metadata:
            metadata_dict = {"slots": lease.metadata.slots}
            if lease.metadata.holder is not None:
                metadata_dict["holder"] = lease.metadata.holder.model_dump(mode="json")

        return {
            "id": str(lease.id),
            "resource_ids": [str(rid) for rid in lease.resource_ids],
            "metadata": metadata_dict,
            "expiration": lease.expiration.isoformat(),
            "created_at": lease.created_at.isoformat(),
        }

    def _deserialize_lease(
        self, data: _LeaseFile
    ) -> ResourceLease[ConcurrencyLimitLeaseMetadata]:
        lease_id = UUID(data["id"])
        resource_ids = [UUID(rid) for rid in data["resource_ids"]]
        metadata = None
        if data["metadata"]:
            metadata = ConcurrencyLimitLeaseMetadata(
                slots=data["metadata"]["slots"], holder=data["metadata"].get("holder")
            )
        expiration = datetime.fromisoformat(data["expiration"])
        created_at = datetime.fromisoformat(data["created_at"])
        lease = ResourceLease(
            id=lease_id,
            resource_ids=resource_ids,
            metadata=metadata,
            expiration=expiration,
            created_at=created_at,
        )
        return lease

    async def create_lease(
        self,
        resource_ids: list[UUID],
        ttl: timedelta,
        metadata: ConcurrencyLimitLeaseMetadata | None = None,
    ) -> ResourceLease[ConcurrencyLimitLeaseMetadata]:
        expiration = datetime.now(timezone.utc) + ttl
        lease = ResourceLease(
            resource_ids=resource_ids, metadata=metadata, expiration=expiration
        )

        lease_file = self._lease_file_path(lease.id)
        lease_data = self._serialize_lease(lease)

        # Use atomic write to prevent race conditions with concurrent readers
        self._atomic_write_json(lease_file, lease_data)

        # Update expiration index
        await self._update_expiration_index(lease.id, expiration)

        return lease

    async def read_lease(
        self, lease_id: UUID
    ) -> ResourceLease[ConcurrencyLimitLeaseMetadata] | None:
        lease_file = self._lease_file_path(lease_id)

        if not lease_file.exists():
            return None

        if await self.is_lease_repossessed(lease_id):
            return None

        try:
            with open(lease_file, "r") as f:
                lease_data = json.load(f)

            lease = self._deserialize_lease(lease_data)

            return lease
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, KeyError, ValueError):
            # Clean up corrupted lease file. With atomic writes in place,
            # corruption indicates a real issue (not a race condition),
            # so it's safe to clean up.
            lease_file.unlink(missing_ok=True)
            await self._remove_from_expiration_index(lease_id)
            return None

    async def renew_lease(self, lease_id: UUID, ttl: timedelta) -> bool:
        """
        Renew a concurrency lease by updating its expiration.

        Checks if the lease exists and updates both the lease file and index.
        The lease file is written atomically and index updates are serialized
        across processes, but these writes and revocation are not one atomic
        operation. The lease file is the authoritative expiration record.

        Args:
            lease_id: The ID of the lease to renew
            ttl: The new time-to-live duration

        Returns:
            True if the lease was renewed, False if it didn't exist
        """
        if await self.is_lease_repossessed(lease_id):
            return False

        lease_file = self._lease_file_path(lease_id)

        if not lease_file.exists():
            # Clean up any orphaned index entry
            await self._remove_from_expiration_index(lease_id)
            return False

        try:
            with open(lease_file, "r") as f:
                lease_data = json.load(f)

            # Update expiration time
            new_expiration = datetime.now(timezone.utc) + ttl
            lease_data["expiration"] = new_expiration.isoformat()

            # Use atomic write to prevent race conditions with concurrent readers
            self._atomic_write_json(lease_file, lease_data)

            # Verify under the expiration lock that the lease was not revoked or
            # repossessed during the write before publishing the new expiration.
            async with self._lock_expiration_index():
                if await self.is_lease_repossessed(lease_id, use_cache=False):
                    lease_file.unlink(missing_ok=True)
                    index = await self._load_expiration_index()
                    if index.pop(str(lease_id), None) is not None:
                        self._save_expiration_index(index)
                    return False
                if not lease_file.exists():
                    index = await self._load_expiration_index()
                    if index.pop(str(lease_id), None) is not None:
                        self._save_expiration_index(index)
                    return False
                index = await self._load_expiration_index()
                index[str(lease_id)] = new_expiration.isoformat()
                self._save_expiration_index(index)
            return True
        except FileNotFoundError:
            await self._remove_from_expiration_index(lease_id)
            return False
        except (json.JSONDecodeError, KeyError, ValueError):
            # Clean up corrupted lease file
            lease_file.unlink(missing_ok=True)
            await self._remove_from_expiration_index(lease_id)
            return False

    async def revoke_lease(self, lease_id: UUID) -> None:
        lease_file = self._lease_file_path(lease_id)
        lease_file.unlink(missing_ok=True)

        # Remove from expiration index
        await self._remove_from_expiration_index(lease_id)

    async def _load_repossessed_index(
        self, *, use_cache: bool = True
    ) -> dict[str, str]:
        repossessed_path = Path(self._repossessed_index_path())
        if use_cache:
            try:
                st = os.stat(repossessed_path)
            except FileNotFoundError:
                self._repossessed_cache = None
                return {}

            stat_key = (
                st.st_dev,
                st.st_ino,
                st.st_mtime_ns,
                st.st_ctime_ns,
                st.st_size,
            )
            if (
                st.st_ino != 0
                and self._repossessed_cache is not None
                and self._repossessed_cache[0] == stat_key
            ):
                return self._repossessed_cache[1]

        try:
            with open(repossessed_path, "r") as f:
                st = os.fstat(f.fileno())
                raw_text = f.read()
        except FileNotFoundError:
            self._repossessed_cache = None
            return {}

        try:
            data = json.loads(raw_text)
            index = data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, ValueError):
            index = {}

        if st.st_ino != 0:
            self._repossessed_cache = (
                (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size),
                index,
            )
        else:
            self._repossessed_cache = None
        return index

    @asynccontextmanager
    async def _lock_repossessed_index(self) -> AsyncGenerator[None, None]:
        lock = FileLock(self.storage_path / "repossessed.lock")
        await lock.aacquire()
        try:
            yield
        finally:
            lock.release()

    async def mark_lease_repossessed(self, lease_id: UUID) -> None:
        """Record that a lease's slots were reclaimed on expiry."""
        now = datetime.now(timezone.utc)
        expires_at = now + _REPOSSESSED_LEASE_TTL
        async with self._lock_repossessed_index():
            raw = await self._load_repossessed_index(use_cache=False)
            parsed: dict[str, datetime] = {}
            for key, value in raw.items():
                try:
                    dt = datetime.fromisoformat(value)
                    if dt > now:
                        parsed[key] = dt
                except (TypeError, ValueError):
                    continue
            parsed[str(lease_id)] = expires_at
            if len(parsed) > _REPOSSESSED_LEASE_MAXSIZE:
                # Keep the most recently expiring entries within the cap.
                sorted_items = sorted(parsed.items(), key=lambda item: item[1])
                parsed = dict(sorted_items[-_REPOSSESSED_LEASE_MAXSIZE:])
            index = {key: dt.isoformat() for key, dt in parsed.items()}
            self._atomic_write_json(Path(self._repossessed_index_path()), index)
            self._repossessed_cache = None

    async def is_lease_repossessed(
        self, lease_id: UUID, *, use_cache: bool = True
    ) -> bool:
        """Return whether a lease was already revoked on expiry."""
        index = await self._load_repossessed_index(use_cache=use_cache)
        expires_at = index.get(str(lease_id))
        if not expires_at:
            return False
        try:
            return datetime.fromisoformat(expires_at) > datetime.now(timezone.utc)
        except (TypeError, ValueError):
            return False

    async def read_active_lease_ids(
        self, limit: int = 100, offset: int = 0
    ) -> list[UUID]:
        now = datetime.now(timezone.utc)

        expiration_index = await self._load_expiration_index()

        # Collect all active leases first
        all_active: list[UUID] = []
        for lease_id_str, expiration_str in expiration_index.items():
            try:
                lease_id = UUID(lease_id_str)
                expiration = datetime.fromisoformat(expiration_str)

                if expiration > now:
                    all_active.append(lease_id)
            except (ValueError, TypeError):
                continue

        # Apply offset and limit
        return all_active[offset : offset + limit]

    async def read_expired_lease_ids(self, limit: int = 100) -> list[UUID]:
        """
        Read the IDs of expired leases.

        The index is an accelerator, not the source of truth: every candidate
        it reports is confirmed against the lease file, which holds the
        authoritative expiration. An index entry that is more pessimistic than
        its lease file is repaired instead of reported. This prevents a stale
        index timestamp from declaring a live lease expired; it does not make
        subsequent revocation atomic with renewal.
        """
        expired_leases: list[UUID] = []
        repairs: dict[UUID, tuple[str, datetime]] = {}
        now = datetime.now(timezone.utc)

        expiration_index = await self._load_expiration_index()

        for lease_id_str, expiration_str in expiration_index.items():
            if len(expired_leases) >= limit:
                break

            try:
                lease_id = UUID(lease_id_str)
                expiration = datetime.fromisoformat(expiration_str)
                if expiration >= now:
                    continue
            except (ValueError, TypeError):
                continue

            lease = await self.read_lease(lease_id)
            if lease is None:
                # The lease file is gone but the index still holds an entry for
                # it; report it so the entry gets cleaned up.
                expired_leases.append(lease_id)
                continue

            try:
                if lease.expiration < now:
                    expired_leases.append(lease_id)
                else:
                    # The lease was renewed but the index entry was not updated.
                    repairs[lease_id] = (expiration_str, lease.expiration)
            except TypeError:
                # A lease file with a timezone-naive expiration must not stop
                # the scan.
                continue

        if repairs:
            await self._repair_expiration_index(repairs)

        return expired_leases

    async def list_holders_for_limit(
        self, limit_id: UUID
    ) -> list[tuple[UUID, ConcurrencyLeaseHolder]]:
        """List all holders for a given concurrency limit."""
        now = datetime.now(timezone.utc)
        holders_with_leases: list[tuple[UUID, ConcurrencyLeaseHolder]] = []

        # Get all active lease IDs - need to paginate through all
        all_active_lease_ids: list[UUID] = []
        offset = 0
        batch_size = 100
        while True:
            batch = await self.read_active_lease_ids(limit=batch_size, offset=offset)
            if not batch:
                break
            all_active_lease_ids.extend(batch)
            if len(batch) < batch_size:
                break
            offset += batch_size

        active_lease_ids = all_active_lease_ids

        for lease_id in active_lease_ids:
            lease = await self.read_lease(lease_id)
            if (
                lease
                and limit_id in lease.resource_ids
                and lease.expiration > now
                and lease.metadata
                and lease.metadata.holder
            ):
                holders_with_leases.append((lease.id, lease.metadata.holder))

        return holders_with_leases
