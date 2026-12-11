import asyncio
import threading
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import anyio
import pytest

from prefect.locking import filesystem
from prefect.locking.filesystem import FileSystemLockManager
from prefect.types._datetime import now


class _Clock:
    """A clock that tracks real time with a controllable offset."""

    def __init__(self) -> None:
        self.offset = timedelta()

    def now(self, tz: str = "UTC") -> datetime:
        return now(tz) + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += timedelta(seconds=seconds)


class TestFileSystemLockManagerAsyncAndTimeout:
    @pytest.fixture
    def manager(self, tmp_path: Path) -> FileSystemLockManager:
        return FileSystemLockManager(lock_files_directory=tmp_path)

    @pytest.fixture
    def clock(self, monkeypatch: pytest.MonkeyPatch) -> _Clock:
        clock = _Clock()
        monkeypatch.setattr(filesystem, "now", clock.now)
        return clock

    async def test_aacquire_lock_contention_does_not_block_event_loop(
        self, manager: FileSystemLockManager, monkeypatch: pytest.MonkeyPatch
    ):
        """When another holder wins the file-creation race, `aacquire_lock` must
        retry asynchronously instead of calling synchronous `acquire_lock`,
        which would block the event loop and deadlock same-loop holders."""
        key = str(uuid4())
        raced = False
        holder2_waiting = asyncio.Event()
        original_is_locked = manager.is_locked
        original_await_for_lock = manager.await_for_lock

        def is_locked_with_race(check_key: str, use_cache: bool = False) -> bool:
            nonlocal raced
            if not raced and check_key == key:
                raced = True
                # Simulate holder1 acquiring the lock right after holder2 sees
                # the key as unlocked, forcing holder2 into the FileExistsError
                # retry branch.
                assert manager.acquire_lock(key, holder="holder1")
                return False
            return original_is_locked(check_key, use_cache=use_cache)

        async def tracked_await_for_lock(
            wait_key: str, timeout: float | None = None
        ) -> bool:
            if wait_key == key:
                holder2_waiting.set()
            return await original_await_for_lock(wait_key, timeout)

        def fail_on_sync_wait(_wait_key: str, _timeout: float | None = None) -> bool:
            raise AssertionError(
                "aacquire_lock must not call synchronous wait_for_lock"
            )

        monkeypatch.setattr(manager, "is_locked", is_locked_with_race)
        monkeypatch.setattr(manager, "await_for_lock", tracked_await_for_lock)
        monkeypatch.setattr(manager, "wait_for_lock", fail_on_sync_wait)

        async def release_holder1() -> None:
            await asyncio.wait_for(holder2_waiting.wait(), timeout=2.0)
            manager.release_lock(key, holder="holder1")

        releaser = asyncio.create_task(release_holder1())
        try:
            acquired = await asyncio.wait_for(
                manager.aacquire_lock(key, holder="holder2"),
                timeout=5.0,
            )
        finally:
            await releaser

        assert acquired is True
        assert manager.is_lock_holder(key, holder="holder2")
        manager.release_lock(key, holder="holder2")

    async def test_aacquire_lock_concurrent_coroutines_mutual_exclusion(
        self, manager: FileSystemLockManager
    ):
        """Concurrent coroutines racing on the same key must observe mutual
        exclusion without deadlocking or reading partially written lock files."""
        key = str(uuid4())
        active = 0
        max_active = 0
        completed: list[str] = []

        async def worker(holder: str) -> None:
            nonlocal active, max_active
            assert await manager.aacquire_lock(key, holder=holder, acquire_timeout=5.0)
            active += 1
            max_active = max(max_active, active)
            await anyio.sleep(0.02)
            active -= 1
            completed.append(holder)
            manager.release_lock(key, holder=holder)

        await asyncio.gather(*(worker(f"holder-{i}") for i in range(4)))
        assert max_active == 1
        assert len(completed) == 4
        assert not manager.is_locked(key)

    def test_wait_for_lock_zero_timeout_returns_false_immediately(
        self, manager: FileSystemLockManager, monkeypatch: pytest.MonkeyPatch
    ):
        key = str(uuid4())
        assert manager.acquire_lock(key, holder="holder1")
        slept = False

        def fail_if_slept(_seconds: float) -> None:
            nonlocal slept
            slept = True
            manager.release_lock(key, holder="holder1")

        monkeypatch.setattr(filesystem.time, "sleep", fail_if_slept)
        try:
            assert manager.wait_for_lock(key, timeout=0) is False
            assert slept is False
            assert manager.is_lock_holder(key, holder="holder1")
        finally:
            if manager.is_lock_holder(key, holder="holder1"):
                manager.release_lock(key, holder="holder1")

    async def test_await_for_lock_zero_timeout_returns_false_immediately(
        self, manager: FileSystemLockManager, monkeypatch: pytest.MonkeyPatch
    ):
        key = str(uuid4())
        assert await manager.aacquire_lock(key, holder="holder1")
        slept = False

        async def fail_if_slept(_seconds: float) -> None:
            nonlocal slept
            slept = True
            manager.release_lock(key, holder="holder1")

        monkeypatch.setattr(filesystem.anyio, "sleep", fail_if_slept)
        try:
            assert await manager.await_for_lock(key, timeout=0) is False
            assert slept is False
            assert manager.is_lock_holder(key, holder="holder1")
        finally:
            if manager.is_lock_holder(key, holder="holder1"):
                manager.release_lock(key, holder="holder1")

    def test_acquire_lock_zero_timeout_returns_false_immediately(
        self, manager: FileSystemLockManager, monkeypatch: pytest.MonkeyPatch
    ):
        key = str(uuid4())
        assert manager.acquire_lock(key, holder="holder1")
        slept = False

        def fail_if_slept(_seconds: float) -> None:
            nonlocal slept
            slept = True
            manager.release_lock(key, holder="holder1")

        monkeypatch.setattr(filesystem.time, "sleep", fail_if_slept)
        try:
            assert (
                manager.acquire_lock(key, holder="holder2", acquire_timeout=0) is False
            )
            assert slept is False
            assert manager.is_lock_holder(key, holder="holder1")
        finally:
            if manager.is_lock_holder(key, holder="holder1"):
                manager.release_lock(key, holder="holder1")
            elif manager.is_lock_holder(key, holder="holder2"):
                manager.release_lock(key, holder="holder2")

    async def test_aacquire_lock_zero_timeout_returns_false_immediately(
        self, manager: FileSystemLockManager, monkeypatch: pytest.MonkeyPatch
    ):
        key = str(uuid4())
        assert await manager.aacquire_lock(key, holder="holder1")
        slept = False

        async def fail_if_slept(_seconds: float) -> None:
            nonlocal slept
            slept = True
            manager.release_lock(key, holder="holder1")

        monkeypatch.setattr(filesystem.anyio, "sleep", fail_if_slept)
        try:
            assert (
                await manager.aacquire_lock(key, holder="holder2", acquire_timeout=0)
                is False
            )
            assert slept is False
            assert manager.is_lock_holder(key, holder="holder1")
        finally:
            if manager.is_lock_holder(key, holder="holder1"):
                manager.release_lock(key, holder="holder1")
            elif manager.is_lock_holder(key, holder="holder2"):
                manager.release_lock(key, holder="holder2")

    def test_acquire_lock_zero_timeout_returns_false_on_creation_race(
        self, manager: FileSystemLockManager, monkeypatch: pytest.MonkeyPatch
    ):
        key = str(uuid4())
        raced = False
        slept = False
        original_is_locked = manager.is_locked

        def is_locked_with_race(check_key: str, use_cache: bool = False) -> bool:
            nonlocal raced
            if not raced and check_key == key:
                raced = True
                assert manager.acquire_lock(key, holder="holder1")
                return False
            return original_is_locked(check_key, use_cache=use_cache)

        def fail_if_slept(_seconds: float) -> None:
            nonlocal slept
            slept = True
            if manager.is_lock_holder(key, holder="holder1"):
                manager.release_lock(key, holder="holder1")

        monkeypatch.setattr(manager, "is_locked", is_locked_with_race)
        monkeypatch.setattr(filesystem.time, "sleep", fail_if_slept)
        try:
            assert (
                manager.acquire_lock(key, holder="holder2", acquire_timeout=0) is False
            )
            assert slept is False
            assert manager.is_lock_holder(key, holder="holder1")
        finally:
            if manager.is_lock_holder(key, holder="holder1"):
                manager.release_lock(key, holder="holder1")
            elif manager.is_lock_holder(key, holder="holder2"):
                manager.release_lock(key, holder="holder2")

    def test_is_locked_tolerates_concurrent_unlink_of_expired_lock(
        self,
        manager: FileSystemLockManager,
        clock: _Clock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        key = str(uuid4())
        assert manager.acquire_lock(key, holder="holder1", hold_timeout=10)
        clock.advance(11)

        original_get_lock_info = manager._get_lock_info

        def get_and_unlink(
            check_key: str, use_cache: bool = True
        ) -> filesystem._LockInfo | None:
            info = original_get_lock_info(check_key, use_cache=use_cache)
            if info is not None:
                Path(info["path"]).unlink(missing_ok=True)
            return info

        monkeypatch.setattr(manager, "_get_lock_info", get_and_unlink)
        assert manager.is_locked(key) is False

    def test_is_locked_unlink_retry_does_not_delete_replacement_lock(
        self,
        manager: FileSystemLockManager,
        clock: _Clock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """If unlinking an expired lock hits a Windows sharing PermissionError
        and another contender replaces the lock during the retry wait, the
        retry must recheck lock identity and leave the new lock intact."""
        key = str(uuid4())
        assert manager.acquire_lock(key, holder="holder1", hold_timeout=10)
        lock_path = manager._lock_path_for_key(key)
        clock.advance(11)

        monkeypatch.setattr(filesystem.sys, "platform", "win32")

        original_unlink = Path.unlink
        unlink_attempts = 0
        replaced = False

        def flaky_unlink(path_self: Path, missing_ok: bool = False) -> None:
            nonlocal unlink_attempts
            if path_self == lock_path:
                unlink_attempts += 1
                if unlink_attempts == 1:
                    raise PermissionError("simulated Windows sharing violation")
            original_unlink(path_self, missing_ok=missing_ok)

        def sleep_and_replace(_seconds: float) -> None:
            nonlocal replaced
            if not replaced:
                replaced = True
                # Another contender removes the expired lock and acquires a fresh one
                original_unlink(lock_path, missing_ok=True)
                other_manager = FileSystemLockManager(
                    lock_files_directory=manager.lock_files_directory
                )
                assert other_manager.acquire_lock(
                    key, holder="holder2", hold_timeout=60
                )

        monkeypatch.setattr(Path, "unlink", flaky_unlink)
        monkeypatch.setattr(filesystem.time, "sleep", sleep_and_replace)

        assert manager.is_locked(key) is True
        assert unlink_attempts == 1
        assert lock_path.exists()
        assert manager.is_lock_holder(key, holder="holder2") is True

    def test_release_lock_unlink_retry_does_not_delete_replacement_lock(
        self,
        manager: FileSystemLockManager,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """If release_lock hits a Windows sharing error and another holder
        replaces the lock during retry backoff, the new holder's lock must not
        be deleted."""
        key = str(uuid4())
        assert manager.acquire_lock(key, holder="holder1", hold_timeout=60)
        lock_path = manager._lock_path_for_key(key)

        monkeypatch.setattr(filesystem.sys, "platform", "win32")

        original_unlink = Path.unlink
        unlink_attempts = 0
        replaced = False

        def flaky_unlink(path_self: Path, missing_ok: bool = False) -> None:
            nonlocal unlink_attempts
            if path_self == lock_path:
                unlink_attempts += 1
                if unlink_attempts == 1:
                    raise PermissionError("simulated Windows sharing violation")
            original_unlink(path_self, missing_ok=missing_ok)

        def sleep_and_replace(_seconds: float) -> None:
            nonlocal replaced
            if not replaced:
                replaced = True
                original_unlink(lock_path, missing_ok=True)
                other_manager = FileSystemLockManager(
                    lock_files_directory=manager.lock_files_directory
                )
                assert other_manager.acquire_lock(
                    key, holder="holder2", hold_timeout=60
                )

        monkeypatch.setattr(Path, "unlink", flaky_unlink)
        monkeypatch.setattr(filesystem.time, "sleep", sleep_and_replace)

        manager.release_lock(key, holder="holder1")
        assert unlink_attempts == 1
        assert lock_path.exists()
        assert manager.is_lock_holder(key, holder="holder2") is True

    def test_acquire_lock_does_not_leak_when_temp_file_cleanup_raises(
        self,
        manager: FileSystemLockManager,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """If removing the auxiliary temp file raises after lock_path has been
        linked into place, acquire_lock must still succeed so the caller can
        release the lock instead of leaking it indefinitely."""
        key = str(uuid4())
        leftover_temps: list[str] = []
        original_os_unlink = filesystem.os.unlink

        def failing_temp_unlink(
            path: str | bytes | filesystem.os.PathLike[str],
        ) -> None:
            path_str = filesystem.os.fspath(path)
            if isinstance(path_str, bytes):
                path_str = path_str.decode()
            if Path(path_str).name.startswith(".lock_"):
                leftover_temps.append(path_str)
                raise PermissionError("simulated temp file cleanup failure")
            original_os_unlink(path)

        monkeypatch.setattr(filesystem.os, "unlink", failing_temp_unlink)
        try:
            assert manager.acquire_lock(key, holder="holder1") is True
            assert manager.is_lock_holder(key, holder="holder1") is True
            manager.release_lock(key, holder="holder1")
            assert manager.is_locked(key) is False
        finally:
            monkeypatch.setattr(filesystem.os, "unlink", original_os_unlink)
            for tmp_path in leftover_temps:
                Path(tmp_path).unlink(missing_ok=True)

    async def test_aacquire_lock_does_not_leak_when_temp_file_cleanup_raises(
        self,
        manager: FileSystemLockManager,
        monkeypatch: pytest.MonkeyPatch,
    ):
        key = str(uuid4())
        leftover_temps: list[str] = []
        original_os_unlink = filesystem.os.unlink

        def failing_temp_unlink(
            path: str | bytes | filesystem.os.PathLike[str],
        ) -> None:
            path_str = filesystem.os.fspath(path)
            if isinstance(path_str, bytes):
                path_str = path_str.decode()
            if Path(path_str).name.startswith(".lock_"):
                leftover_temps.append(path_str)
                raise PermissionError("simulated temp file cleanup failure")
            original_os_unlink(path)

        monkeypatch.setattr(filesystem.os, "unlink", failing_temp_unlink)
        try:
            assert await manager.aacquire_lock(key, holder="holder1") is True
            assert manager.is_lock_holder(key, holder="holder1") is True
            manager.release_lock(key, holder="holder1")
            assert manager.is_locked(key) is False
        finally:
            monkeypatch.setattr(filesystem.os, "unlink", original_os_unlink)
            for tmp_path in leftover_temps:
                Path(tmp_path).unlink(missing_ok=True)

    def test_acquire_lock_preserves_file_exists_when_temp_cleanup_raises(
        self,
        manager: FileSystemLockManager,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A temp-file cleanup failure during contention must not mask
        FileExistsError."""
        key = str(uuid4())
        assert manager.acquire_lock(key, holder="holder1") is True
        leftover_temps: list[str] = []
        original_os_unlink = filesystem.os.unlink

        def failing_temp_unlink(
            path: str | bytes | filesystem.os.PathLike[str],
        ) -> None:
            path_str = filesystem.os.fspath(path)
            if isinstance(path_str, bytes):
                path_str = path_str.decode()
            if Path(path_str).name.startswith(".lock_"):
                leftover_temps.append(path_str)
                raise PermissionError("simulated temp file cleanup failure")
            original_os_unlink(path)

        monkeypatch.setattr(filesystem.os, "unlink", failing_temp_unlink)
        try:
            assert (
                manager.acquire_lock(key, holder="holder2", acquire_timeout=0) is False
            )
            assert manager.is_lock_holder(key, holder="holder1") is True
        finally:
            monkeypatch.setattr(filesystem.os, "unlink", original_os_unlink)
            for tmp_path in leftover_temps:
                Path(tmp_path).unlink(missing_ok=True)
            manager.release_lock(key, holder="holder1")

    def test_unlink_guard_serializes_concurrent_expiry_cleanup(
        self,
        manager: FileSystemLockManager,
        clock: _Clock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Two contenders observing the same expired lock must not both unlink
        after one removes it and a third actor acquires a replacement lock."""
        key = str(uuid4())
        assert manager.acquire_lock(key, holder="holder1", hold_timeout=10)
        lock_path = manager._lock_path_for_key(key)
        expired_identity = filesystem._read_lock_identity(lock_path)
        clock.advance(11)

        contender2_result: list[bool] = []
        guard_entered = threading.Event()
        contender2_blocked = threading.Event()
        release_guard = threading.Event()
        guard_released = threading.Event()
        original_sleep = filesystem.time.sleep

        def signal_on_guard_wait(seconds: float) -> None:
            if not contender2_blocked.is_set():
                contender2_blocked.set()
                assert guard_released.wait(timeout=5.0)
                return
            original_sleep(seconds)

        monkeypatch.setattr(filesystem.time, "sleep", signal_on_guard_wait)

        def contender1() -> None:
            with filesystem._unlink_guard(lock_path) as acquired:
                assert acquired is True
                guard_entered.set()
                assert release_guard.wait(timeout=5.0)
                lock_path.unlink(missing_ok=True)
                other_manager = FileSystemLockManager(
                    lock_files_directory=manager.lock_files_directory
                )
                assert other_manager.acquire_lock(
                    key, holder="holder2", hold_timeout=60
                )
            guard_released.set()

        def contender2() -> None:
            assert guard_entered.wait(timeout=2.0)
            contender2_result.append(
                filesystem._unlink_lock_file(
                    lock_path, expected_identity=expired_identity
                )
            )

        t1 = threading.Thread(target=contender1)
        t2 = threading.Thread(target=contender2)
        t1.start()
        t2.start()
        assert guard_entered.wait(timeout=2.0)
        assert contender2_blocked.wait(timeout=2.0)
        release_guard.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert contender2_result == [False]
        assert lock_path.exists()
        assert manager.is_lock_holder(key, holder="holder2") is True
        assert not lock_path.with_name(f".{lock_path.name}.unlink").exists()
        manager.release_lock(key, holder="holder2")

    def test_unlink_guard_does_not_steal_active_guard(
        self,
        manager: FileSystemLockManager,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A waiter must never delete or take over an active holder's guard
        file while the holder is inside the critical section."""
        key = str(uuid4())
        lock_path = manager._lock_path_for_key(key)
        guard_path = lock_path.with_name(f".{lock_path.name}.unlink")

        monkeypatch.setattr(filesystem, "_UNLINK_GUARD_WAIT_ATTEMPTS", 2)
        monkeypatch.setattr(filesystem.time, "sleep", lambda _s: None)

        with filesystem._unlink_guard(lock_path) as holder_acquired:
            assert holder_acquired is True
            assert guard_path.exists()
            with filesystem._unlink_guard(lock_path) as contender_acquired:
                assert contender_acquired is False
            assert guard_path.exists()

        assert not guard_path.exists()

    def test_unlink_guard_recovers_unheld_leftover_guard_file(
        self,
        manager: FileSystemLockManager,
    ):
        """An unheld guard file left behind on disk (for example from an older
        non-delete-on-close process crash) must be reclaimed cleanly rather
        than blocking future lock cleanup."""
        key = str(uuid4())
        lock_path = manager._lock_path_for_key(key)
        guard_path = lock_path.with_name(f".{lock_path.name}.unlink")
        guard_path.write_bytes(b"")
        assert guard_path.exists()

        with filesystem._unlink_guard(lock_path) as acquired:
            assert acquired is True
            assert guard_path.exists()

        assert not guard_path.exists()

    def test_get_lock_info_retries_partial_fallback_write(
        self,
        manager: FileSystemLockManager,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """When a filesystem lacks os.link and falls back to open(..., 'xb'),
        readers encountering a momentarily empty/partial file must retry instead
        of crashing with ValueError."""
        key = str(uuid4())
        lock_path = manager._lock_path_for_key(key)
        lock_path.write_bytes(b"")
        valid_payload = filesystem._serialize_lock_info("holder1", None)

        original_sleep = filesystem.time.sleep
        reads = 0

        def finish_write_on_retry(_seconds: float) -> None:
            nonlocal reads
            reads += 1
            if reads == 1:
                lock_path.write_bytes(valid_payload)
            else:
                original_sleep(_seconds)

        monkeypatch.setattr(filesystem.time, "sleep", finish_write_on_retry)
        info = manager._get_lock_info(key, use_cache=False)
        assert info is not None
        assert info["holder"] == "holder1"
        assert reads == 1

    async def test_aget_lock_info_retries_partial_fallback_write(
        self,
        manager: FileSystemLockManager,
        monkeypatch: pytest.MonkeyPatch,
    ):
        key = str(uuid4())
        lock_path = manager._lock_path_for_key(key)
        lock_path.write_bytes(b"{")
        valid_payload = filesystem._serialize_lock_info("holder1", None)

        original_sleep = filesystem.anyio.sleep
        reads = 0

        async def finish_write_on_retry(_seconds: float) -> None:
            nonlocal reads
            reads += 1
            if reads == 1:
                lock_path.write_bytes(valid_payload)
            else:
                await original_sleep(_seconds)

        monkeypatch.setattr(filesystem.anyio, "sleep", finish_write_on_retry)
        info = await manager._aget_lock_info(key, use_cache=False)
        assert info is not None
        assert info["holder"] == "holder1"
        assert reads == 1
