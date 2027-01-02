"""Local lifecycle bookkeeping for detached workers, independent of API worker IDs."""

import asyncio
import contextlib
import errno
import json
import math
import os
import shlex
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

import anyio

from prefect._internal.server_maintenance import maintenance_backoff_seconds
from prefect.settings import PREFECT_HOME

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

_WORKER_DIRECTORY_ENV = "PREFECT__BACKGROUND_WORKER_DIRECTORY"
_STARTUP_TIMEOUT = 30


def _lock(fd: int) -> None:
    """Acquire a nonblocking lifetime lock without consulting or signalling a PID."""
    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _claim_worker() -> Path | None:
    """Hold a lock until process exit; do not propagate management to flow children."""
    directory = os.environ.pop(_WORKER_DIRECTORY_ENV, None)
    if directory is None:
        return None
    path = Path(directory)
    fd = os.open(path / "process.lock", os.O_RDWR)
    try:
        _lock(fd)
    except BaseException:
        os.close(fd)
        raise
    # Intentionally retain the raw descriptor until OS process teardown. It is
    # non-inheritable, so flow subprocesses cannot extend the worker's lifetime.
    return path


def _worker_is_running(directory: Path) -> bool:
    """Test the worker's lifetime lock, including after crashes and PID reuse."""
    fd = os.open(directory / "process.lock", os.O_RDWR)
    try:
        try:
            _lock(fd)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                return True
            raise
        return False
    finally:
        os.close(fd)


async def _watch_stop_request(directory: Path, stop_event: anyio.Event) -> None:
    """Request draining once, regardless of how many stop commands are issued."""
    while not (directory / "stop").exists():
        await asyncio.sleep(0.1)
    stop_event.set()


@contextlib.asynccontextmanager
async def _report_startup_maintenance(directory: Path | None) -> AsyncIterator[None]:
    """Share this child's maintenance backoff allowance with its waiting parent."""
    if directory is None:
        yield
        return

    async def report() -> None:
        allowance = 0.0
        while not (directory / "ready").exists():
            total = maintenance_backoff_seconds()
            if total > allowance:
                # Replace atomically so the parent never reads a partial number.
                pending = directory / "maintenance.tmp"
                try:
                    pending.write_text(str(total))
                    pending.replace(directory / "maintenance")
                except PermissionError:
                    # Windows sharing violations can clear before the next poll.
                    pass
                else:
                    allowance = total
            await asyncio.sleep(0.1)

    task = asyncio.create_task(report())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _start_worker(
    local_id: str, arguments: list[str], env: dict[str, str]
) -> Path:
    """Detach a worker and report readiness only after worker startup completes."""
    directory = Path(PREFECT_HOME.value()).resolve() / "workers" / local_id
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    (directory / "process.lock").write_bytes(b"0")
    env = {**env, _WORKER_DIRECTORY_ENV: str(directory)}
    log_path = directory / "worker.log"
    startupinfo = None
    if sys.platform == "win32":
        # Flow cancellation sends console control events. Give the worker a
        # console its flow subprocesses can share, hidden from the user's desktop.
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    with open(  # noqa: ASYNC230
        log_path, "x", opener=lambda path, flags: os.open(path, flags, 0o600)
    ) as log:
        process = subprocess.Popen(  # noqa: ASYNC220
            [sys.executable, "-m", "prefect", "worker", "start", *arguments],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=sys.platform != "win32",
            creationflags=(
                subprocess.CREATE_NEW_CONSOLE if sys.platform == "win32" else 0
            ),
            startupinfo=startupinfo,
        )
    try:
        (directory / "metadata.json").write_text(
            json.dumps(
                {
                    "local_id": local_id,
                    "pid": process.pid,
                    "name": arguments[arguments.index("--name") + 1],
                    "work_pool": arguments[arguments.index("--pool") + 1],
                }
            )
        )
        deadline = asyncio.get_running_loop().time() + _STARTUP_TIMEOUT
        while True:
            returncode = process.poll()
            if returncode is not None:
                if returncode == 0 and (directory / "ready").exists():
                    # A --run-once worker can finish before its parent checks.
                    return directory
                raise RuntimeError(f"Worker failed to start. See {log_path}.")
            if (directory / "ready").exists():
                return directory
            maintenance = directory / "maintenance"
            allowance = float(maintenance.read_text()) if maintenance.exists() else 0.0
            if asyncio.get_running_loop().time() >= deadline + allowance:
                raise RuntimeError(f"Worker did not become ready. See {log_path}.")
            await asyncio.sleep(0.1)
    except BaseException:
        # Startup failures must not leave an untracked child. This cleanup is
        # separate from stop, which never terminates or kills a draining worker.
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait)
        raise


async def _stop_worker(local_id: str, timeout: float) -> None:
    """Ask one locally managed worker to drain, then confirm its process exited."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Timeout must be finite and greater than zero.")
    try:
        valid_id = UUID(local_id).hex == local_id
    except ValueError:
        valid_id = False
    if not valid_id:
        raise ValueError("Expected the local ID printed by worker start --background.")
    directory = Path(PREFECT_HOME.value()).resolve() / "workers" / local_id
    if not (directory / "metadata.json").is_file():
        raise ValueError(f"No locally managed worker with ID {local_id}.")
    if not (directory / "ready").exists():
        raise RuntimeError(
            f"Worker startup did not complete. See {directory / 'worker.log'}."
        )
    # A file request is scoped to this unique directory. Stale metadata can never
    # cause us to signal an unrelated process, and repeated requests cannot kill.
    (directory / "stop").touch(mode=0o600)
    deadline = asyncio.get_running_loop().time() + timeout
    while _worker_is_running(directory):
        if asyncio.get_running_loop().time() >= deadline:
            raise RuntimeError(
                f"Worker {local_id} has not exited; it may still be draining active work. "
                f"See {directory / 'worker.log'} and retry the stop command to wait longer."
            )
        await asyncio.sleep(0.1)


def _stop_command(local_id: str, profile: str) -> str:
    """Preserve the selected profile in the command shown after startup."""
    command = ["prefect", "--profile", profile, "worker", "stop", local_id]
    return (
        subprocess.list2cmdline(command)
        if sys.platform == "win32"
        else shlex.join(command)
    )
