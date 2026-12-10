import contextlib
import datetime
import os
import sys
import tempfile
import time
from collections.abc import Generator
from datetime import timedelta
from logging import Logger
from pathlib import Path
from typing import Optional

import anyio
import anyio.to_thread
import pydantic_core
from typing_extensions import TypedDict

from prefect.logging.loggers import get_logger
from prefect.types._datetime import now, parse_datetime

from .protocol import LockManager

logger: Logger = get_logger(__name__)


def _serialize_lock_info(holder: str, expiration: Optional[datetime.datetime]) -> bytes:
    return pydantic_core.to_json(
        {
            "holder": holder,
            "expiration": str(expiration) if expiration is not None else None,
        }
    )


_LockIdentity = tuple[tuple[int, int], bytes]
_UNLINK_GUARD_STALE_SECONDS = 5.0
_UNLINK_GUARD_WAIT_ATTEMPTS = 20
_UNLINK_GUARD_RETRY_SLEEP = 0.01
_LOCK_INFO_READ_ATTEMPTS = 5
_LOCK_INFO_READ_RETRY_SLEEP = 0.01


def _read_lock_identity(lock_path: Path) -> _LockIdentity:
    """Read `(st_dev, st_ino)` and raw bytes from `lock_path` via one open handle."""
    with open(lock_path, "rb") as lock_file:
        st = os.fstat(lock_file.fileno())
        return ((st.st_dev, st.st_ino), lock_file.read())


def _same_lock_identity(current: _LockIdentity, expected: _LockIdentity) -> bool:
    (cur_dev, cur_ino), cur_data = current
    (exp_dev, exp_ino), exp_data = expected
    if exp_ino != 0 and cur_ino != 0 and (cur_dev, cur_ino) != (exp_dev, exp_ino):
        return False
    return cur_data == exp_data


@contextlib.contextmanager
def _unlink_guard(lock_path: Path) -> Generator[bool, None, None]:
    """Serialize identity-checked unlinks of `lock_path` with a per-key guard file."""
    guard_path = lock_path.with_name(f".{lock_path.name}.unlink")
    acquired = False
    for attempt in range(_UNLINK_GUARD_WAIT_ATTEMPTS):
        try:
            with open(guard_path, "xb"):
                pass
            acquired = True
            break
        except FileExistsError:
            try:
                if (
                    time.time() - guard_path.stat().st_mtime
                    >= _UNLINK_GUARD_STALE_SECONDS
                ):
                    guard_path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            if attempt < _UNLINK_GUARD_WAIT_ATTEMPTS - 1:
                time.sleep(_UNLINK_GUARD_RETRY_SLEEP)
        except OSError:
            break
    try:
        yield acquired
    finally:
        if acquired:
            try:
                guard_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Failed to remove unlink guard %s: %s", guard_path, exc)


def _create_lock_file(lock_path: Path, data: bytes) -> None:
    """Atomically create a lock file populated with `data`.

    Writes `data` to a sibling temporary file and hard-links it into place so
    concurrent readers never observe an empty or partially written lock file.
    Falls back to `open(..., "xb")` on filesystems without hard-link support.
    Raises `FileExistsError` if `lock_path` already exists.
    """
    fd, tmp_path = tempfile.mkstemp(dir=lock_path.parent, prefix=".lock_")
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            fd = -1
            tmp_file.write(data)
        try:
            os.link(tmp_path, lock_path)
        except FileExistsError:
            raise
        except OSError:
            with open(lock_path, "xb") as lock_file:
                try:
                    lock_file.write(data)
                    lock_file.flush()
                except BaseException:
                    lock_file.close()
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            # Never let best-effort cleanup of the auxiliary temp file mask an
            # already-acquired lock (which would leak it indefinitely) or hide a
            # FileExistsError/OSError raised during lock creation.
            logger.debug("Failed to remove temporary lock file %s: %s", tmp_path, exc)


def _unlink_lock_file(
    lock_path: Path,
    expected_identity: Optional[_LockIdentity] = None,
) -> bool:
    """Remove `lock_path`, rechecking lock identity under a per-key unlink guard.

    Returns `True` if the expected lock was removed (or was already absent), or
    `False` if `lock_path` was replaced by a different lock file.
    """
    if expected_identity is None:
        try:
            expected_identity = _read_lock_identity(lock_path)
        except FileNotFoundError:
            return True

    for attempt in range(5):
        retry = False
        with _unlink_guard(lock_path) as guard_acquired:
            if not guard_acquired:
                return not lock_path.exists()

            try:
                current_identity = _read_lock_identity(lock_path)
            except FileNotFoundError:
                return True
            except PermissionError:
                if sys.platform != "win32" or attempt == 4:
                    raise
                retry = True
            else:
                if not _same_lock_identity(current_identity, expected_identity):
                    return False

                try:
                    lock_path.unlink(missing_ok=True)
                    return True
                except PermissionError:
                    if sys.platform != "win32" or attempt == 4:
                        raise
                    retry = True

        if retry:
            time.sleep(0.01)

    return False


class _LockInfo(TypedDict):
    """
    A dictionary containing information about a lock.

    Attributes:
        holder: The holder of the lock.
        expiration: Datetime when the lock expires.
        path: Path to the lock file.
    """

    holder: str
    expiration: Optional[datetime.datetime]
    path: Path


class FileSystemLockManager(LockManager):
    """
    A lock manager that implements locking using local files.

    Attributes:
        lock_files_directory: the directory where lock files are stored
    """

    def __init__(self, lock_files_directory: Path) -> None:
        self.lock_files_directory: Path = lock_files_directory.expanduser().resolve()
        self._locks: dict[str, _LockInfo] = {}
        self._lock_identities: dict[str, _LockIdentity] = {}

    def _ensure_lock_files_directory_exists(self) -> None:
        self.lock_files_directory.mkdir(parents=True, exist_ok=True)

    def _lock_path_for_key(self, key: str) -> Path:
        if (lock_info := self._locks.get(key)) is not None:
            return lock_info["path"]
        return self.lock_files_directory.joinpath(key).with_suffix(".lock")

    def _get_lock_info(self, key: str, use_cache: bool = True) -> Optional[_LockInfo]:
        if use_cache:
            if (lock_info := self._locks.get(key)) is not None:
                return lock_info

        lock_path = self._lock_path_for_key(key)

        for attempt in range(_LOCK_INFO_READ_ATTEMPTS):
            try:
                with open(lock_path, "rb") as lock_file:
                    st = os.fstat(lock_file.fileno())
                    raw_bytes = lock_file.read()
            except FileNotFoundError:
                self._lock_identities.pop(key, None)
                return None

            try:
                lock_info = pydantic_core.from_json(raw_bytes)
            except ValueError:
                if attempt == _LOCK_INFO_READ_ATTEMPTS - 1:
                    raise
                time.sleep(_LOCK_INFO_READ_RETRY_SLEEP)
                continue

            lock_info["path"] = lock_path
            expiration = lock_info.get("expiration")
            lock_info["expiration"] = (
                parse_datetime(expiration) if expiration is not None else None
            )
            self._locks[key] = lock_info
            self._lock_identities[key] = ((st.st_dev, st.st_ino), raw_bytes)
            return lock_info

        return None

    async def _aget_lock_info(
        self, key: str, use_cache: bool = True
    ) -> Optional[_LockInfo]:
        if use_cache:
            if (lock_info := self._locks.get(key)) is not None:
                return lock_info

        lock_path = self._lock_path_for_key(key)

        for attempt in range(_LOCK_INFO_READ_ATTEMPTS):
            try:
                lock_info_bytes = await anyio.Path(lock_path).read_bytes()
            except FileNotFoundError:
                return None

            try:
                lock_info = pydantic_core.from_json(lock_info_bytes)
            except ValueError:
                if attempt == _LOCK_INFO_READ_ATTEMPTS - 1:
                    raise
                await anyio.sleep(_LOCK_INFO_READ_RETRY_SLEEP)
                continue

            lock_info["path"] = lock_path
            expiration = lock_info.get("expiration")
            lock_info["expiration"] = (
                parse_datetime(expiration) if expiration is not None else None
            )
            self._locks[key] = lock_info
            return lock_info

        return None

    def acquire_lock(
        self,
        key: str,
        holder: str,
        acquire_timeout: Optional[float] = None,
        hold_timeout: Optional[float] = None,
    ) -> bool:
        self._ensure_lock_files_directory_exists()
        lock_path = self._lock_path_for_key(key)
        deadline = (
            time.monotonic() + acquire_timeout if acquire_timeout is not None else None
        )

        while True:
            if self.is_locked(key) and not self.is_lock_holder(key, holder):
                remaining = (
                    max(0.0, deadline - time.monotonic())
                    if deadline is not None
                    else None
                )
                lock_free = self.wait_for_lock(key, remaining)
                if not lock_free:
                    return False

            expiration = (
                now("UTC") + timedelta(seconds=hold_timeout)
                if hold_timeout is not None
                else None
            )
            lock_info_bytes = _serialize_lock_info(holder, expiration)

            try:
                _create_lock_file(lock_path, lock_info_bytes)
            except FileExistsError:
                if not self.is_lock_holder(key, holder):
                    if deadline is not None and time.monotonic() >= deadline:
                        return False
                    logger.debug(
                        f"Another actor acquired the lock for record with key {key}. Trying again."
                    )
                    continue
                with open(Path(lock_path), "wb") as lock_file:
                    lock_file.write(lock_info_bytes)
            break

        self._locks[key] = {
            "holder": holder,
            "expiration": expiration,
            "path": lock_path,
        }
        try:
            st = os.stat(lock_path)
            self._lock_identities[key] = ((st.st_dev, st.st_ino), lock_info_bytes)
        except OSError:
            self._lock_identities.pop(key, None)

        return True

    async def aacquire_lock(
        self,
        key: str,
        holder: str,
        acquire_timeout: Optional[float] = None,
        hold_timeout: Optional[float] = None,
    ) -> bool:
        await anyio.Path(self.lock_files_directory).mkdir(parents=True, exist_ok=True)
        lock_path = self._lock_path_for_key(key)
        deadline = (
            time.monotonic() + acquire_timeout if acquire_timeout is not None else None
        )

        while True:
            if self.is_locked(key) and not self.is_lock_holder(key, holder):
                remaining = (
                    max(0.0, deadline - time.monotonic())
                    if deadline is not None
                    else None
                )
                lock_free = await self.await_for_lock(key, remaining)
                if not lock_free:
                    return False

            expiration = (
                now("UTC") + timedelta(seconds=hold_timeout)
                if hold_timeout is not None
                else None
            )
            lock_info_bytes = _serialize_lock_info(holder, expiration)

            try:
                await anyio.to_thread.run_sync(
                    _create_lock_file, lock_path, lock_info_bytes
                )
            except FileExistsError:
                if not self.is_lock_holder(key, holder):
                    if deadline is not None and time.monotonic() >= deadline:
                        return False
                    logger.debug(
                        f"Another actor acquired the lock for record with key {key}. Trying again."
                    )
                    continue
                async with await anyio.Path(lock_path).open("wb") as lock_file:
                    await lock_file.write(lock_info_bytes)
            break

        self._locks[key] = {
            "holder": holder,
            "expiration": expiration,
            "path": lock_path,
        }
        try:
            st = os.stat(lock_path)
            self._lock_identities[key] = ((st.st_dev, st.st_ino), lock_info_bytes)
        except OSError:
            self._lock_identities.pop(key, None)

        return True

    def release_lock(self, key: str, holder: str) -> None:
        lock_path = self._lock_path_for_key(key)
        if self.is_lock_holder(key, holder):
            expected_identity = self._lock_identities.get(key)
            _unlink_lock_file(Path(lock_path), expected_identity=expected_identity)
            self._locks.pop(key, None)
            self._lock_identities.pop(key, None)
            return
        if not self.is_locked(key):
            # The lock was already released or expired (e.g. its hold timeout
            # elapsed or it was released during a task retry) — including
            # between the checks above — so releasing it is a no-op, matching
            # RedisLockManager.
            self._locks.pop(key, None)
            self._lock_identities.pop(key, None)
            return
        raise ValueError(f"No lock held by {holder} for transaction with key {key}")

    def is_locked(self, key: str, use_cache: bool = False) -> bool:
        if (lock_info := self._get_lock_info(key, use_cache=use_cache)) is None:
            return False

        if (expiration := lock_info.get("expiration")) is None:
            return True

        expired = expiration < now("UTC")
        if expired:
            expected_identity = self._lock_identities.get(key)
            unlinked = _unlink_lock_file(
                Path(lock_info["path"]), expected_identity=expected_identity
            )
            self._locks.pop(key, None)
            self._lock_identities.pop(key, None)
            if not unlinked:
                replacement = self._get_lock_info(key, use_cache=False)
                if replacement is None:
                    return False
                replacement_exp = replacement.get("expiration")
                return replacement_exp is None or replacement_exp >= now("UTC")
            return False
        else:
            return True

    def is_lock_holder(self, key: str, holder: str) -> bool:
        if not self.is_locked(key):
            return False
        if (lock_info := self._get_lock_info(key)) is None:
            return False
        return lock_info["holder"] == holder

    def wait_for_lock(self, key: str, timeout: Optional[float] = None) -> bool:
        deadline = time.monotonic() + timeout if timeout is not None else None
        while self.is_locked(key, use_cache=False):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                time.sleep(min(0.1, remaining))
            else:
                time.sleep(0.1)
        return True

    async def await_for_lock(self, key: str, timeout: Optional[float] = None) -> bool:
        deadline = time.monotonic() + timeout if timeout is not None else None
        while self.is_locked(key, use_cache=False):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                await anyio.sleep(min(0.1, remaining))
            else:
                await anyio.sleep(0.1)
        return True
