import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from prefect import settings
from prefect.cli import _server_utils
from prefect.server.orchestration.instrumentation_policies import (
    run_coro_after_commit,
)
from prefect.server.services.base import Service
from prefect.settings import PREFECT_HOME
from prefect.settings.context import temporary_settings
from prefect.testing.cli import invoke_and_assert

pytestmark = pytest.mark.clear_db


@pytest.fixture(autouse=True)
def enable_all_services():
    with temporary_settings(
        {
            getattr(settings, enable_service.environment_variable_name()): True
            for enable_service in Service.all_services()
        }
    ):
        yield


@pytest.fixture
def pid_file(monkeypatch: pytest.MonkeyPatch) -> Path:
    pid_file = Path(PREFECT_HOME.value()) / "services.pid"
    monkeypatch.setattr("prefect.cli._server_utils.SERVICES_PID_FILE", pid_file)
    return pid_file


@pytest.fixture(autouse=True)
def cleanup_pid_file(pid_file: Path):
    if pid_file.exists():
        pid_file.unlink()
    yield
    if pid_file.exists():
        pid_file.unlink()


class TestBackgroundServices:
    def test_start_and_stop_services(self, pid_file: Path):
        invoke_and_assert(
            command=[
                "server",
                "services",
                "start",
                "--background",
            ],
            expected_output_contains="Services are running in the background.",
            expected_code=0,
        )

        assert pid_file.exists(), "Services PID file does not exist"

        invoke_and_assert(
            command=[
                "server",
                "services",
                "stop",
            ],
            expected_output_contains="All services stopped.",
            expected_code=0,
        )

        assert not pid_file.exists(), "Services PID file still exists"

    def test_start_duplicate_services(self, pid_file: Path):
        invoke_and_assert(
            command=[
                "server",
                "services",
                "start",
                "--background",
            ],
            expected_output_contains="Services are running in the background.",
            expected_code=0,
        )

        assert pid_file.exists(), "PID file should exist before duplicate test"

        invoke_and_assert(
            command=[
                "server",
                "services",
                "start",
                "--background",
            ],
            expected_output_contains="Services are already running in the background.",
            expected_code=1,
        )

        invoke_and_assert(
            command=[
                "server",
                "services",
                "stop",
            ],
            expected_output_contains="All services stopped.",
            expected_code=0,
        )

    def test_stop_stale_pid_file(self, pid_file: Path):
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text("99999")  # Use a likely unused PID

        invoke_and_assert(
            command=[
                "server",
                "services",
                "stop",
            ],
            expected_output_contains="Services were not running",
            expected_output_does_not_contain="All services stopped.",
            expected_code=0,
        )

        assert not pid_file.exists(), "Services PID file still exists"

    def test_list_services(self):
        invoke_and_assert(
            command=[
                "server",
                "services",
                "ls",
            ],
            expected_output_contains=[
                "Available Services",
                "TaskRunRecorder",
                # May be truncated in table display
                "PREFECT_SERVER_SERVICES_TASK_RUN_RECORDER",
            ],
            expected_code=0,
        )

    def test_list_services_json_output(self):
        result = invoke_and_assert(
            command=[
                "server",
                "services",
                "ls",
                "--output",
                "json",
            ],
            expected_code=0,
        )

        payload = json.loads(result.stdout)
        assert isinstance(payload, list)
        assert payload, "Expected non-empty JSON list"

        required_keys = {"name", "enabled", "environment_variable", "description"}
        for item in payload:
            assert required_keys.issubset(item.keys())

    def test_list_services_json_output_short_flag(self):
        result = invoke_and_assert(
            command=[
                "server",
                "services",
                "ls",
                "-o",
                "json",
            ],
            expected_code=0,
        )

        payload = json.loads(result.stdout)
        assert isinstance(payload, list)

    def test_list_services_invalid_output_format(self):
        invoke_and_assert(
            command=[
                "server",
                "services",
                "ls",
                "--output",
                "xml",
            ],
            expected_code=1,
            expected_output_contains="Only 'json' output format is supported.",
        )


async def test_run_all_services_finishes_in_flight_work_and_drains_publications(
    monkeypatch: pytest.MonkeyPatch,
):
    published: list[str] = []
    services_started = asyncio.Event()
    consumer_running = False

    class FakeDocket:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    @asynccontextmanager
    async def fake_background_worker(docket, ephemeral=False, webserver_only=False):
        try:
            yield
        finally:
            # Simulate an in-flight background job that commits while shutting down.
            await asyncio.sleep(0.01)
            run_coro_after_commit(publish())

    @asynccontextmanager
    async def fake_running(cls):
        nonlocal consumer_running
        consumer_running = True
        services_started.set()
        try:
            yield
        finally:
            consumer_running = False

    async def publish():
        # Hold up the publication so a shutdown that stopped consumers before
        # draining would drop the event instead of delivering it to them.
        await asyncio.sleep(0.01)
        assert consumer_running, "publication drained after consumers stopped"
        published.append("published")

    monkeypatch.setattr("docket.Docket", FakeDocket)
    monkeypatch.setattr(
        "prefect.server.api.background_workers.background_worker",
        fake_background_worker,
    )
    monkeypatch.setattr(Service, "running", classmethod(fake_running))

    task = asyncio.create_task(_server_utils._run_all_services())
    await services_started.wait()
    task.cancel()

    await task

    assert published == ["published"]
