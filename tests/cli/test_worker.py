import os
import signal
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import anyio
import httpx
import pytest
import readchar
import respx
import uv
import uvicorn

from prefect._internal.server_maintenance import reset_maintenance_backoff
from prefect.cli import worker as worker_cli
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.actions import WorkPoolCreate
from prefect.settings import (
    PREFECT_API_URL,
    PREFECT_CLIENT_RETRY_JITTER_FACTOR,
    PREFECT_WORKER_PREFETCH_SECONDS,
    PREFECT_WORKER_WEBSERVER_PORT,
    get_current_settings,
    temporary_settings,
)
from prefect.testing.cli import invoke_and_assert
from prefect.utilities.asyncutils import run_sync_in_worker_thread
from prefect.utilities.processutils import open_process
from prefect.workers.base import BaseJobConfiguration, BaseWorker

pytestmark = [pytest.mark.usefixtures("asserting_events_worker"), pytest.mark.clear_db]


class MockKubernetesWorker(BaseWorker):
    type = "kubernetes-test"
    job_configuration = BaseJobConfiguration

    async def run(self):
        pass


@pytest.fixture
def interactive_console(monkeypatch):
    monkeypatch.setattr("prefect.cli._app.is_interactive", lambda: True)

    # `readchar` does not like the fake stdin provided by typer isolation so we provide
    # a version that does not require a fd to be attached
    def readchar():
        sys.stdin.flush()
        position = sys.stdin.tell()
        if not sys.stdin.read():
            print("TEST ERROR: CLI is attempting to read input but stdin is empty.")
            raise SystemExit(-2)
        else:
            sys.stdin.seek(position)
        return sys.stdin.read(1)

    monkeypatch.setattr("readchar._posix_read.readchar", readchar)


@pytest.fixture
async def kubernetes_work_pool(prefect_client: PrefectClient):
    work_pool = await prefect_client.create_work_pool(
        work_pool=WorkPoolCreate(name="test-k8s-work-pool", type="kubernetes-test")
    )

    with respx.mock(
        assert_all_mocked=False, base_url=PREFECT_API_URL.value(), using="httpx"
    ) as respx_mock:
        respx_mock.get("/csrf-token", params={"client": ANY}).pass_through()
        respx_mock.route(path__startswith="/work_pools/").pass_through()
        respx_mock.get("/collections/views/aggregate-worker-metadata").mock(
            return_value=httpx.Response(
                200,
                json={
                    "prefect": {
                        "prefect-agent": {
                            "type": "prefect-agent",
                            "default_base_job_configuration": {},
                        }
                    },
                    "prefect-kubernetes": {
                        "kubernetes-test": {
                            "type": "kubernetes-test",
                            "default_base_job_configuration": {},
                        }
                    },
                },
            )
        )

        yield work_pool


@pytest.fixture
def mock_worker(monkeypatch):
    mock_worker_start = AsyncMock()
    mock_worker = MagicMock()
    mock_worker.return_value.start = mock_worker_start
    import prefect.cli._worker_utils

    monkeypatch.setattr(
        prefect.cli._worker_utils, "lookup_type", lambda x, y: mock_worker
    )
    return mock_worker


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_run_once_with_name():
    invoke_and_assert(
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            "test-work-pool",
            "-n",
            "test-worker",
            "-t",
            "process",
        ],
        expected_code=0,
        expected_output_contains=[
            "Worker 'test-worker' started!",
            "Worker 'test-worker' stopped!",
        ],
    )


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_start_worker_creates_work_pool(prefect_client: PrefectClient):
    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            "not-yet-created-pool",
            "-t",
            "process",
        ],
        expected_code=0,
        expected_output_contains=["Worker", "stopped!", "Worker", "started!"],
    )

    work_pool = await prefect_client.read_work_pool("not-yet-created-pool")
    assert work_pool is not None
    assert work_pool.name == "not-yet-created-pool"
    assert work_pool.default_queue_id is not None


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_start_worker_creates_work_pool_with_base_config(
    prefect_client: PrefectClient,
):
    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "--pool",
            "my-cool-pool",
            "--type",
            "process",
            "--base-job-template",
            Path(__file__).parent / "base-job-templates" / "process-worker.json",
        ],
        expected_code=0,
        expected_output_contains=["Worker", "stopped!", "Worker", "started!"],
    )

    work_pool = await prefect_client.read_work_pool("my-cool-pool")
    assert work_pool is not None
    assert work_pool.name == "my-cool-pool"
    assert work_pool.default_queue_id is not None
    assert work_pool.base_job_template == {
        "job_configuration": {"command": "{{ command }}", "name": "{{ name }}"},
        "variables": {
            "properties": {
                "command": {
                    "description": "Command to run.",
                    "title": "Command",
                    "type": "string",
                },
                "name": {
                    "description": "Description.",
                    "title": "Name",
                    "type": "string",
                },
            },
            "type": "object",
        },
    }


@pytest.fixture
def unreachable_api(monkeypatch: pytest.MonkeyPatch) -> None:
    async def raise_connect_error(*args: object, **kwargs: object) -> None:
        raise httpx.ConnectError("All connection attempts failed")

    monkeypatch.setattr(PrefectClient, "read_work_pool", raise_connect_error)
    monkeypatch.setattr(PrefectClient, "read_work_queues", raise_connect_error)


@pytest.mark.usefixtures("use_hosted_api_server", "unreachable_api")
def test_start_worker_when_api_is_unreachable(mock_worker: MagicMock):
    invoke_and_assert(
        command=[
            "worker",
            "start",
            "-p",
            "test-work-pool",
            "-t",
            "process",
            "--run-once",
        ],
        expected_code=0,
    )
    mock_worker.return_value.start.assert_awaited_once_with(
        run_once=True, with_healthcheck=False, printer=ANY
    )


@pytest.mark.usefixtures("use_hosted_api_server")
@pytest.mark.parametrize("background", [False, True])
def test_start_worker_healthcheck_answers_while_pool_check_waits_out_maintenance(
    mock_worker: MagicMock,
    process_work_pool,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
    tmp_path: Path,
    background: bool,
):
    healthcheck_created = threading.Event()
    healthcheck_serving = threading.Event()
    original_init = uvicorn.Server.__init__
    original_startup = uvicorn.Server.startup

    def init(self: uvicorn.Server, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        healthcheck_created.set()

    async def startup(self: uvicorn.Server, *args: Any, **kwargs: Any) -> None:
        await original_startup(self, *args, **kwargs)
        healthcheck_serving.set()

    monkeypatch.setattr(uvicorn.Server, "__init__", init)
    monkeypatch.setattr(uvicorn.Server, "startup", startup)

    health_during_maintenance: list[int | str] = []
    original_sleep = anyio.sleep

    async def sleep(delay: float) -> None:
        if delay != 600:
            await original_sleep(delay)
            return
        # Waiting out maintenance: check the healthcheck instead of sleeping.
        if not healthcheck_created.is_set():
            health_during_maintenance.append("healthcheck not created")
            return
        if not await anyio.to_thread.run_sync(healthcheck_serving.wait, 30):
            health_during_maintenance.append("healthcheck did not start")
            return
        async with httpx.AsyncClient() as http:
            response = await http.get(f"http://localhost:{unused_tcp_port}/health")
        health_during_maintenance.append(response.status_code)

    monkeypatch.setattr("anyio.sleep", sleep)

    def in_maintenance_once(request: httpx.Request) -> httpx.Response | httpx.Request:
        if work_pool_route.call_count == 0:
            return httpx.Response(
                503, headers={"Prefect-Maintenance": "true", "Retry-After": "600"}
            )
        return request

    work_pool_route = respx_mock.get(
        path__regex=rf"/work_pools/{process_work_pool.name}$"
    ).mock(side_effect=in_maintenance_once)
    respx_mock.route().pass_through()

    async def start_background_worker(
        local_id: str, arguments: list[str], env: dict[str, str]
    ) -> Path:
        # The parent must release its listener before the child binds the port.
        async with httpx.AsyncClient() as http:
            with pytest.raises(httpx.ConnectError):
                await http.get(f"http://localhost:{unused_tcp_port}/health")
        assert "--with-healthcheck" in arguments
        return tmp_path

    start_background = AsyncMock(side_effect=start_background_worker)
    monkeypatch.setattr("prefect.cli.worker._start_worker", start_background)

    try:
        with temporary_settings(
            {
                PREFECT_CLIENT_RETRY_JITTER_FACTOR: 0,
                PREFECT_WORKER_WEBSERVER_PORT: unused_tcp_port,
            }
        ):
            invoke_and_assert(
                command=[
                    "worker",
                    "start",
                    "-p",
                    process_work_pool.name,
                    "-t",
                    "process",
                    "--run-once",
                    "--with-healthcheck",
                    *(["--background"] if background else []),
                ],
                expected_code=0,
            )
    finally:
        reset_maintenance_backoff()

    assert health_during_maintenance == [200]
    if background:
        start_background.assert_awaited_once()
        mock_worker.return_value.start.assert_not_awaited()
    else:
        mock_worker.return_value.start.assert_awaited_once_with(
            run_once=True, with_healthcheck=False, printer=ANY
        )


@pytest.mark.parametrize(
    ("status_code", "should_recommend_type"),
    [
        pytest.param(None, True, id="transport-error"),
        pytest.param(503, True, id="server-error"),
        pytest.param(401, False, id="authentication-error"),
        pytest.param(403, False, id="authorization-error"),
    ],
)
@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_without_type_when_api_request_fails(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int | None,
    should_recommend_type: bool,
):
    request = httpx.Request("GET", "https://api.prefect.io/work_pools/test-work-pool")
    api_error: httpx.HTTPError
    if status_code is None:
        api_error = httpx.ConnectError(
            "All connection attempts failed", request=request
        )
    else:
        message = {
            401: "Unauthorized",
            403: "Forbidden",
            503: "Service unavailable",
        }[status_code]
        api_error = httpx.HTTPStatusError(
            message,
            request=request,
            response=httpx.Response(status_code, request=request),
        )

    async def raise_api_error(*args: object, **kwargs: object) -> None:
        raise api_error

    monkeypatch.setattr(PrefectClient, "read_work_pool", raise_api_error)
    monkeypatch.setattr(PrefectClient, "read_work_queues", raise_api_error)

    invoke_and_assert(
        command=["worker", "start", "-p", "test-work-pool", "--run-once"],
        expected_code=1,
        expected_output_contains=[
            str(api_error),
            *(["Provide a worker type with '--type'"] if should_recommend_type else []),
        ],
        expected_output_does_not_contain=(
            None if should_recommend_type else "Provide a worker type with '--type'"
        ),
    )


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_with_work_queue_names(mock_worker, process_work_pool):
    invoke_and_assert(
        command=[
            "worker",
            "start",
            "-p",
            process_work_pool.name,
            "--work-queue",
            "a",
            "-q",
            "b",
            "--run-once",
        ],
        expected_code=0,
    )
    mock_worker.assert_called_once_with(
        name=None,
        work_pool_name=process_work_pool.name,
        work_queues=["a", "b"],
        prefetch_seconds=ANY,
        limit=None,
        heartbeat_interval_seconds=30,
        base_job_template=None,
        create_pool_if_not_found=True,
    )
    mock_worker.return_value.start.assert_awaited_once_with(
        run_once=True, with_healthcheck=False, printer=ANY
    )


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_with_specified_work_queues_paused(mock_worker, process_work_pool):
    invoke_and_assert(
        command=[
            "work-queue",
            "pause",
            "default",
            "--pool",
            process_work_pool.name,
        ],
        expected_code=0,
        expected_output_contains=[
            f"Work queue 'default' in work pool {process_work_pool.name!r} paused"
        ],
    )

    invoke_and_assert(
        command=[
            "worker",
            "start",
            "-p",
            process_work_pool.name,
            "--work-queue",
            "default",
            "--run-once",
        ],
        expected_code=0,
        expected_output_contains=[
            f"Specified work queue(s) in the work pool {process_work_pool.name!r} are currently paused.",
        ],
    )

    mock_worker.assert_called_once_with(
        name=None,
        work_pool_name=process_work_pool.name,
        work_queues=["default"],
        prefetch_seconds=ANY,
        limit=None,
        heartbeat_interval_seconds=30,
        base_job_template=None,
        create_pool_if_not_found=True,
    )
    mock_worker.return_value.start.assert_awaited_once_with(
        run_once=True, with_healthcheck=False, printer=ANY
    )


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_with_all_work_queues_paused(mock_worker, process_work_pool):
    invoke_and_assert(
        command=[
            "work-queue",
            "pause",
            "default",
            "--pool",
            process_work_pool.name,
        ],
        expected_code=0,
        expected_output_contains=[
            f"Work queue 'default' in work pool {process_work_pool.name!r} paused"
        ],
    )

    invoke_and_assert(
        command=["worker", "start", "-p", process_work_pool.name, "--run-once"],
        expected_code=0,
        expected_output_contains=[
            f"All work queues in the work pool {process_work_pool.name!r} are currently paused.",
        ],
    )

    mock_worker.assert_called_once_with(
        name=None,
        work_pool_name=process_work_pool.name,
        work_queues=None,
        prefetch_seconds=ANY,
        limit=None,
        heartbeat_interval_seconds=30,
        base_job_template=None,
        create_pool_if_not_found=True,
    )
    mock_worker.return_value.start.assert_awaited_once_with(
        run_once=True, with_healthcheck=False, printer=ANY
    )


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_with_prefetch_seconds(mock_worker):
    invoke_and_assert(
        command=[
            "worker",
            "start",
            "--prefetch-seconds",
            "30",
            "-p",
            "test",
            "--run-once",
            "-t",
            "process",
        ],
        expected_code=0,
    )
    mock_worker.assert_called_once_with(
        name=None,
        work_pool_name="test",
        work_queues=None,
        prefetch_seconds=30,
        limit=None,
        heartbeat_interval_seconds=30,
        base_job_template=None,
        create_pool_if_not_found=True,
    )
    mock_worker.return_value.start.assert_awaited_once_with(
        run_once=True, with_healthcheck=False, printer=ANY
    )


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_with_prefetch_seconds_from_setting_by_default(mock_worker):
    with temporary_settings({PREFECT_WORKER_PREFETCH_SECONDS: 100}):
        invoke_and_assert(
            command=[
                "worker",
                "start",
                "-p",
                "test",
                "--run-once",
                "-t",
                "process",
            ],
            expected_code=0,
        )
    mock_worker.assert_called_once_with(
        name=None,
        work_pool_name="test",
        work_queues=None,
        prefetch_seconds=100,
        limit=None,
        heartbeat_interval_seconds=30,
        base_job_template=None,
        create_pool_if_not_found=True,
    )
    mock_worker.return_value.start.assert_awaited_once_with(
        run_once=True, with_healthcheck=False, printer=ANY
    )


@pytest.mark.usefixtures("use_hosted_api_server")
@pytest.mark.parametrize("override", [None, 0, 3])
def test_background_worker_preserves_prefetch_setting_and_override(
    mock_worker: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    override: int | None,
):
    async def start_child(
        local_id: str, arguments: list[str], env: dict[str, str]
    ) -> Path:
        assert env["PREFECT_WORKER_PREFETCH_SECONDS"] == "1.9"
        if override is None:
            assert "--prefetch-seconds" not in arguments
        else:
            assert arguments[arguments.index("--prefetch-seconds") + 1] == str(override)
        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=["worker", "start", *arguments],
            expected_code=0,
        )
        return tmp_path

    monkeypatch.setattr(worker_cli, "_start_worker", start_child)
    command = [
        "worker",
        "start",
        "--background",
        "--run-once",
        "-p",
        "test",
        "-t",
        "process",
    ]
    if override is not None:
        command.extend(["--prefetch-seconds", str(override)])
    with temporary_settings({PREFECT_WORKER_PREFETCH_SECONDS: 1.9}):
        invoke_and_assert(command=command, expected_code=0)
    assert mock_worker.call_args.kwargs["prefetch_seconds"] == (
        1.9 if override is None else override
    )


@pytest.mark.usefixtures("use_hosted_api_server")
def test_managed_worker_readiness_does_not_depend_on_console_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(worker_cli, "_claim_worker", lambda: tmp_path)
    # Changing the output of the real worker must not affect readiness.
    real_start = BaseWorker.start

    async def start_with_changed_output(self: BaseWorker, **kwargs: Any) -> None:
        kwargs["printer"] = lambda message: None
        await real_start(self, **kwargs)

    monkeypatch.setattr(BaseWorker, "start", start_with_changed_output)
    invoke_and_assert(
        command=["worker", "start", "--run-once", "-p", "test", "-t", "process"],
        expected_code=0,
    )
    assert (tmp_path / "ready").is_file()


@pytest.mark.usefixtures("use_hosted_api_server")
def test_managed_worker_setup_failure_does_not_signal_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(worker_cli, "_claim_worker", lambda: tmp_path)

    async def fail_setup(self: BaseWorker) -> None:
        raise RuntimeError("Worker setup failed")

    monkeypatch.setattr(BaseWorker, "setup", fail_setup)
    with pytest.raises(ExceptionGroup) as exc_info:
        invoke_and_assert(
            command=["worker", "start", "--run-once", "-p", "test", "-t", "process"],
        )
    assert isinstance(exc_info.value.exceptions[0], RuntimeError)
    assert str(exc_info.value.exceptions[0]) == "Worker setup failed"
    assert not (tmp_path / "ready").exists()


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_with_limit(mock_worker):
    invoke_and_assert(
        command=[
            "worker",
            "start",
            "-l",
            "5",
            "-p",
            "test",
            "--run-once",
            "-t",
            "process",
        ],
        expected_code=0,
    )
    mock_worker.assert_called_once_with(
        name=None,
        work_pool_name="test",
        work_queues=None,
        prefetch_seconds=10,
        limit=5,
        heartbeat_interval_seconds=30,
        base_job_template=None,
        create_pool_if_not_found=True,
    )
    mock_worker.return_value.start.assert_awaited_once_with(
        run_once=True, with_healthcheck=False, printer=ANY
    )


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_create_pool_if_not_found_default(mock_worker):
    """Omitting the flag passes create_pool_if_not_found=True (the default)."""
    invoke_and_assert(
        command=[
            "worker",
            "start",
            "-p",
            "test",
            "--run-once",
            "-t",
            "process",
        ],
        expected_code=0,
    )
    mock_worker.assert_called_once_with(
        name=None,
        work_pool_name="test",
        work_queues=None,
        prefetch_seconds=ANY,
        limit=None,
        heartbeat_interval_seconds=30,
        base_job_template=None,
        create_pool_if_not_found=True,
    )


@pytest.mark.usefixtures("use_hosted_api_server")
def test_start_worker_no_create_pool_if_not_found(mock_worker):
    """--no-create-pool-if-not-found passes create_pool_if_not_found=False to the worker."""
    invoke_and_assert(
        command=[
            "worker",
            "start",
            "-p",
            "test",
            "--run-once",
            "-t",
            "process",
            "--no-create-pool-if-not-found",
        ],
        expected_code=0,
    )
    mock_worker.assert_called_once_with(
        name=None,
        work_pool_name="test",
        work_queues=None,
        prefetch_seconds=ANY,
        limit=None,
        heartbeat_interval_seconds=30,
        base_job_template=None,
        create_pool_if_not_found=False,
    )
    mock_worker.return_value.start.assert_awaited_once_with(
        run_once=True, with_healthcheck=False, printer=ANY
    )


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_worker_joins_existing_pool(work_pool, prefect_client: PrefectClient):
    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            work_pool.name,
            "-n",
            "test-worker",
            "-t",
            "process",
        ],
        expected_code=0,
        expected_output_contains=[
            "Worker 'test-worker' started!",
            "Worker 'test-worker' stopped!",
        ],
    )

    workers = await prefect_client.read_workers_for_work_pool(
        work_pool_name=work_pool.name
    )
    assert workers[0].name == "test-worker"


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_worker_discovers_work_pool_type(
    process_work_pool, prefect_client: PrefectClient
):
    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            process_work_pool.name,
            "-n",
            "test-worker",
        ],
        expected_code=0,
        expected_output_contains=[
            (
                f"Discovered type {process_work_pool.type!r} for work pool"
                f" {process_work_pool.name!r}."
            ),
            "Worker 'test-worker' started!",
            "Worker 'test-worker' stopped!",
        ],
    )

    workers = await prefect_client.read_workers_for_work_pool(
        work_pool_name=process_work_pool.name
    )
    assert workers[0].name == "test-worker"


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_worker_start_fails_informatively_with_bad_type(
    process_work_pool, prefect_client: PrefectClient
):
    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "-p",
            process_work_pool.name,
            "-t",
            "not-a-real-type",
        ],
        expected_code=1,
        expected_output_contains=[
            "Could not find a package for worker type",
            "Unable to start worker. Please ensure you have the necessary"
            " dependencies installed to run your desired worker type.",
        ],
    )


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_worker_does_not_run_with_push_pool(push_work_pool):
    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            push_work_pool.name,
        ],
        expected_code=1,
        expected_output_contains=[
            (
                f"Discovered type {push_work_pool.type!r} for work pool"
                f" {push_work_pool.name!r}."
            ),
            (
                "Workers are not required for push work pools. "
                "See https://www.prefect.io/docs/latest/deploy/infrastructure-examples/serverless "
                "for more details."
            ),
        ],
    )


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_start_worker_without_type_creates_process_work_pool(
    prefect_client: PrefectClient,
):
    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            "not-here",
            "-n",
            "test-worker",
        ],
        expected_code=0,
        expected_output_contains=[
            (
                "Work pool 'not-here' does not exist and no worker type was"
                " provided. Starting a process worker..."
            ),
            "Worker 'test-worker' started!",
            "Worker 'test-worker' stopped!",
        ],
    )

    workers = await prefect_client.read_workers_for_work_pool(work_pool_name="not-here")
    assert workers[0].name == "test-worker"


@pytest.mark.usefixtures("use_hosted_api_server")
async def test_worker_reports_heartbeat_interval(
    prefect_client: PrefectClient, process_work_pool
):
    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            process_work_pool.name,
            "-n",
            "test-worker",
        ],
        expected_code=0,
        expected_output_contains=[
            "Worker 'test-worker' started!",
            "Worker 'test-worker' stopped!",
        ],
    )

    workers = await prefect_client.read_workers_for_work_pool(
        work_pool_name=process_work_pool.name
    )
    assert len(workers) == 1
    assert workers[0].name == "test-worker"
    assert workers[0].heartbeat_interval_seconds == 30


@pytest.mark.usefixtures("use_hosted_api_server")
class TestInstallPolicyOption:
    async def test_install_policy_if_not_present(
        self, kubernetes_work_pool, monkeypatch
    ):
        import prefect.cli._worker_utils

        run_process_mock = AsyncMock()
        lookup_type_mock = MagicMock()
        lookup_type_mock.side_effect = [KeyError, MockKubernetesWorker]
        monkeypatch.setattr(
            "prefect.utilities.processutils.run_process", run_process_mock
        )
        monkeypatch.setattr(prefect.cli._worker_utils, "lookup_type", lookup_type_mock)
        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=[
                "worker",
                "start",
                "--run-once",
                "-p",
                kubernetes_work_pool.name,
                "-n",
                "test-worker",
                "--install-policy=if-not-present",
            ],
            expected_output_contains=[
                "Installing prefect-kubernetes...",
                "Worker 'test-worker' started!",
                "Worker 'test-worker' stopped!",
            ],
        )

        run_process_mock.assert_called_once_with(
            [uv.find_uv_bin(), "pip", "install", "prefect[kubernetes]"],
            stream_output=True,
        )

    @pytest.mark.usefixtures("interactive_console")
    async def test_install_policy_prompt(self, kubernetes_work_pool, monkeypatch):
        import prefect.cli._worker_utils

        run_process_mock = AsyncMock()
        lookup_type_mock = MagicMock()
        lookup_type_mock.side_effect = [KeyError, MockKubernetesWorker]
        monkeypatch.setattr(
            "prefect.utilities.processutils.run_process", run_process_mock
        )
        monkeypatch.setattr(prefect.cli._worker_utils, "lookup_type", lookup_type_mock)
        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=[
                "worker",
                "start",
                "--run-once",
                "-p",
                kubernetes_work_pool.name,
                "-n",
                "test-worker",
            ],
            user_input=readchar.key.ENTER,
            expected_output_contains=[
                "Could not find the Prefect integration library for the",
                "kubernetes",
                "Install the library now?",
                "Installing prefect-kubernetes...",
                "Worker 'test-worker' started!",
                "Worker 'test-worker' stopped!",
            ],
        )

        run_process_mock.assert_called_once_with(
            [uv.find_uv_bin(), "pip", "install", "prefect[kubernetes]"],
            stream_output=True,
        )

    @pytest.mark.usefixtures("interactive_console")
    async def test_install_policy_prompt_decline(self, monkeypatch, prefect_client):
        import prefect.cli._worker_utils

        run_process_mock = AsyncMock()
        lookup_type_mock = MagicMock()
        lookup_type_mock.side_effect = [KeyError, MockKubernetesWorker]
        monkeypatch.setattr(
            "prefect.utilities.processutils.run_process", run_process_mock
        )
        monkeypatch.setattr(prefect.cli._worker_utils, "lookup_type", lookup_type_mock)
        kubernetes_work_pool = await prefect_client.create_work_pool(
            work_pool=WorkPoolCreate(name="test-k8s-work-pool", type="kubernetes")
        )

        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=[
                "worker",
                "start",
                "--run-once",
                "-p",
                kubernetes_work_pool.name,
                "-n",
                "test-worker",
            ],
            expected_code=1,
            user_input="n" + readchar.key.ENTER,
            expected_output_contains=[
                "Unable to start worker. Please ensure you have the necessary"
                " dependencies installed to run your desired worker type."
            ],
        )

        run_process_mock.assert_not_called()

    @pytest.mark.usefixtures("interactive_console")
    async def test_install_policy_if_not_present_overrides_prompt(
        self, kubernetes_work_pool, monkeypatch
    ):
        import prefect.cli._worker_utils

        run_process_mock = AsyncMock()
        lookup_type_mock = MagicMock()
        lookup_type_mock.side_effect = [KeyError, MockKubernetesWorker]
        monkeypatch.setattr(
            "prefect.utilities.processutils.run_process", run_process_mock
        )
        monkeypatch.setattr(prefect.cli._worker_utils, "lookup_type", lookup_type_mock)
        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=[
                "worker",
                "start",
                "--run-once",
                "-p",
                kubernetes_work_pool.name,
                "-n",
                "test-worker",
                "--install-policy=if-not-present",
            ],
            expected_output_contains=[
                "Installing prefect-kubernetes...",
                "Worker 'test-worker' started!",
                "Worker 'test-worker' stopped!",
            ],
        )

        run_process_mock.assert_called_once_with(
            [uv.find_uv_bin(), "pip", "install", "prefect[kubernetes]"],
            stream_output=True,
        )

    @pytest.mark.usefixtures("interactive_console")
    async def test_install_policy_always(self, kubernetes_work_pool, monkeypatch):
        import prefect.cli._worker_utils

        run_process_mock = AsyncMock()
        lookup_type_mock = MagicMock()
        lookup_type_mock.return_value = MockKubernetesWorker
        monkeypatch.setattr(
            "prefect.utilities.processutils.run_process", run_process_mock
        )
        monkeypatch.setattr(prefect.cli._worker_utils, "lookup_type", lookup_type_mock)
        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=[
                "worker",
                "start",
                "--run-once",
                "-p",
                kubernetes_work_pool.name,
                "-n",
                "test-worker",
                "--install-policy=always",
            ],
            expected_output_contains=[
                "Installing prefect-kubernetes...",
                "Worker 'test-worker' started!",
                "Worker 'test-worker' stopped!",
            ],
        )

        run_process_mock.assert_called_once_with(
            [uv.find_uv_bin(), "pip", "install", "prefect[kubernetes]", "--upgrade"],
            stream_output=True,
        )

    @pytest.mark.usefixtures("interactive_console")
    async def test_install_policy_never(self, monkeypatch, prefect_client):
        import prefect.cli._worker_utils

        kubernetes_work_pool = await prefect_client.create_work_pool(
            work_pool=WorkPoolCreate(name="test-k8s-work-pool", type="kubernetes")
        )

        run_process_mock = AsyncMock()
        lookup_type_mock = MagicMock()
        lookup_type_mock.side_effect = KeyError
        monkeypatch.setattr(
            "prefect.utilities.processutils.run_process", run_process_mock
        )
        monkeypatch.setattr(prefect.cli._worker_utils, "lookup_type", lookup_type_mock)
        await run_sync_in_worker_thread(
            invoke_and_assert,
            command=[
                "worker",
                "start",
                "--run-once",
                "-p",
                kubernetes_work_pool.name,
                "-n",
                "test-worker",
                "--install-policy=never",
            ],
            expected_code=1,
            expected_output_contains=[
                "Unable to start worker. Please ensure you have the necessary"
                " dependencies installed to run your desired worker type."
            ],
        )

        run_process_mock.assert_not_called()


async def test_start_with_prefect_agent_type_pool(prefect_client: PrefectClient):
    work_pool = await prefect_client.create_work_pool(
        work_pool=WorkPoolCreate(
            name=f"test-agent-pool-{uuid.uuid4()}", type="prefect-agent"
        )
    )

    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            work_pool.name,
            "-n",
            "test-worker",
        ],
        expected_code=1,
        expected_output_contains=[
            "Workers cannot poll 'prefect-agent' typed work pools, and Prefect"
            " Agents were removed in Prefect 3.",
            "prefect work-pool create '<WORK POOL NAME>' --type process",
            "https://www.prefect.io/docs/v3/how-to-guides/migrate/upgrade-agents-to-workers",
        ],
        expected_output_does_not_contain="prefect agent start",
    )


async def test_start_with_explicit_prefect_agent_type(prefect_client: PrefectClient):
    work_pool = await prefect_client.create_work_pool(
        work_pool=WorkPoolCreate(
            name=f"test-process-pool-{uuid.uuid4()}", type="process"
        )
    )

    await run_sync_in_worker_thread(
        invoke_and_assert,
        command=[
            "worker",
            "start",
            "--run-once",
            "-p",
            work_pool.name,
            "-n",
            "test-worker",
            "-t",
            "prefect-agent",
        ],
        expected_code=1,
        expected_output_contains=[
            "'prefect-agent' is not a worker type; Prefect Agents were removed in"
            " Prefect 3.",
            "Remove `--type` to use the work pool's type",
        ],
        expected_output_does_not_contain=[
            "prefect agent start",
            "Workers cannot poll 'prefect-agent' typed work pools",
        ],
    )


POLL_INTERVAL = 0.5
STARTUP_TIMEOUT = 20
SHUTDOWN_TIMEOUT = 5


async def safe_shutdown(process):
    try:
        with anyio.fail_after(SHUTDOWN_TIMEOUT):
            await process.wait()
    except TimeoutError:
        # try twice in case process.wait() hangs
        with anyio.fail_after(SHUTDOWN_TIMEOUT):
            await process.wait()


@pytest.fixture(scope="function")
async def worker_process(use_hosted_api_server):
    """
    Runs an agent listening to all queues.
    Yields:
        The anyio.Process.
    """
    out = tempfile.TemporaryFile()  # capture output for test assertions

    # Will connect to the same database as normal test clients
    async with open_process(
        command=[
            "prefect",
            "worker",
            "start",
            "--type",
            "process",
            "--pool",
            "my-pool",
            "--name",
            "test-worker",
        ],
        stdout=out,
        stderr=out,
        env={**os.environ, **get_current_settings().to_environment_variables()},
    ) as process:
        process.out = out

        for _ in range(int(STARTUP_TIMEOUT / POLL_INTERVAL)):
            await anyio.sleep(POLL_INTERVAL)
            if out.tell() > 400:
                # Sleep to allow startup to complete
                # TODO: Replace with a healthcheck endpoint
                await anyio.sleep(4)
                break

        assert out.tell() > 400, "The worker did not start up in time"
        assert process.returncode is None, "The worker failed to start up"

        # Yield to the consuming tests
        yield process

        # Then shutdown the process
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        out.close()


class TestWorkerSignalForwarding:
    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="SIGTERM is only used in non-Windows environments",
    )
    async def test_sigint_sends_sigterm(self, worker_process):
        worker_process.send_signal(signal.SIGINT)
        await safe_shutdown(worker_process)
        worker_process.out.seek(0)
        out = worker_process.out.read().decode()

        assert "Sending SIGINT" in out, (
            "When sending a SIGINT, the main process should receive a SIGINT."
            f" Output:\n{out}"
        )
        assert "Worker 'test-worker' stopped!" in out, (
            "When sending a SIGINT, the main process should shutdown gracefully."
            f" Output:\n{out}"
        )

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="SIGTERM is only used in non-Windows environments",
    )
    async def test_sigterm_sends_sigterm_directly(self, worker_process):
        worker_process.send_signal(signal.SIGTERM)
        await safe_shutdown(worker_process)
        worker_process.out.seek(0)
        out = worker_process.out.read().decode()

        assert "Sending SIGINT" in out, (
            "When sending a SIGTERM, the main process should receive a SIGINT."
            f" Output:\n{out}"
        )
        assert "Worker 'test-worker' stopped!" in out, (
            "When sending a SIGTERM, the main process should shutdown gracefully."
            f" Output:\n{out}"
        )

    async def test_sigint_sends_sigterm_then_sigkill(self, worker_process):
        worker_process.send_signal(signal.SIGINT)
        await anyio.sleep(0.1)  # some time needed for the recursive signal handler
        worker_process.send_signal(signal.SIGINT)
        await safe_shutdown(worker_process)
        worker_process.out.seek(0)
        out = worker_process.out.read().decode()

        if sys.platform != "win32":
            assert (
                # either the main PID is still waiting for shutdown, so forwards the SIGKILL
                "Sending SIGKILL" in out
                # or SIGKILL came too late, and the main PID is already closing
                or "KeyboardInterrupt" in out
                or "Worker 'test-worker' stopped!" in out
                or "Aborted." in out
            ), (
                "When sending two SIGINT shortly after each other, the main process should"
                f" first receive a SIGINT and then a SIGKILL. Output:\n{out}"
            )
        else:
            assert "Sending CTRL_BREAK_EVENT" in out, (
                "When sending a SIGINT, the main process should send a CTRL_BREAK_EVENT to"
                f" the worker subprocess. Output:\n{out}"
            )

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="SIGTERM is only used in non-Windows environments",
    )
    async def test_sigterm_sends_sigterm_then_sigkill(self, worker_process):
        worker_process.send_signal(signal.SIGTERM)
        await anyio.sleep(0.1)  # some time needed for the recursive signal handler
        worker_process.send_signal(signal.SIGTERM)
        await safe_shutdown(worker_process)
        worker_process.out.seek(0)
        out = worker_process.out.read().decode()

        assert (
            # either the main PID is still waiting for shutdown, so forwards the SIGKILL
            "Sending SIGKILL" in out
            # or SIGKILL came too late, and the main PID is already closing
            or "KeyboardInterrupt" in out
            or "Worker 'test-worker' stopped!" in out
            or "Aborted." in out
        ), (
            "When sending two SIGTERM shortly after each other, the main process should"
            f" first receive a SIGINT and then a SIGKILL. Output:\n{out}"
        )
