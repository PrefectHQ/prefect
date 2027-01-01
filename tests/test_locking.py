import asyncio
import multiprocessing
import queue
import sys
import threading
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from time import sleep
from uuid import uuid4

import cloudpickle
import pytest

from prefect.locking import filesystem
from prefect.locking.filesystem import FileSystemLockManager
from prefect.locking.memory import MemoryLockManager
from prefect.results import ResultStore
from prefect.types._datetime import now
from prefect.utilities.callables import cloudpickle_wrapped_call


class TestMemoryLockManager:
    def test_singleton(self):
        manager1 = MemoryLockManager()
        manager2 = MemoryLockManager()
        assert manager1 is manager2

    async def test_read_locked_key(self):
        key = str(uuid4())
        store = ResultStore(lock_manager=MemoryLockManager())
        read_queue = queue.Queue()

        def read_locked_key():
            record = store.read(key)
            read_queue.put(record.result)

        thread = threading.Thread(target=read_locked_key)
        assert store.acquire_lock(key, holder="holder1")
        thread.start()
        await store.awrite(key=key, obj={"test": "value"}, holder="holder1")
        store.release_lock(key, holder="holder1")
        thread.join()
        # the read should have been blocked until the lock was released
        assert read_queue.get_nowait() == {"test": "value"}

    async def test_write_to_key_with_same_lock_holder(self):
        key = str(uuid4())
        store = ResultStore(lock_manager=MemoryLockManager())
        assert store.acquire_lock(key)
        # can write to key because holder is the same
        store.write(key=key, obj={"test": "value"})
        assert (record := store.read(key)) is not None
        assert record.result == {"test": "value"}

    async def test_write_to_key_with_different_lock_holder(self):
        key = str(uuid4())
        store = ResultStore(lock_manager=MemoryLockManager())
        assert store.acquire_lock(key, holder="holder1")
        with pytest.raises(
            RuntimeError,
            match=f"Cannot write to result record with key {key} because it is locked by another holder.",
        ):
            store.write(key=key, obj={"test": "value"}, holder="holder2")

    def test_acquire_lock(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_locked(key)
        manager.release_lock(key, holder="holder1")
        assert not manager.is_locked(key)

    def test_acquire_lock_idempotent(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_locked(key)
        manager.release_lock(key, holder="holder1")
        assert not manager.is_locked(key)

    def test_acquire_lock_with_hold_timeout(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key=key, holder="holder1", hold_timeout=0.1)
        assert manager.is_locked(key)
        sleep(0.2)
        assert not manager.is_locked(key)

    def test_acquire_lock_with_acquire_timeout(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key=key, holder="holder1")
        assert manager.is_locked(key)
        assert not manager.acquire_lock(key=key, holder="holder2", acquire_timeout=0.1)
        manager.release_lock(key=key, holder="holder1")
        assert not manager.is_locked(key=key)

    def test_acquire_lock_when_previously_holder_timed_out(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key=key, holder="holder1", hold_timeout=0.1)
        assert manager.is_locked(key=key)
        # blocks and acquires the lock
        assert manager.acquire_lock(key=key, holder="holder2")
        assert manager.is_locked(key=key)
        manager.release_lock(key=key, holder="holder2")
        assert not manager.is_locked(key=key)

    @pytest.fixture(params=["acquire_lock", "aacquire_lock"])
    def acquire(self, request):
        """Run one acquire API and return something awaitable, so a single
        test body exercises the sync and the async path."""

        def call(manager, **kwargs):
            if request.param == "acquire_lock":
                return asyncio.to_thread(manager.acquire_lock, **kwargs)
            return manager.aacquire_lock(**kwargs)

        return call

    @staticmethod
    async def wait_until(condition):
        async def poll():
            while not condition():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(poll(), timeout=5)

    class _ControlledLock:
        """A held lock whose `acquire` returns only when the test allows."""

        def __init__(self):
            self.entered = threading.Event()
            self.allow_return = threading.Event()
            self._locked = True

        def acquire(self, timeout=None):
            self.entered.set()
            self.allow_return.wait()
            self._locked = True
            return True

        def release(self):
            self._locked = False

        def locked(self):
            return self._locked

    async def test_acquire_after_entry_replacement_keeps_new_holder(self, acquire):
        """A waiter on a lock whose entry expired must not revoke the
        replacement holder (#23727)."""
        key = str(uuid4())
        manager = MemoryLockManager()
        fake = self._ControlledLock()
        manager._locks[key] = {"holder": "a", "lock": fake, "expiration_timer": None}

        waiter = asyncio.ensure_future(
            acquire(manager, key=key, holder="b", acquire_timeout=0.5)
        )
        # the waiter must be inside the stale object's acquire before expiry
        await self.wait_until(lambda: fake.entered.is_set())

        # expiry releases the stale object and drops the entry, then a third
        # party takes the free key on a fresh lock object
        manager._expire_lock(key)
        assert key not in manager._locks
        assert await manager.aacquire_lock(key=key, holder="c")

        # the waiter wakes on the stale object: it retries against the current
        # entry, where its remaining budget runs out
        fake.allow_return.set()
        assert await asyncio.wait_for(waiter, timeout=5) is False
        assert manager.is_lock_holder(key=key, holder="c")
        # the stale object was given back, not left locked with no entry
        assert not fake.locked()

    class _Clock:
        """A controllable replacement for `time` in the lock manager."""

        now = 1000.0

        @classmethod
        def monotonic(cls):
            return cls.now

    async def test_acquire_retry_spends_the_remaining_budget(
        self, acquire, monkeypatch
    ):
        """A retry on a replaced entry keeps the deadline of the first
        attempt instead of starting a new budget (#23789 review)."""
        clock = self._Clock
        monkeypatch.setattr("prefect.locking.memory.time", clock)
        key = str(uuid4())
        manager = MemoryLockManager()
        timeouts = []

        class ReplacedAfterAWhileLock:
            """Its `acquire` uses 0.3s of the budget, then hands the key to
            a replacement."""

            _locked = True

            def acquire(self, timeout=None):
                clock.now += 0.3
                manager._locks[key] = {
                    "holder": "c",
                    "lock": NeverAcquiredLock(timeouts),
                    "expiration_timer": None,
                }
                return True

            def release(self):
                self._locked = False

            def locked(self):
                return self._locked

        class NeverAcquiredLock:
            """Records the timeout it was given and reports a timeout."""

            def __init__(self, timeouts):
                self.timeouts = timeouts

            def acquire(self, timeout=None):
                self.timeouts.append(timeout)
                return False

        manager._locks[key] = {
            "holder": "a",
            "lock": ReplacedAfterAWhileLock(),
            "expiration_timer": None,
        }

        assert await acquire(manager, key=key, holder="b", acquire_timeout=0.5) is False
        # 0.5s budget minus the 0.3s spent on the stale object
        assert timeouts == [pytest.approx(0.2)]

    class _SignallingLock:
        """A real lock that signals when a waiter enters its `acquire`."""

        def __init__(self, lock):
            self._lock = lock
            self.entered = threading.Event()

        def acquire(self, blocking=True, timeout=-1):
            self.entered.set()
            return self._lock.acquire(blocking, timeout)

        def release(self):
            self._lock.release()

        def locked(self):
            return self._lock.locked()

    async def test_acquire_without_timeout_waits_for_the_holder(self, acquire):
        """The default acquire blocks until the holder releases instead of
        raising: `_thread.lock.acquire` rejects `timeout=None`."""
        key = str(uuid4())
        manager = MemoryLockManager()
        assert await manager.aacquire_lock(key=key, holder="a")
        held = self._SignallingLock(manager._locks[key]["lock"])
        manager._locks[key]["lock"] = held

        waiter = asyncio.ensure_future(acquire(manager, key=key, holder="b"))
        # the waiter is inside the held lock's acquire, so it has observed the
        # held entry
        await self.wait_until(lambda: held.entered.is_set())
        manager.release_lock(key=key, holder="a")
        assert await asyncio.wait_for(waiter, timeout=5) is True
        assert manager.is_lock_holder(key=key, holder="b")

    async def test_acquire_keeps_retrying_a_replaced_entry(self, acquire):
        """A waiter that keeps losing the race to a replacement holder keeps
        waiting without growing the stack (#23789 review)."""
        key = str(uuid4())
        manager = MemoryLockManager()

        class AlwaysReplacedLock:
            """Each `acquire` succeeds, but only after moving the key to a
            new lock object."""

            def __init__(self, replacements):
                self._replacements = replacements
                self._locked = True

            def acquire(self, timeout=None):
                if self._replacements:
                    manager._locks[key] = {
                        "holder": "other",
                        "lock": AlwaysReplacedLock(self._replacements - 1),
                        "expiration_timer": None,
                    }
                return True

            def release(self):
                self._locked = False

            def locked(self):
                return self._locked

        manager._locks[key] = {
            "holder": "a",
            "lock": AlwaysReplacedLock(sys.getrecursionlimit() + 100),
            "expiration_timer": None,
        }

        assert await asyncio.wait_for(acquire(manager, key=key, holder="b"), 30) is True
        assert manager.is_lock_holder(key=key, holder="b")

    async def test_acquire_stale_retry_stops_at_the_deadline(
        self, acquire, monkeypatch
    ):
        """A retry does not claim a key that came free only after the
        deadline (#23789 review)."""
        clock = self._Clock
        monkeypatch.setattr("prefect.locking.memory.time", clock)
        key = str(uuid4())
        manager = MemoryLockManager()

        class ReplacedPastTheDeadlineLock:
            """Its `acquire` returns with the clock past the deadline and
            the key taken by a replacement, who is gone again by the time the
            stale object is given back."""

            _locked = True

            def acquire(self, timeout=None):
                clock.now += 10
                manager._locks[key] = {
                    "holder": "c",
                    "lock": threading.Lock(),
                    "expiration_timer": None,
                }
                return True

            def release(self):
                self._locked = False
                del manager._locks[key]

            def locked(self):
                return self._locked

        manager._locks[key] = {
            "holder": "a",
            "lock": ReplacedPastTheDeadlineLock(),
            "expiration_timer": None,
        }

        assert await acquire(manager, key=key, holder="b", acquire_timeout=0.5) is False
        assert not manager.is_locked(key=key)

    def test_raises_if_releasing_with_wrong_holder(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key=key, holder="holder1")
        assert manager.is_locked(key=key)
        with pytest.raises(
            ValueError, match=f"No lock held by holder2 for transaction with key {key}"
        ):
            manager.release_lock(key=key, holder="holder2")

    def test_release_never_acquired_lock_is_noop(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        manager.release_lock(key=key, holder="holder1")
        assert not manager.is_locked(key=key)

    def test_raises_if_releasing_expired_lock_reacquired_by_other_holder(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key=key, holder="holder1", hold_timeout=0.1)
        assert manager.acquire_lock(key=key, holder="holder2", acquire_timeout=5)
        with pytest.raises(
            ValueError, match=f"No lock held by holder1 for transaction with key {key}"
        ):
            manager.release_lock(key=key, holder="holder1")
        assert manager.is_lock_holder(key, holder="holder2")
        manager.release_lock(key=key, holder="holder2")

    def test_release_lock_after_hold_timeout_expiry(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key=key, holder="holder1")
        assert manager.is_locked(key=key)
        # trigger the expiration timer's callback synchronously (what a
        # hold_timeout would fire asynchronously) so the test has no timing
        # dependence on the scheduler
        manager._expire_lock(key)
        assert not manager.is_locked(key=key)
        # releasing a lock that has expired is a no-op, not an error, matching
        # RedisLockManager.release_lock
        manager.release_lock(key=key, holder="holder1")
        assert not manager.is_locked(key=key)

    def test_is_lock_holder(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert not manager.is_lock_holder(key, holder="holder1")
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_lock_holder(key, holder="holder1")
        assert not manager.is_lock_holder(key, holder="holder2")

    def test_wait_for_lock(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1", hold_timeout=0.1)
        assert manager.is_locked(key)
        assert manager.wait_for_lock(key)
        assert not manager.is_locked(key)

    def test_wait_for_lock_with_timeout(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_locked(key)
        assert not manager.wait_for_lock(key, timeout=0.1)
        assert manager.is_locked(key)
        manager.release_lock(key, holder="holder1")
        assert not manager.is_locked(key)

    def test_wait_for_lock_never_been_locked(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert not manager.is_locked(key)
        assert manager.wait_for_lock(key)

    def test_locking_works_across_threads(self):
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_locked(key)

        def get_lock():
            assert manager.acquire_lock(key, holder="holder2")
            assert manager.is_locked(key)

        thread = threading.Thread(target=get_lock)
        thread.start()

        manager.release_lock(key, holder="holder1")
        thread.join()

        # the lock should have been acquired by the thread
        assert manager.is_locked(key)

    def test_serialize_with_no_locks(self):
        """Test that MemoryLockManager can be serialized when no locks are held."""
        manager = MemoryLockManager()
        # Should be able to serialize and deserialize
        serialized = cloudpickle.dumps(manager)
        deserialized = cloudpickle.loads(serialized)
        assert isinstance(deserialized, MemoryLockManager)

    def test_serialize_with_active_locks_logs_warning(self, caplog):
        """Test that serializing with active locks logs a warning."""
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_locked(key)

        # Serializing should log a warning about losing lock information
        cloudpickle.dumps(manager)

        # Check that a warning was logged
        assert any(
            "lock information will not be available after deserialization"
            in record.message.lower()
            for record in caplog.records
        )

    def test_deserialized_manager_get_singleton_lock_information(self):
        """Test that lock information is not preserved after deserialization."""
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_locked(key)
        assert manager.is_lock_holder(key, holder="holder1")

        # Serialize and deserialize
        serialized = cloudpickle.dumps(manager)
        deserialized = cloudpickle.loads(serialized)

        # Lock information should be loaded from the singleton instance
        assert deserialized.is_locked(key)
        assert deserialized.is_lock_holder(key, holder="holder1")

    def test_manager_has_no_lock_information_when_deserialized_in_new_process(self):
        """Test that lock information is not preserved after deserialization in a new process with spawn."""
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_locked(key)
        assert manager.is_lock_holder(key, holder="holder1")

        # Serialize and deserialize in a new process
        serialized = cloudpickle.dumps(manager)

        def deserialize_manager(serialized: bytes, key: str, holder: str):
            deserialized = cloudpickle.loads(serialized)
            assert not deserialized.is_locked(key)
            assert not deserialized.is_lock_holder(key, holder=holder)

        with ProcessPoolExecutor(
            # need to spawn because lock info will get reloaded if we fork instead,
            # which is cool, but not what we want for this test
            max_workers=1,
            mp_context=multiprocessing.get_context("spawn"),
        ) as executor:
            future = executor.submit(
                cloudpickle_wrapped_call(
                    partial(deserialize_manager, serialized, key, "holder1")
                )
            )
            future.result()

    @pytest.mark.filterwarnings(
        # Python 3.15 warns when a multi-threaded process calls fork();
        # the test deliberately exercises the fork start method
        "ignore:This process .* is multi-threaded, use of fork:DeprecationWarning"
    )
    def test_manager_has_lock_information_when_deserialized_in_new_process_with_fork(
        self,
    ):
        """Test that lock information is preserved after deserialization in a new process with fork."""
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key, holder="holder1")
        assert manager.is_locked(key)
        assert manager.is_lock_holder(key, holder="holder1")

        # Serialize and deserialize in a new process with fork
        serialized = cloudpickle.dumps(manager)

        def deserialize_manager(serialized: bytes, key: str, holder: str):
            deserialized = cloudpickle.loads(serialized)
            # Running in a forked process, so lock info should be reloaded from the singleton instance
            assert deserialized.is_locked(key)
            assert deserialized.is_lock_holder(key, holder=holder)

        with ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("fork")
        ) as executor:
            future = executor.submit(
                cloudpickle_wrapped_call(
                    partial(deserialize_manager, serialized, key, "holder1")
                )
            )
            future.result()

    def test_singleton_behavior_after_deserialization(self):
        """Test that singleton behavior is maintained after deserialization."""
        key = str(uuid4())
        manager1 = MemoryLockManager()
        assert manager1.acquire_lock(key, holder="holder1")

        # Serialize and deserialize while making sure lock info isn't lost on the original manager
        serialized = cloudpickle.dumps(manager1)
        assert manager1.is_locked(key)

        deserialized = cloudpickle.loads(serialized)
        assert manager1.is_locked(key)

        # Deserialized manager should be the same singleton instance
        manager2 = MemoryLockManager()
        assert deserialized is manager2

        # The deserialized manager should be able to acquire new locks
        key2 = str(uuid4())
        assert deserialized.acquire_lock(key2, holder="holder2")
        assert deserialized.is_locked(key2)


class _Clock:
    """A clock that tracks real time with a controllable offset."""

    def __init__(self) -> None:
        self.offset = timedelta()

    def now(self, tz: str = "UTC") -> datetime:
        return now(tz) + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += timedelta(seconds=seconds)


class TestFileSystemLockManager:
    @pytest.fixture
    def store(self, tmp_path):
        return FileSystemLockManager(lock_files_directory=tmp_path)

    @pytest.fixture
    def clock(self, monkeypatch: pytest.MonkeyPatch) -> _Clock:
        """Lets tests expire hold timeouts on demand instead of sleeping."""
        clock = _Clock()
        monkeypatch.setattr(filesystem, "now", clock.now)
        return clock

    async def test_read_locked_key(self, store):
        key = str(uuid4())
        store = ResultStore(lock_manager=store)
        read_queue = queue.Queue()

        def read_locked_key():
            record = store.read(key)
            read_queue.put(record.result)

        thread = threading.Thread(target=read_locked_key)
        assert store.acquire_lock(key, holder="holder1")
        thread.start()
        await store.awrite(key=key, obj={"test": "value"}, holder="holder1")
        store.release_lock(key, holder="holder1")
        thread.join()
        # the read should have been blocked until the lock was released
        assert read_queue.get_nowait() == {"test": "value"}

    async def test_write_to_key_with_same_lock_holder(self, store):
        key = str(uuid4())
        store = ResultStore(lock_manager=store)
        assert store.acquire_lock(key)
        # can write to key because holder is the same
        store.write(key=key, obj={"test": "value"})
        assert (record := store.read(key)) is not None
        assert record.result == {"test": "value"}

    async def test_write_to_key_with_different_lock_holder(self, store):
        key = str(uuid4())
        store = ResultStore(lock_manager=store)
        assert store.acquire_lock(key, holder="holder1")
        with pytest.raises(
            RuntimeError,
            match=f"Cannot write to result record with key {key} because it is locked by another holder.",
        ):
            store.write(key=key, obj={"test": "value"}, holder="holder2")

    def test_acquire_lock(self, store):
        key = str(uuid4())
        assert store.acquire_lock(key, holder="holder1")
        assert store.is_locked(key)
        store.release_lock(key, holder="holder1")
        assert not store.is_locked(key)

    @pytest.mark.parametrize("absolute", [False, True])
    def test_rejects_lock_key_outside_directory(self, tmp_path: Path, absolute: bool):
        store = FileSystemLockManager(tmp_path / "locks")
        key = str(tmp_path / "outside") if absolute else "../outside"

        with pytest.raises(ValueError, match="inside the lock files directory"):
            store.is_locked(key)

    @pytest.mark.parametrize(
        "key, other_key",
        [
            ("report.csv", "report.json"),
            ("report", "report.lock"),
            ("nested/report.csv", "nested/report.json"),
        ],
    )
    def test_keys_differing_after_a_dot_lock_independently(
        self, store: FileSystemLockManager, key: str, other_key: str
    ):
        (store.lock_files_directory / "nested").mkdir()

        assert store.acquire_lock(key, holder="holder1")
        assert not store.is_locked(other_key)
        assert store.acquire_lock(other_key, holder="holder2", acquire_timeout=0.1)
        assert store.is_lock_holder(key, holder="holder1")
        assert store.is_lock_holder(other_key, holder="holder2")
        store.release_lock(key, holder="holder1")
        assert store.is_locked(other_key)

    def test_preserves_nested_lock_paths(self, store: FileSystemLockManager):
        (store.lock_files_directory / "nested").mkdir()

        assert store.acquire_lock("nested/key", holder="holder1")
        assert (store.lock_files_directory / "nested/key.lock").is_file()
        store.release_lock("nested/key", holder="holder1")
        assert not store.is_locked("nested/key")

    async def test_acquire_lock_async(self, store):
        key = str(uuid4())
        assert await store.aacquire_lock(key, holder="holder1")
        assert store.is_locked(key)
        store.release_lock(key, holder="holder1")
        assert not store.is_locked(key)

    def test_acquire_lock_idempotent(self, store):
        key = str(uuid4())
        assert store.acquire_lock(key, holder="holder1")
        assert store.acquire_lock(key, holder="holder1")
        assert store.is_locked(key)
        store.release_lock(key, holder="holder1")
        assert not store.is_locked(key)

    def test_acquire_lock_with_hold_timeout(self, store, clock: _Clock):
        key = str(uuid4())
        assert store.acquire_lock(key=key, holder="holder1", hold_timeout=10)
        assert store.is_locked(key)
        clock.advance(11)
        assert not store.is_locked(key)

    def test_acquire_lock_with_acquire_timeout(self, store):
        key = str(uuid4())
        assert store.acquire_lock(key=key, holder="holder1")
        assert store.is_locked(key)
        assert not store.acquire_lock(key=key, holder="holder2", acquire_timeout=0.1)
        store.release_lock(key=key, holder="holder1")
        assert not store.is_locked(key=key)

    def test_acquire_lock_when_previously_holder_timed_out(self, store, clock: _Clock):
        key = str(uuid4())
        assert store.acquire_lock(key=key, holder="holder1", hold_timeout=10)
        assert store.is_locked(key=key)
        clock.advance(11)
        # waits for the expired lock and acquires it
        assert store.acquire_lock(key=key, holder="holder2")
        assert store.is_locked(key=key)
        store.release_lock(key=key, holder="holder2")
        assert not store.is_locked(key=key)

    def test_release_lock_after_hold_timeout_expiry(self, store, clock: _Clock):
        key = str(uuid4())
        assert store.acquire_lock(key=key, holder="holder1", hold_timeout=10)
        assert store.is_locked(key=key)
        clock.advance(11)
        assert not store.is_locked(key=key)
        # releasing a lock that has expired is a no-op, not an error, matching
        # RedisLockManager.release_lock
        store.release_lock(key=key, holder="holder1")
        assert not store.is_locked(key=key)

    def test_raises_if_releasing_with_wrong_holder(self, store):
        key = str(uuid4())
        assert store.acquire_lock(key=key, holder="holder1")
        assert store.is_locked(key=key)
        with pytest.raises(
            ValueError, match=f"No lock held by holder2 for transaction with key {key}"
        ):
            store.release_lock(key=key, holder="holder2")

    def test_release_expired_lock_is_noop(
        self, store: FileSystemLockManager, clock: _Clock
    ):
        key = str(uuid4())
        assert store.acquire_lock(key=key, holder="holder1", hold_timeout=10)
        clock.advance(11)
        store.release_lock(key=key, holder="holder1")
        assert not store.is_locked(key=key)

    def test_release_never_acquired_lock_is_noop(self, store: FileSystemLockManager):
        key = str(uuid4())
        store.release_lock(key=key, holder="holder1")
        assert not store.is_locked(key=key)

    def test_raises_if_releasing_expired_lock_reacquired_by_other_holder(
        self, store: FileSystemLockManager, clock: _Clock
    ):
        key = str(uuid4())
        assert store.acquire_lock(key=key, holder="holder1", hold_timeout=10)
        clock.advance(11)
        assert store.acquire_lock(key=key, holder="holder2")
        with pytest.raises(
            ValueError, match=f"No lock held by holder1 for transaction with key {key}"
        ):
            store.release_lock(key=key, holder="holder1")
        assert store.is_lock_holder(key, holder="holder2")

    def test_is_lock_holder(self, store):
        key = str(uuid4())
        assert not store.is_lock_holder(key, holder="holder1")
        assert store.acquire_lock(key, holder="holder1")
        assert store.is_lock_holder(key, holder="holder1")
        assert not store.is_lock_holder(key, holder="holder2")

    def test_wait_for_lock(self, store, clock: _Clock):
        key = str(uuid4())
        assert store.acquire_lock(key, holder="holder1", hold_timeout=10)
        assert store.is_locked(key)
        clock.advance(11)
        assert store.wait_for_lock(key)
        assert not store.is_locked(key)

    def test_wait_for_lock_with_timeout(self, store):
        key = str(uuid4())
        assert store.acquire_lock(key, holder="holder1")
        assert store.is_locked(key)
        assert not store.wait_for_lock(key, timeout=0.1)
        assert store.is_locked(key)
        store.release_lock(key, holder="holder1")
        assert not store.is_locked(key)

    def test_wait_for_lock_never_been_locked(self, store):
        key = str(uuid4())
        assert not store.is_locked(key)
        assert store.wait_for_lock(key)

    async def test_wait_for_lock_async(self, store):
        key = str(uuid4())
        assert await store.aacquire_lock(key, holder="holder1")
        assert store.is_locked(key)
        assert not await store.await_for_lock(key, timeout=0.1)
        assert store.is_locked(key)
        store.release_lock(key, holder="holder1")
        assert not store.is_locked(key)

    async def test_wait_for_lock_async_never_been_locked(self, store):
        key = str(uuid4())
        assert not store.is_locked(key)
        assert await store.await_for_lock(key)

    def test_locking_works_across_threads(self, store):
        key = str(uuid4())
        assert store.acquire_lock(key, holder="holder1")
        assert store.is_locked(key)

        def get_lock():
            assert store.acquire_lock(key, holder="holder2")
            assert store.is_locked(key)

        thread = threading.Thread(target=get_lock)
        thread.start()

        store.release_lock(key, holder="holder1")
        thread.join()

        # the lock should have been acquired by the thread
        assert store.is_locked(key)
