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

    class _ControlledLock:
        """A lock whose release and acquire-return can be gated from the test."""

        def __init__(self):
            self.released = threading.Event()
            self.allow_return = threading.Event()
            self.entered = threading.Event()
            self._locked = True

        def acquire(self, timeout=None):
            self.entered.set()
            self.released.wait(timeout)
            self.allow_return.wait()
            self._locked = True
            return True

        def release(self):
            self._locked = False
            self.released.set()

        def locked(self):
            return self._locked

    def test_acquire_lock_after_entry_replacement_keeps_new_holder(self):
        """A waiter on a lock whose entry expired must not revoke the
        replacement holder (#23727)."""
        key = str(uuid4())
        manager = MemoryLockManager()
        fake = self._ControlledLock()
        manager._locks[key] = {"holder": "a", "lock": fake, "expiration_timer": None}

        result = {}

        def waiter():
            result["acquired"] = manager.acquire_lock(
                key=key, holder="b", acquire_timeout=0.5
            )

        thread = threading.Thread(target=waiter)
        thread.start()

        # handshake: wait until the waiter is inside the stale object's
        # acquire before expiring, so the stale-object branch is exercised
        assert fake.entered.wait(timeout=5)

        # expiry path: releases the stale object and drops the entry
        manager._expire_lock(key)
        assert key not in manager._locks

        # a third party acquires the now-free key on a fresh lock object
        assert manager.acquire_lock(key=key, holder="c")
        assert manager.is_lock_holder(key=key, holder="c")

        # the waiter wakes up on the stale object; it must retry against the
        # current entry instead of overwriting the new holder's entry
        fake.allow_return.set()
        thread.join()
        # the fresh holder keeps the lock; the waiter's retry times out on it
        assert result["acquired"] is False
        assert manager.is_lock_holder(key=key, holder="c")
        # the stale object was released, not left locked with no entry
        assert not fake.locked()

    def test_acquire_lock_retry_shares_the_acquire_timeout_budget(self):
        """A stale-entry retry must spend the remaining budget, not restart it (#23727 review)."""
        import time as _time

        key = str(uuid4())
        manager = MemoryLockManager()

        class _BurnGate:
            """The stale object's acquire() burns 0.04s of the caller's
            budget unconditionally, so the retry provably starts with a
            partially-spent budget.

            The burn must not wait on `released`: `_expire_lock` itself calls
            `release()` from the main thread, which would end the first wait
            early and let a budget-restarting retry (~0.0s + a fresh 0.1s)
            slip under the `< 0.125s` assertion.
            """

            def __init__(self):
                self.entered = threading.Event()
                self._locked = True

            def acquire(self, timeout=None):
                self.entered.set()
                sleep(0.04)  # spend part of the caller's budget
                return True

            def release(self):
                self._locked = False

            def locked(self):
                return self._locked

        fake = _BurnGate()
        manager._locks[key] = {"holder": "a", "lock": fake, "expiration_timer": None}

        result = {}

        def waiter():
            result["got"] = manager.acquire_lock(
                key=key, holder="b", acquire_timeout=0.1
            )

        thread = threading.Thread(target=waiter)
        thread.start()
        assert fake.entered.wait(timeout=5)
        start = _time.monotonic()

        manager._expire_lock(key)
        assert manager.acquire_lock(key=key, holder="c")
        thread.join(timeout=5)

        total = _time.monotonic() - start
        # fixed: total ~= the single 0.1s budget; a retry that restarted the
        # budget would wait ~0.14s (0.04 burned + a fresh 0.1)
        assert result["got"] is False
        assert total < 0.125, f"acquire budget restarted across retry: {total:.3f}s"
        assert manager.is_lock_holder(key=key, holder="c")

    async def test_aacquire_lock_after_entry_replacement_keeps_new_holder(self):
        """The async path has the same stale-object race; it must retry too."""
        key = str(uuid4())
        manager = MemoryLockManager()
        fake = self._ControlledLock()
        manager._locks[key] = {"holder": "a", "lock": fake, "expiration_timer": None}

        waiter_task = asyncio.create_task(
            manager.aacquire_lock(key=key, holder="b", acquire_timeout=0.5)
        )
        # handshake: the waiter must be inside the stale object's acquire
        # (running in the to_thread worker) before the entry is expired
        while not fake.entered.is_set():
            await asyncio.sleep(0.01)

        manager._expire_lock(key)
        assert key not in manager._locks

        assert await manager.aacquire_lock(key=key, holder="c")
        assert manager.is_lock_holder(key=key, holder="c")

        fake.allow_return.set()
        assert await waiter_task is False
        assert manager.is_lock_holder(key=key, holder="c")
        assert not fake.locked()

    class _SignallingLock:
        """A real lock that signals when a waiter enters its ``acquire``.

        Arguments are forwarded unchanged, so a caller that passes the
        unsupported ``timeout=None`` still hits the ``_thread.lock`` TypeError.
        """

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

    def test_acquire_lock_without_timeout_waits_until_release(self):
        """The default no-timeout acquire must block until release, not raise:
        `_thread.lock.acquire` rejects `timeout=None` with a TypeError
        (found in #23789 review of the deadline refactor)."""
        key = str(uuid4())
        manager = MemoryLockManager()
        assert manager.acquire_lock(key=key, holder="a")
        held = self._SignallingLock(manager._locks[key]["lock"])
        manager._locks[key]["lock"] = held

        result = {}

        def waiter():
            result["acquired"] = manager.acquire_lock(key=key, holder="b")

        thread = threading.Thread(target=waiter)
        thread.start()
        # handshake: the waiter is inside the held lock's acquire(), so it has
        # observed the held entry and cannot take the free-key fast path once
        # the holder is released
        assert held.entered.wait(timeout=5)
        manager.release_lock(key=key, holder="a")
        thread.join(timeout=5)
        # the waiter was released off the stale object, retried on the fresh
        # entry and acquired it
        assert result["acquired"] is True
        assert manager.is_lock_holder(key=key, holder="b")
        manager.release_lock(key=key, holder="b")

    async def test_aacquire_lock_without_timeout_waits_until_release(self):
        """The async default no-timeout acquire parks in to_thread without
        forwarding `timeout=None` to `lock.acquire` (#23789 review)."""
        key = str(uuid4())
        manager = MemoryLockManager()
        assert await manager.aacquire_lock(key=key, holder="a")
        held = self._SignallingLock(manager._locks[key]["lock"])
        manager._locks[key]["lock"] = held

        waiter_task = asyncio.create_task(manager.aacquire_lock(key=key, holder="b"))
        # handshake: the waiter's acquire() is running in the to_thread worker
        while not held.entered.is_set():
            await asyncio.sleep(0.01)
        manager.release_lock(key=key, holder="a")
        assert await asyncio.wait_for(waiter_task, timeout=5) is True
        assert manager.is_lock_holder(key=key, holder="b")
        manager.release_lock(key=key, holder="b")

    def test_acquire_lock_keeps_retrying_a_replaced_entry_without_recursing(self):
        """A waiter that keeps losing the race to a replacement holder must
        keep waiting instead of exhausting the stack (#23789 review)."""
        key = str(uuid4())
        manager = MemoryLockManager()
        replacements = sys.getrecursionlimit() + 100

        class _AlwaysReplacedLock:
            """Each acquire() succeeds, but only after moving the entry to a
            fresh holder, so the waiter always ends up on a stale object."""

            def __init__(self, left: int):
                self._left = left
                self._locked = True

            def acquire(self, timeout=None):
                if self._left > 0:
                    with manager._locks_dict_lock:
                        manager._locks[key] = {
                            "holder": "other",
                            "lock": _AlwaysReplacedLock(self._left - 1),
                            "expiration_timer": None,
                        }
                return True

            def release(self):
                self._locked = False

            def locked(self):
                return self._locked

        manager._locks[key] = {
            "holder": "a",
            "lock": _AlwaysReplacedLock(replacements),
            "expiration_timer": None,
        }

        assert manager.acquire_lock(key=key, holder="b") is True
        assert manager.is_lock_holder(key=key, holder="b")

    async def test_aacquire_lock_keeps_retrying_a_replaced_entry_without_recursing(
        self,
    ):
        """The async waiter iterates too: each retry is not another coroutine
        frame on the stack."""
        key = str(uuid4())
        manager = MemoryLockManager()
        replacements = sys.getrecursionlimit() + 100

        class _AlwaysReplacedLock:
            def __init__(self, left: int):
                self._left = left
                self._locked = True

            def acquire(self, timeout=None):
                if self._left > 0:
                    with manager._locks_dict_lock:
                        manager._locks[key] = {
                            "holder": "other",
                            "lock": _AlwaysReplacedLock(self._left - 1),
                            "expiration_timer": None,
                        }
                return True

            def release(self):
                self._locked = False

            def locked(self):
                return self._locked

        manager._locks[key] = {
            "holder": "a",
            "lock": _AlwaysReplacedLock(replacements),
            "expiration_timer": None,
        }

        assert await manager.aacquire_lock(key=key, holder="b") is True
        assert manager.is_lock_holder(key=key, holder="b")

    def test_acquire_lock_stale_retry_does_not_claim_a_key_freed_late(
        self, monkeypatch
    ):
        """A key that comes free only after the caller's deadline is not
        claimed by the stale-entry retry (#23789 review)."""
        key = str(uuid4())
        manager = MemoryLockManager()

        class _Clock:
            now = 1000.0

            @classmethod
            def monotonic(cls) -> float:
                return cls.now

        monkeypatch.setattr("prefect.locking.memory.time", _Clock)

        class _FreedAfterTheDeadlineLock:
            """Its acquire() succeeds with the clock past the caller's
            deadline and the entry already gone."""

            def __init__(self):
                self._locked = True

            def acquire(self, timeout=None):
                _Clock.now += 10
                del manager._locks[key]
                return True

            def release(self):
                self._locked = False

            def locked(self):
                return self._locked

        manager._locks[key] = {
            "holder": "a",
            "lock": _FreedAfterTheDeadlineLock(),
            "expiration_timer": None,
        }

        assert manager.acquire_lock(key=key, holder="b", acquire_timeout=0.5) is False
        assert not manager.is_locked(key=key)

    async def test_aacquire_lock_stale_retry_does_not_claim_a_key_freed_late(
        self, monkeypatch
    ):
        """The async stale-entry retry honours the carried deadline too."""
        key = str(uuid4())
        manager = MemoryLockManager()

        class _Clock:
            now = 1000.0

            @classmethod
            def monotonic(cls) -> float:
                return cls.now

        monkeypatch.setattr("prefect.locking.memory.time", _Clock)

        class _FreedAfterTheDeadlineLock:
            def __init__(self):
                self._locked = True

            def acquire(self, timeout=None):
                _Clock.now += 10
                del manager._locks[key]
                return True

            def release(self):
                self._locked = False

            def locked(self):
                return self._locked

        manager._locks[key] = {
            "holder": "a",
            "lock": _FreedAfterTheDeadlineLock(),
            "expiration_timer": None,
        }

        acquired = await manager.aacquire_lock(key=key, holder="b", acquire_timeout=0.5)
        assert acquired is False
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
