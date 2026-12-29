"""Behavior checks for locally managed background workers."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from prefect.cli import _background_worker as background
from prefect.context import use_profile
from prefect.settings import PREFECT_API_URL, PREFECT_HOME, Profile, temporary_settings
from prefect.testing.cli import invoke_and_assert
from prefect.utilities.asyncutils import run_sync_in_worker_thread


@pytest.mark.parametrize("local_id", ["../other", "", "123", "../../worker"])
async def test_stop_rejects_invalid_local_id(local_id: str):
    with pytest.raises(ValueError, match="local ID"):
        await background._stop_worker(local_id, 1)


async def test_stop_unknown_worker(tmp_path: Path):
    with (
        temporary_settings({PREFECT_HOME: tmp_path}),
        pytest.raises(ValueError, match="No locally managed worker"),
    ):
        await background._stop_worker(uuid4().hex, 1)


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
async def test_stop_rejects_nonpositive_timeout(timeout: float):
    with pytest.raises(ValueError, match="greater than zero"):
        await background._stop_worker(uuid4().hex, timeout)


async def test_start_requires_configured_api():
    with temporary_settings({PREFECT_API_URL: None}):
        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=["worker", "start", "--background", "-p", "pool"],
            expected_code=1,
            expected_output_contains="require a configured PREFECT_API_URL",
        )


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_start_and_stop_multiple_workers(tmp_path: Path):
    """Exercise the actual detached CLI, settings propagation and targeted stop."""
    pool = f"background-{uuid4().hex}"
    profile = Profile(
        name="background-test",
        settings={PREFECT_HOME: tmp_path, PREFECT_API_URL: PREFECT_API_URL.value()},
    )
    with use_profile(profile, override_environment_variables=True):
        workers: list[Path] = []
        try:
            for name in ("first-worker", "second-worker"):
                result = await run_sync_in_worker_thread(
                    invoke_and_assert,
                    command=[
                        "worker",
                        "start",
                        "--background",
                        "-p",
                        pool,
                        "-t",
                        "process",
                        "--name",
                        name,
                    ],
                    expected_code=0,
                    expected_output_contains=[
                        name,
                        pool,
                        "Logs:",
                        "Stop: prefect --profile background-test worker stop",
                    ],
                )
                metadata = next(
                    path
                    for path in (tmp_path / "workers").glob("*/metadata.json")
                    if json.loads(path.read_text())["name"] == name
                )
                directory = metadata.parent
                workers.append(directory)
                assert str(directory / "worker.log") in result.stdout
                assert background._worker_is_running(directory)
                assert "started!" in (directory / "worker.log").read_text()
                if sys.platform != "win32":
                    assert directory.stat().st_mode & 0o777 == 0o700
                    assert (directory / "worker.log").stat().st_mode & 0o777 == 0o600
            await run_sync_in_worker_thread(
                invoke_and_assert,
                command=["worker", "stop", workers[0].name, "--timeout", "20"],
                expected_code=0,
                expected_output_contains="has exited",
            )
            assert not background._worker_is_running(workers[0])
            assert background._worker_is_running(workers[1])
            # Retrying an already completed stop remains safe.
            await background._stop_worker(workers[0].name, 1)
        finally:
            for directory in workers:
                await background._stop_worker(directory.name, 20)


async def test_stop_timeout_and_retries_do_not_kill(tmp_path: Path):
    """A held lifetime lock represents active work that is still draining."""
    local_id = uuid4().hex
    directory = tmp_path / "workers" / local_id
    directory.mkdir(parents=True)
    (directory / "process.lock").write_bytes(b"0")
    (directory / "metadata.json").write_text(json.dumps({"pid": os.getpid()}))
    (directory / "ready").touch()
    # Hold the lock in another process, with an explicit release barrier.
    script = """
import os, time
from pathlib import Path
from typing import Any
from prefect.cli._background_worker import _claim_worker
path = _claim_worker()
assert "PREFECT__BACKGROUND_WORKER_DIRECTORY" not in os.environ
(path / "locked").touch()
while not (path / "release").exists():
    time.sleep(0.01)
"""
    process = subprocess.Popen(  # noqa: ASYNC220
        [sys.executable, "-c", script],
        env={**os.environ, background._WORKER_DIRECTORY_ENV: str(directory)},
    )
    try:
        async with asyncio.timeout(15):
            while not (directory / "locked").exists():
                await asyncio.sleep(0.01)
        with temporary_settings({PREFECT_HOME: tmp_path}):
            for _ in range(2):
                with pytest.raises(RuntimeError, match="may still be draining"):
                    await background._stop_worker(local_id, 0.01)
                assert process.poll() is None
            (directory / "release").touch()
            await background._stop_worker(local_id, 10)
            # Metadata deliberately names this test process: it is never signalled.
            assert (
                os.getpid()
                == json.loads((directory / "metadata.json").read_text())["pid"]
            )
    finally:
        (directory / "release").touch()
        await asyncio.to_thread(process.wait, timeout=10)


async def test_startup_failure_leaves_no_running_worker(tmp_path: Path):
    with temporary_settings({PREFECT_HOME: tmp_path}):
        with pytest.raises(RuntimeError, match="Worker failed to start"):
            await background._start_worker(
                uuid4().hex,
                ["--pool", "pool", "--name", "worker", "--unknown-option"],
                os.environ.copy(),
            )
        directory = next((tmp_path / "workers").iterdir())
        assert not background._worker_is_running(directory)
        assert (directory / "worker.log").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console control events")
async def test_background_worker_can_cancel_flow_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The worker needs a console shared with its flow process for CTRL_BREAK."""
    real_popen = subprocess.Popen
    script = """
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from prefect.runner._process_manager import _SingleProcessTerminationScope

directory = Path(os.environ["PREFECT__BACKGROUND_WORKER_DIRECTORY"])
child_script = '''
import signal, sys, time
from pathlib import Path
signal.signal(signal.SIGBREAK, lambda *_: sys.exit(0))
Path(sys.argv[1]).touch()
time.sleep(60)
'''
child = subprocess.Popen(
    [sys.executable, "-c", child_script, str(directory / "flow-started")],
    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
)
try:
    deadline = time.monotonic() + 15
    while not (directory / "flow-started").exists():
        assert child.poll() is None and time.monotonic() < deadline
        time.sleep(0.01)
    _SingleProcessTerminationScope().graceful_kill(child.pid)
    assert child.wait(timeout=15) == 0
    (directory / "ready").touch()
finally:
    if child.poll() is None:
        child.kill()
        child.wait()
"""

    def spawn_worker(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        return real_popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(background.subprocess, "Popen", spawn_worker)
    with temporary_settings({PREFECT_HOME: tmp_path}):
        directory = await background._start_worker(
            uuid4().hex, ["--pool", "pool", "--name", "worker"], os.environ.copy()
        )
    assert (directory / "ready").exists()


@pytest.mark.parametrize(
    "ignore_sigterm",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="Unix signal semantics"
            ),
        ),
    ],
)
async def test_startup_timeout_reaps_unready_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignore_sigterm: bool
):
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []

    def spawn_unready(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        barrier = tmp_path / "unready"
        script = (
            "import signal, time; from pathlib import Path; "
            + (
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                if ignore_sigterm
                else ""
            )
            + f"Path({str(barrier)!r}).touch(); time.sleep(60)"
        )
        child = real_popen([sys.executable, "-c", script], **kwargs)
        children.append(child)
        deadline = time.monotonic() + 10
        while not barrier.exists():
            if child.poll() is not None or time.monotonic() >= deadline:
                child.kill()
                child.wait()
                raise AssertionError(
                    "Unready child failed to reach the startup barrier"
                )
            time.sleep(0.01)
        return child

    monkeypatch.setattr(background.subprocess, "Popen", spawn_unready)
    monkeypatch.setattr(background, "_STARTUP_TIMEOUT", 0.1)
    with (
        temporary_settings({PREFECT_HOME: tmp_path}),
        pytest.raises(RuntimeError, match="did not become ready"),
    ):
        await background._start_worker(
            uuid4().hex, ["--pool", "pool", "--name", "worker"], os.environ.copy()
        )
    assert len(children) == 1
    assert children[0].poll() is not None

    if ignore_sigterm:
        assert children[0].returncode == -signal.SIGKILL


@pytest.mark.parametrize("operation", ["write_text", "replace"])
async def test_startup_reporting_recovers_from_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
):
    maintenance = tmp_path / "maintenance"
    recovered = asyncio.Event()
    original = getattr(Path, operation)
    attempts = 0

    def update(path: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        if path == tmp_path / "maintenance.tmp":
            attempts += 1
            if attempts == 2:
                assert maintenance.read_text() == "1.0"
                raise PermissionError("Transient sharing violation")
        result = original(path, *args, **kwargs)
        if attempts == 3:
            (tmp_path / "ready").touch()
            recovered.set()
        return result

    monkeypatch.setattr(Path, operation, update)
    monkeypatch.setattr(
        background, "maintenance_backoff_seconds", lambda: 1.0 if attempts == 0 else 2.0
    )
    async with background._report_startup_maintenance(tmp_path):
        await asyncio.wait_for(recovered.wait(), timeout=5)

    assert attempts == 3
    assert maintenance.read_text() == "2.0"


@pytest.mark.parametrize("maintenance", [True, False])
async def test_startup_deadline_excludes_only_maintenance_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maintenance: bool
):
    """A child's real HTTP maintenance retries must outlive the parent's deadline."""
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []
    script = """
import asyncio
import os
from pathlib import Path
import anyio
import httpx
from prefect.cli._background_worker import _report_startup_maintenance
from prefect.client.base import PrefectHttpxAsyncClient
from prefect.settings import PREFECT_CLIENT_RETRY_JITTER_FACTOR, temporary_settings

directory = Path(os.environ["PREFECT__BACKGROUND_WORKER_DIRECTORY"])
maintenance = os.environ["TEST_MAINTENANCE"] == "True"
attempts = 0

def respond(request):
    global attempts
    attempts += 1
    if attempts == 1:
        headers = {"Retry-After": "2"}
        if maintenance:
            headers["Prefect-Maintenance"] = "true"
        return httpx.Response(503, headers=headers)
    return httpx.Response(200)

original_sleep = anyio.sleep

async def sleep(delay):
    (directory / "retrying").touch()
    await original_sleep(delay)

anyio.sleep = sleep

async def main():
    async with _report_startup_maintenance(directory):
        with temporary_settings({PREFECT_CLIENT_RETRY_JITTER_FACTOR: 0}):
            async with PrefectHttpxAsyncClient(transport=httpx.MockTransport(respond)) as client:
                response = await client.get("https://test.prefect.io/startup")
                assert response.status_code == 200
        (directory / "ready").touch()

asyncio.run(main())
"""

    def spawn_worker(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        child = real_popen([sys.executable, "-c", script], **kwargs)
        children.append(child)
        directory = Path(kwargs["env"][background._WORKER_DIRECTORY_ENV])
        barrier = directory / ("maintenance" if maintenance else "retrying")
        deadline = time.monotonic() + 15
        while not barrier.exists():
            if child.poll() is not None or time.monotonic() >= deadline:
                child.kill()
                child.wait()
                raise AssertionError((directory / "worker.log").read_text())
            time.sleep(0.01)
        return child

    monkeypatch.setattr(background.subprocess, "Popen", spawn_worker)
    monkeypatch.setattr(background, "_STARTUP_TIMEOUT", 0.5)
    try:
        with temporary_settings({PREFECT_HOME: tmp_path}):
            if maintenance:
                directory = await background._start_worker(
                    uuid4().hex,
                    ["--pool", "pool", "--name", "worker"],
                    {**os.environ, "TEST_MAINTENANCE": str(maintenance)},
                )
                assert (directory / "ready").exists()
                assert await asyncio.to_thread(children[0].wait, timeout=10) == 0
            else:
                with pytest.raises(RuntimeError, match="did not become ready"):
                    await background._start_worker(
                        uuid4().hex,
                        ["--pool", "pool", "--name", "worker"],
                        {**os.environ, "TEST_MAINTENANCE": str(maintenance)},
                    )
                assert children[0].poll() is not None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            await asyncio.to_thread(child.wait, timeout=10)


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_background_run_once_completes(tmp_path: Path):
    with temporary_settings(
        {
            PREFECT_HOME: tmp_path,
            "flows.default_retry_delay_seconds": [10, 2],
            "tasks.default_retry_delay_seconds": [10, 2],
        }
    ):
        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=[
                "worker",
                "start",
                "--background",
                "--run-once",
                "-p",
                f"once-{uuid4().hex}",
                "-t",
                "process",
            ],
            expected_code=0,
            expected_output_contains="started in the background",
        )
        directory = next((tmp_path / "workers").iterdir())
        try:
            async with asyncio.timeout(20):
                while background._worker_is_running(directory):
                    await asyncio.sleep(0.1)
            assert "stopped!" in (directory / "worker.log").read_text()
        finally:
            await background._stop_worker(directory.name, 20)
