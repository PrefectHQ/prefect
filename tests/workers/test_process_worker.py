import asyncio
import contextvars
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from contextlib import nullcontext
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import anyio
import anyio.abc
import anyio.lowlevel
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import prefect
import prefect.bundles as bundles_module
import prefect.workers.base as base_worker_module
import prefect.workers.process as process_module
from prefect import flow
from prefect.client import schemas as client_schemas
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas import State
from prefect.client.schemas.objects import Deployment, FlowRun, StateType, WorkPool
from prefect.exceptions import TerminationSignal
from prefect.flows import bind_flow_to_infrastructure
from prefect.logging.loggers import flow_run_logger
from prefect.runner import _workspace_starter
from prefect.runner._flow_run_executor import FlowRunExecutorContext
from prefect.runner._process_manager import ProcessHandle
from prefect.runner._starter_bundle import BundleExecutionStarter
from prefect.server import models
from prefect.server.database.orm_models import Flow
from prefect.server.schemas.actions import (
    DeploymentUpdate,
    WorkPoolCreate,
)
from prefect.settings import (
    PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES,
    temporary_settings,
)
from prefect.states import Cancelling, Pending
from prefect.types._datetime import now
from prefect.utilities.processutils import (
    command_to_string,
    setup_signal_handlers_worker,
)
from prefect.workers.process import (
    ProcessWorker,
    ProcessWorkerResult,
)

pytestmark = pytest.mark.clear_db


@flow
def example_process_worker_flow():
    return 1


@pytest.fixture
async def deployment(prefect_client: PrefectClient, flow: Flow):
    deployment_id = await prefect_client.create_deployment(
        flow_id=flow.id,
        name=f"test-process-worker-deployment-{uuid.uuid4()}",
        path=str(
            prefect.__development_base_path__
            / "tests"
            / "test-projects"
            / "import-project"
        ),
        entrypoint="my_module/flow.py:test_flow",
    )
    return await prefect_client.read_deployment(deployment_id)


@pytest.fixture
async def flow_run(deployment: Deployment, prefect_client: PrefectClient):
    flow_run = await prefect_client.create_flow_run_from_deployment(
        deployment_id=deployment.id,
        state=State(
            type=client_schemas.StateType.SCHEDULED,
            state_details=client_schemas.StateDetails(
                scheduled_time=now("UTC") - timedelta(minutes=5)
            ),
        ),
    )

    return flow_run


@pytest.fixture
async def deployment_with_overrides(prefect_client: PrefectClient, flow: Flow):
    deployment_id = await prefect_client.create_deployment(
        flow_id=flow.id,
        name=f"test-process-worker-deployment-{uuid.uuid4()}",
        path=str(
            prefect.__development_base_path__
            / "tests"
            / "test-projects"
            / "import-project"
        ),
        entrypoint="my_module/flow.py:test_flow",
        job_variables={
            "command": "echo hello",
            "env": {"NEW_ENV_VAR": "from_deployment"},
            "working_dir": "/tmp/test",
        },
    )
    deployment = await prefect_client.read_deployment(deployment_id)
    return deployment


@pytest.fixture
async def flow_run_with_deployment_overrides(
    deployment_with_overrides: Deployment, prefect_client: PrefectClient
):
    flow_run = await prefect_client.create_flow_run_from_deployment(
        deployment_id=deployment_with_overrides.id,
        state=State(type=client_schemas.StateType.SCHEDULED),
    )
    return flow_run


@pytest.fixture
async def flow_run_with_overrides(
    deployment: Deployment, prefect_client: PrefectClient
):
    flow_run = await prefect_client.create_flow_run_from_deployment(
        deployment_id=deployment.id,
        state=State(
            type=client_schemas.StateType.SCHEDULED,
            state_details=client_schemas.StateDetails(
                scheduled_time=now("UTC") - timedelta(minutes=5)
            ),
        ),
    )
    await prefect_client.update_flow_run(
        flow_run_id=flow_run.id,
        job_variables={"working_dir": "/tmp/test"},
    )
    return await prefect_client.read_flow_run(flow_run.id)


@pytest.fixture
def mock_open_process(monkeypatch: pytest.MonkeyPatch):
    if sys.platform == "win32":
        monkeypatch.setattr(
            "prefect.utilities.processutils._open_anyio_process", AsyncMock()
        )
        prefect.utilities.processutils._open_anyio_process.return_value.terminate = (  # noqa
            MagicMock()
        )

        yield prefect.utilities.processutils._open_anyio_process  # noqa
    else:
        mock_open_process = AsyncMock()
        monkeypatch.setattr("anyio.open_process", mock_open_process)
        mock_open_process.return_value.terminate = MagicMock()  # noqa

        yield mock_open_process


@pytest.fixture
def mock_workspace_starter(monkeypatch: pytest.MonkeyPatch):
    mock_process = MagicMock(returncode=0, pid=1000)
    handle = ProcessHandle(mock_process)
    starter = MagicMock()

    async def start(_flow_run, task_status=anyio.TASK_STATUS_IGNORED):
        task_status.started(handle)

    starter.start = AsyncMock(side_effect=start)
    starter.hook_runner.run_cancellation_hooks = AsyncMock()
    starter.hook_runner.run_crashed_hooks = AsyncMock()
    starter_factory = MagicMock(return_value=starter)
    monkeypatch.setattr(
        "prefect.workers.process.WorkspaceResolvingEngineCommandStarter",
        starter_factory,
    )
    return starter_factory


@pytest.fixture
def mock_engine_starter(monkeypatch: pytest.MonkeyPatch):
    mock_process = MagicMock(returncode=0, pid=1000)
    handle = ProcessHandle(mock_process)
    starter = MagicMock()

    async def start(_flow_run, task_status=anyio.TASK_STATUS_IGNORED):
        task_status.started(handle)

    starter.start = AsyncMock(side_effect=start)
    starter_factory = MagicMock(return_value=starter)
    monkeypatch.setattr(
        "prefect.workers.process.EngineCommandStarter",
        starter_factory,
        raising=False,
    )
    return starter_factory


@pytest.fixture
def fake_uv(tmp_path: Path) -> tuple[Path, Path]:
    bin_directory = tmp_path / "fake-bin"
    bin_directory.mkdir()
    capture_path = tmp_path / "uv-command.json"
    uv_path = bin_directory / "uv"
    uv_path.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "import os\n"
        "import sys\n"
        "with open(os.environ['UV_CAPTURE_PATH'], 'w') as capture:\n"
        "    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd()}, capture)\n"
    )
    uv_path.chmod(0o700)
    return bin_directory, capture_path


@pytest.fixture(autouse=True)
def tmp_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.chdir(str(tmp_path))
    yield


@pytest.fixture
async def process_work_pool(session: AsyncSession):
    job_template = ProcessWorker.get_default_base_job_template()

    wp = await models.workers.create_work_pool(
        session=session,
        work_pool=WorkPoolCreate.model_construct(
            _fields_set=WorkPoolCreate.model_fields_set,
            name="test-worker-pool",
            type="test",
            description="None",
            base_job_template=job_template,
        ),
    )
    await session.commit()
    return wp


@pytest.fixture
async def work_pool_with_default_env(session: AsyncSession):
    job_template = ProcessWorker.get_default_base_job_template()
    job_template["variables"]["properties"]["env"]["default"] = {
        "CONFIG_ENV_VAR": "from_job_configuration"
    }
    wp = await models.workers.create_work_pool(
        session=session,
        work_pool=WorkPoolCreate.model_construct(
            _fields_set=WorkPoolCreate.model_fields_set,
            name="wp-1",
            type="test",
            description="None",
            base_job_template=job_template,
        ),
    )
    await session.commit()
    return wp


async def test_worker_process_run_flow_run(
    flow_run: FlowRun,
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
    prefect_client: PrefectClient,
):
    async with ProcessWorker(
        work_pool_name=process_work_pool.name,
    ) as worker:
        result = await worker.run(
            flow_run,
            configuration=await worker.job_configuration.resolve_for_flow_run(
                flow_run,
                client=worker.client,
                work_pool=worker.work_pool,
                worker_name=worker.name,
                worker_id=worker.backend_id,
            ),
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0

        flow_run = await prefect_client.read_flow_run(flow_run.id)
        assert flow_run.state is not None
        assert flow_run.state.type == StateType.COMPLETED


async def test_process_worker_preserves_handled_failed_outcome(
    prefect_client: PrefectClient,
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    flow_id = await prefect_client.create_flow(flow=example_process_worker_flow)
    deployment_id = await prefect_client.create_deployment(
        flow_id=flow_id,
        name=f"test-process-worker-failed-deployment-{uuid.uuid4()}",
        path=str(
            prefect.__development_base_path__
            / "tests"
            / "test-projects"
            / "import-project"
        ),
        entrypoint="my_module/flow.py:failed_flow",
    )
    flow_run = await prefect_client.create_flow_run_from_deployment(
        deployment_id=deployment_id,
        state=State(
            type=client_schemas.StateType.SCHEDULED,
            state_details=client_schemas.StateDetails(
                scheduled_time=now("UTC") - timedelta(minutes=5)
            ),
        ),
    )
    crash_marker = tmp_path / "crash-hook-ran"
    monkeypatch.setenv("PREFECT_TEST_PROCESS_WORKER_CRASH_MARKER", str(crash_marker))

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        result = await worker._submit_run_and_capture_errors(flow_run)

    assert isinstance(result, ProcessWorkerResult)
    assert result.status_code == 0
    flow_run = await prefect_client.read_flow_run(flow_run.id)
    assert flow_run.state is not None
    assert flow_run.state.is_failed()
    assert not crash_marker.exists()


async def test_worker_process_run_flow_run_with_env_variables_job_config_defaults(
    flow_run: FlowRun,
    mock_workspace_starter: MagicMock,
    work_pool_with_default_env: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EXISTING_ENV_VAR", "from_os")

    async with ProcessWorker(
        work_pool_name=work_pool_with_default_env.name,
    ) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        assert configuration.working_dir is None, (
            "This test assumes no configured working_dir"
        )
        result = await worker.run(
            flow_run,
            configuration=configuration,
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0

    call_kwargs = mock_workspace_starter.call_args.kwargs

    # should always execute in a tmp directory if working_dir not provided
    workspace_root = call_kwargs.pop("workspace_root")
    source_cwd = call_kwargs.pop("source_cwd")
    assert "tmp" in str(workspace_root)
    assert source_cwd == workspace_root
    assert call_kwargs == {
        "command": None,
        "environment": configuration.env,
        "stream_output": configuration.stream_output,
        "control_channel": ANY,
    }

    assert configuration.env["CONFIG_ENV_VAR"] == "from_job_configuration"
    assert configuration.env["EXISTING_ENV_VAR"] == "from_os"


async def test_worker_process_run_flow_run_with_env_variables_from_overrides(
    flow_run_with_deployment_overrides: FlowRun,
    mock_engine_starter: MagicMock,
    mock_workspace_starter: MagicMock,
    work_pool_with_default_env: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EXISTING_ENV_VAR", "from_os")

    async with ProcessWorker(
        work_pool_name=work_pool_with_default_env.name,
    ) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run_with_deployment_overrides,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        result = await worker.run(
            flow_run_with_deployment_overrides,
            configuration=configuration,
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0

    resolved_working_dir = configuration.working_dir.resolve()
    mock_workspace_starter.assert_not_called()
    mock_engine_starter.assert_called_once_with(
        command=configuration.command,
        cwd=resolved_working_dir,
        env=configuration.env,
        stream_output=configuration.stream_output,
        control_channel=mock_engine_starter.call_args.kwargs["control_channel"],
    )
    assert configuration.env["NEW_ENV_VAR"] == "from_deployment"
    assert configuration.env["EXISTING_ENV_VAR"] == "from_os"


async def test_flow_run_without_job_vars(
    flow_run_with_deployment_overrides: FlowRun,
    work_pool_with_default_env: WorkPool,
    prefect_client: PrefectClient,
):
    assert flow_run_with_deployment_overrides.deployment_id is not None
    deployment = await prefect_client.read_deployment(
        flow_run_with_deployment_overrides.deployment_id
    )

    async with ProcessWorker(
        work_pool_name=work_pool_with_default_env.name,
    ) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run_with_deployment_overrides,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        assert str(configuration.working_dir) == deployment.job_variables["working_dir"]


async def test_flow_run_vars_take_precedence(
    flow_run_with_overrides: FlowRun,
    work_pool_with_default_env: WorkPool,
    session: AsyncSession,
):
    assert flow_run_with_overrides.deployment_id is not None
    assert flow_run_with_overrides.job_variables is not None
    await models.deployments.update_deployment(
        session=session,
        deployment_id=flow_run_with_overrides.deployment_id,
        deployment=DeploymentUpdate(
            job_variables={"working_dir": "/deployment/tmp/test"},
        ),
    )
    await session.commit()

    async with ProcessWorker(
        work_pool_name=work_pool_with_default_env.name,
    ) as worker:
        config = await worker.job_configuration.resolve_for_flow_run(
            flow_run_with_overrides,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        assert (
            str(config.working_dir)
            == flow_run_with_overrides.job_variables["working_dir"]
        )


async def test_flow_run_vars_and_deployment_vars_get_merged(
    flow_run_with_overrides: FlowRun,
    work_pool_with_default_env: WorkPool,
    session: AsyncSession,
):
    assert flow_run_with_overrides.deployment_id is not None
    assert flow_run_with_overrides.job_variables is not None
    await models.deployments.update_deployment(
        session=session,
        deployment_id=flow_run_with_overrides.deployment_id,
        deployment=DeploymentUpdate(
            job_variables={"stream_output": False},
        ),
    )
    await session.commit()

    async with ProcessWorker(
        work_pool_name=work_pool_with_default_env.name,
    ) as worker:
        config = await worker.job_configuration.resolve_for_flow_run(
            flow_run_with_overrides,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        assert (
            str(config.working_dir)
            == flow_run_with_overrides.job_variables["working_dir"]
        )
        assert config.stream_output is False


async def test_process_worker_working_dir_override(
    flow_run: FlowRun,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
):
    path_override_value = "/tmp/test"

    # Check default is not the mock_path
    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        result = await worker.run(
            flow_run=flow_run,
            configuration=configuration,
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0
        assert mock_workspace_starter.call_args.kwargs["workspace_root"] != Path(
            path_override_value
        )

    assert flow_run.deployment_id is not None
    # Check mock_path is used after setting the override
    await prefect_client.update_deployment(
        deployment_id=flow_run.deployment_id,
        deployment=client_schemas.actions.DeploymentUpdate(
            job_variables={"working_dir": path_override_value},
        ),
    )
    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        result = await worker.run(
            flow_run=flow_run,
            configuration=configuration,
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0
        assert (
            mock_workspace_starter.call_args.kwargs["workspace_root"]
            == Path(path_override_value).resolve()
        )


@pytest.fixture
def uv_project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A project directory that satisfies every auto-`uv run` condition."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\n"
        "name = 'test-project'\n"
        "version = '0.1.0'\n"
        "dependencies = ['prefect']\n"
    )
    monkeypatch.setattr(
        "prefect.runner._uv_command.shutil.which",
        lambda executable, path=None: "/opt/bin/uv" if executable == "uv" else None,
    )
    return tmp_path


@pytest.fixture
def pulled_uv_project(tmp_path: Path) -> Path:
    source_repo = tmp_path / "source-repo"
    flow_file = source_repo / "flows" / "hello.py"
    flow_file.parent.mkdir(parents=True)
    flow_file.write_text(
        "from prefect import flow\n\n@flow\ndef hello():\n    return 'hello'\n"
    )
    source_repo.joinpath("pyproject.toml").write_text(
        "[project]\n"
        "name = 'process-worker-pull-test'\n"
        "version = '0.1.0'\n"
        "dependencies = ['prefect']\n"
    )
    subprocess.run(["git", "init"], cwd=source_repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "process-worker@example.com"],
        cwd=source_repo,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Process Worker"],
        cwd=source_repo,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=source_repo, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=source_repo, check=True)
    return source_repo


async def run_flow_run_with_job_variables(
    flow_run: FlowRun,
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    job_variables: dict[str, Any],
) -> None:
    assert flow_run.deployment_id is not None
    await prefect_client.update_deployment(
        deployment_id=flow_run.deployment_id,
        deployment=client_schemas.actions.DeploymentUpdate(
            job_variables=job_variables,
        ),
    )
    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        await worker.run(flow_run=flow_run, configuration=configuration)


async def test_process_worker_uses_auto_uv_command_for_project_working_dir(
    flow_run: FlowRun,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    uv_project: Path,
):
    with temporary_settings({PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES: True}):
        await run_flow_run_with_job_variables(
            flow_run,
            process_work_pool,
            prefect_client,
            {"working_dir": str(uv_project)},
        )

    assert mock_workspace_starter.call_args.kwargs["command"] is None
    assert mock_workspace_starter.call_args.kwargs["workspace_root"] == uv_project


async def test_process_worker_auto_uv_command_uses_absolute_project_path(
    flow_run: FlowRun,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
    uv_project: Path,
):
    # `uv` resolves `--project` relative to the flow run's working directory, so a
    # relative working directory must still produce an absolute project path
    monkeypatch.chdir(uv_project.parent)

    with temporary_settings({PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES: True}):
        await run_flow_run_with_job_variables(
            flow_run,
            process_work_pool,
            prefect_client,
            {"working_dir": uv_project.name},
        )

    assert mock_workspace_starter.call_args.kwargs["workspace_root"] == uv_project


async def test_process_worker_preserves_explicitly_configured_engine_command(
    flow_run: FlowRun,
    mock_engine_starter: MagicMock,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    uv_project: Path,
):
    with temporary_settings({PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES: True}):
        await run_flow_run_with_job_variables(
            flow_run,
            process_work_pool,
            prefect_client,
            {
                "working_dir": str(uv_project),
                "command": "python -m prefect.engine",
            },
        )

    mock_workspace_starter.assert_not_called()
    assert mock_engine_starter.call_args.kwargs["command"] == (
        "python -m prefect.engine"
    )


async def test_process_worker_auto_uv_command_honors_job_variable_env(
    flow_run: FlowRun,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    uv_project: Path,
):
    # The worker process itself does not have auto-install enabled
    with temporary_settings({PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES: False}):
        await run_flow_run_with_job_variables(
            flow_run,
            process_work_pool,
            prefect_client,
            {
                "working_dir": str(uv_project),
                "env": {"PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES": "true"},
            },
        )

    assert (
        mock_workspace_starter.call_args.kwargs["environment"][
            "PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES"
        ]
        == "true"
    )


async def test_process_worker_resolves_auto_uv_after_git_clone(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    pulled_uv_project: Path,
    fake_uv: tuple[Path, Path],
):
    bin_directory, capture_path = fake_uv
    flow_id = await prefect_client.create_flow_from_name("pulled-auto-uv")
    deployment_id = await prefect_client.create_deployment(
        flow_id=flow_id,
        name="pulled-auto-uv",
        entrypoint="flows/hello.py:hello",
        pull_steps=[
            {
                "prefect.deployments.steps.git_clone": {
                    "repository": pulled_uv_project.as_uri(),
                    "clone_directory_name": "checkout",
                }
            }
        ],
        job_variables={
            "env": {
                "PATH": os.pathsep.join(
                    [str(bin_directory), os.environ.get("PATH", "")]
                ),
                "PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES": "true",
                "UV_CAPTURE_PATH": str(capture_path),
            }
        },
    )
    flow_run = await prefect_client.create_flow_run_from_deployment(
        deployment_id=deployment_id,
        state=State(type=client_schemas.StateType.SCHEDULED),
    )

    with temporary_settings({PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES: False}):
        async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
            configuration = await worker.job_configuration.resolve_for_flow_run(
                flow_run,
                client=worker.client,
                work_pool=worker.work_pool,
                worker_name=worker.name,
                worker_id=worker.backend_id,
            )
            await worker.run(flow_run=flow_run, configuration=configuration)

    captured = json.loads(capture_path.read_text())
    checkout = Path(captured["cwd"])
    assert checkout.name == "checkout"
    assert captured["argv"] == [
        "run",
        "--no-default-groups",
        "--project",
        str(checkout),
        str(
            Path(_workspace_starter.__file__).with_name(
                "_workspace_runtime_bootstrap.py"
            )
        ),
        "engine",
        "flows/hello.py:hello",
    ]


async def test_process_worker_resolves_auto_uv_for_preexisting_project(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    tmp_path: Path,
    fake_uv: tuple[Path, Path],
):
    bin_directory, capture_path = fake_uv
    project = tmp_path / "preexisting-project"
    flow_file = project / "flows" / "hello.py"
    flow_file.parent.mkdir(parents=True)
    flow_file.write_text(
        "from prefect import flow\n\n@flow\ndef hello():\n    return 'hello'\n"
    )
    project.joinpath("pyproject.toml").write_text(
        "[project]\n"
        "name = 'preexisting-process-worker-test'\n"
        "version = '0.1.0'\n"
        "dependencies = ['prefect']\n"
    )

    flow_id = await prefect_client.create_flow_from_name("preexisting-auto-uv")
    deployment_id = await prefect_client.create_deployment(
        flow_id=flow_id,
        name="preexisting-auto-uv",
        path=str(project),
        entrypoint="flows/hello.py:hello",
        job_variables={
            "working_dir": str(project),
            "env": {
                "PATH": os.pathsep.join(
                    [str(bin_directory), os.environ.get("PATH", "")]
                ),
                "PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES": "true",
                "UV_CAPTURE_PATH": str(capture_path),
            },
        },
    )
    flow_run = await prefect_client.create_flow_run_from_deployment(
        deployment_id=deployment_id,
        state=State(type=client_schemas.StateType.SCHEDULED),
    )

    with temporary_settings({PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES: False}):
        async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
            configuration = await worker.job_configuration.resolve_for_flow_run(
                flow_run,
                client=worker.client,
                work_pool=worker.work_pool,
                worker_name=worker.name,
                worker_id=worker.backend_id,
            )
            await worker.run(flow_run=flow_run, configuration=configuration)

    captured = json.loads(capture_path.read_text())
    assert Path(captured["cwd"]) == project
    assert captured["argv"] == [
        "run",
        "--no-default-groups",
        "--project",
        str(project),
        str(
            Path(_workspace_starter.__file__).with_name(
                "_workspace_runtime_bootstrap.py"
            )
        ),
        "engine",
        "flows/hello.py:hello",
    ]


async def test_process_worker_keeps_engine_command_without_project(
    flow_run: FlowRun,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
):
    with temporary_settings({PREFECT_RUNNER_AUTO_INSTALL_DEPENDENCIES: True}):
        async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
            configuration = await worker.job_configuration.resolve_for_flow_run(
                flow_run,
                client=worker.client,
                work_pool=worker.work_pool,
                worker_name=worker.name,
                worker_id=worker.backend_id,
            )
            await worker.run(flow_run=flow_run, configuration=configuration)

    assert mock_workspace_starter.call_args.kwargs["command"] is None


async def test_process_worker_stream_output_override(
    flow_run: FlowRun,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
):
    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        result = await worker.run(
            flow_run=flow_run,
            configuration=configuration,
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0
        assert mock_workspace_starter.call_args.kwargs["stream_output"] is True

    assert flow_run.deployment_id is not None
    await prefect_client.update_deployment(
        deployment_id=flow_run.deployment_id,
        deployment=client_schemas.actions.DeploymentUpdate(
            job_variables={"stream_output": False},
        ),
    )

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        result = await worker.run(
            flow_run=flow_run,
            configuration=configuration,
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0
        assert mock_workspace_starter.call_args.kwargs["stream_output"] is False


async def test_process_worker_leaves_pull_steps_to_explicit_command(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    output_marker = "PULL_STEP_MUST_NOT_RUN_IN_WORKER"
    project = tmp_path / "quiet-project"
    project.mkdir()
    project.joinpath("flow.py").write_text(
        "from prefect import flow\n\n@flow\ndef hello():\n    pass\n"
    )
    flow_id = await prefect_client.create_flow_from_name("quiet-pull-step")
    deployment_id = await prefect_client.create_deployment(
        flow_id=flow_id,
        name="quiet-pull-step",
        entrypoint="flow.py:hello",
        pull_steps=[
            {
                "prefect.deployments.steps.run_shell_script": {
                    "script": command_to_string(
                        [sys.executable, "-c", f"print({output_marker!r})"]
                    )
                }
            }
        ],
        job_variables={
            "working_dir": str(project),
            "command": command_to_string([sys.executable, "-c", "pass"]),
            "stream_output": True,
        },
    )
    flow_run = await prefect_client.create_flow_run_from_deployment(
        deployment_id=deployment_id,
        state=State(type=client_schemas.StateType.SCHEDULED),
    )

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        await worker.run(flow_run=flow_run, configuration=configuration)

    captured = capfd.readouterr()
    assert output_marker not in captured.out
    assert output_marker not in captured.err


async def test_process_worker_executes_flow_run_with_workspace_starter(
    flow_run: FlowRun,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
):
    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        assert configuration.working_dir is None, (
            "This test assumes no configured working_dir"
        )
        result = await worker.run(
            flow_run=flow_run,
            configuration=configuration,
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0

        call_kwargs = mock_workspace_starter.call_args.kwargs

        # should always execute in a tmp directory if working_dir not provided
        workspace_root = call_kwargs.pop("workspace_root")
        source_cwd = call_kwargs.pop("source_cwd")
        assert "tmp" in str(workspace_root)
        assert source_cwd == workspace_root
        assert call_kwargs == {
            "command": None,
            "environment": configuration.env,
            "stream_output": configuration.stream_output,
            "control_channel": ANY,
        }


async def test_process_worker_command_override(
    deployment_with_overrides: Deployment,
    flow_run_with_deployment_overrides: FlowRun,
    mock_engine_starter: MagicMock,
    mock_workspace_starter: MagicMock,
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
):
    override_command = deployment_with_overrides.job_variables["command"]
    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        configuration = await worker.job_configuration.resolve_for_flow_run(
            flow_run_with_deployment_overrides,
            client=worker.client,
            work_pool=worker.work_pool,
            worker_name=worker.name,
            worker_id=worker.backend_id,
        )
        result = await worker.run(
            flow_run=flow_run_with_deployment_overrides,
            configuration=configuration,
        )

        assert isinstance(result, ProcessWorkerResult)
        assert result.status_code == 0
        resolved_working_dir = configuration.working_dir.resolve()
        mock_workspace_starter.assert_not_called()
        mock_engine_starter.assert_called_once_with(
            command=override_command,
            cwd=resolved_working_dir,
            env=configuration.env,
            stream_output=configuration.stream_output,
            control_channel=mock_engine_starter.call_args.kwargs["control_channel"],
        )


async def test_task_status_receives_pid(
    process_work_pool: WorkPool,
    flow_run: FlowRun,
):
    fake_status = MagicMock(spec=anyio.abc.TaskStatus)
    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        result = await worker.run(
            flow_run=flow_run,
            configuration=await worker.job_configuration.resolve_for_flow_run(
                flow_run,
                client=worker.client,
                work_pool=worker.work_pool,
                worker_name=worker.name,
                worker_id=worker.backend_id,
            ),
            task_status=fake_status,
        )

        fake_status.started.assert_called_once_with(int(result.identifier))


async def test_submit_adhoc_run_with_existing_flow_run_reuses_id(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that _submit_adhoc_run with flow_run parameter reuses the flow run ID."""
    # Mock bundle execution to prevent actually running the flow
    mock_submit = AsyncMock()
    monkeypatch.setattr(
        "prefect.runner._flow_run_executor.FlowRunExecutor.submit", mock_submit
    )

    @flow
    def test_flow():
        return "success"

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        # Create an initial flow run
        initial_flow_run = await prefect_client.create_flow_run(
            test_flow,
            parameters={},
            state=client_schemas.State(type=client_schemas.StateType.FAILED),
        )

        # Call _submit_adhoc_run with the existing flow run to retry it
        await worker._submit_adhoc_run(
            flow=test_flow,
            parameters={},
            flow_run=initial_flow_run,
        )

        # The flow run should have been reused (same ID) and state set to Pending
        retried_flow_run = await prefect_client.read_flow_run(initial_flow_run.id)

        # State should be Pending (set before retry execution)
        assert retried_flow_run.state is not None
        assert retried_flow_run.state.type == client_schemas.StateType.PENDING


async def test_submit_adhoc_run_with_existing_flow_run_sets_pending_state(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that _submit_adhoc_run sets the state to Pending when retrying."""
    # Mock bundle execution to prevent actually running the flow
    mock_submit = AsyncMock()
    monkeypatch.setattr(
        "prefect.runner._flow_run_executor.FlowRunExecutor.submit", mock_submit
    )

    @flow
    def test_flow():
        return "done"

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        # Create an initial flow run with FAILED state
        initial_flow_run = await prefect_client.create_flow_run(
            test_flow,
            parameters={},
            state=client_schemas.State(type=client_schemas.StateType.FAILED),
        )

        # Verify initial state is FAILED
        assert initial_flow_run.state is not None
        assert initial_flow_run.state.type == client_schemas.StateType.FAILED

        # Call _submit_adhoc_run with the existing flow run
        await worker._submit_adhoc_run(
            flow=test_flow,
            parameters={},
            flow_run=initial_flow_run,
        )

        # The bundle should have been submitted (which means state was set to Pending first)
        mock_submit.assert_awaited_once()

        # Verify the flow run state was set to Pending before execution
        retried_flow_run = await prefect_client.read_flow_run(initial_flow_run.id)
        # The state should have been set to Pending (or a subsequent state after execution)
        # Since we mocked bundle execution, the state should still be Pending
        assert retried_flow_run.state is not None
        assert retried_flow_run.state.type == client_schemas.StateType.PENDING


async def test_submit_adhoc_run_without_flow_run_creates_new_run(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that _submit_adhoc_run creates a new flow run when flow_run is None."""
    # Mock bundle execution to prevent actually running the flow
    mock_submit = AsyncMock()
    monkeypatch.setattr(
        "prefect.runner._flow_run_executor.FlowRunExecutor.submit", mock_submit
    )

    @flow
    def test_flow():
        return "new run"

    # Get initial count of flow runs
    initial_flow_runs = await prefect_client.read_flow_runs()
    initial_count = len(initial_flow_runs)

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        # Call _submit_adhoc_run without flow_run parameter
        await worker._submit_adhoc_run(
            flow=test_flow,
            parameters={},
        )

    # A new flow run should have been created
    final_flow_runs = await prefect_client.read_flow_runs()
    assert len(final_flow_runs) > initial_count


async def test_submit_adhoc_run_crashes_when_bundle_creation_fails(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    tmp_path: Path,
):
    @flow
    def test_flow() -> None:
        pass

    bound_flow = bind_flow_to_infrastructure(
        flow=test_flow,
        work_pool=process_work_pool.name,
        worker_cls=ProcessWorker,
        include_files=["config.yaml"],
        include_files_base_dir=tmp_path / "missing",
    )
    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        with pytest.warns(FutureWarning):
            future = await worker.submit(bound_flow)

    flow_run = await prefect_client.read_flow_run(future.flow_run_id)
    assert flow_run.state is not None
    assert flow_run.state.is_crashed()
    assert flow_run.state.message is not None
    assert "include_files_base_dir" in flow_run.state.message


async def test_submit_adhoc_run_passes_worker_id_for_attribution(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """_submit_adhoc_run should pass worker_id to prepare_for_flow_run for attribution."""
    mock_submit = AsyncMock()
    monkeypatch.setattr(
        "prefect.runner._flow_run_executor.FlowRunExecutor.submit", mock_submit
    )

    @flow
    def test_flow():
        return "attribution"

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        worker.backend_id = uuid.uuid4()

        from prefect.workers.process import ProcessJobConfiguration

        original_prepare = ProcessJobConfiguration.prepare_for_flow_run
        prepare_calls: list[dict] = []

        def tracking_prepare(self, flow_run, **kwargs):
            prepare_calls.append(kwargs)
            return original_prepare(self, flow_run, **kwargs)

        monkeypatch.setattr(
            ProcessJobConfiguration, "prepare_for_flow_run", tracking_prepare
        )

        await worker._submit_adhoc_run(
            flow=test_flow,
            parameters={},
        )

    assert len(prepare_calls) == 1
    assert prepare_calls[0]["worker_id"] == worker.backend_id
    assert prepare_calls[0]["worker_name"] == worker.name


@pytest.fixture
def skip_bundle_dependency_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    # Bundles record `uv pip freeze` output as dependencies and install them before
    # execution; an empty freeze keeps these tests from installing anything.
    monkeypatch.setattr(
        bundles_module.subprocess, "check_output", MagicMock(return_value=b"")
    )


async def test_submit_adhoc_run_executes_bundle_through_flow_run_executor(
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    starter_spy = MagicMock(wraps=BundleExecutionStarter)
    monkeypatch.setattr(process_module, "BundleExecutionStarter", starter_spy)

    captured: dict[str, Any] = {}
    original_create_executor = FlowRunExecutorContext.create_executor

    def capture_create_executor(
        self_ctx: FlowRunExecutorContext, *args: Any, **kwargs: Any
    ) -> Any:
        captured.update(
            kwargs, flow_run=args[0], control_channel=self_ctx.control_channel
        )
        executor = original_create_executor(self_ctx, *args, **kwargs)
        executor.submit = AsyncMock(return_value=None)
        captured["submit"] = executor.submit
        return executor

    monkeypatch.setattr(
        FlowRunExecutorContext, "create_executor", capture_create_executor
    )

    @flow
    def test_flow():
        return "adhoc"

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        await worker._submit_adhoc_run(
            flow=test_flow,
            parameters={},
            job_variables={
                "working_dir": str(tmp_path),
                "env": {"ADHOC_TEST_VAR": "present"},
            },
        )

    captured["submit"].assert_awaited_once()
    # The worker already created the flow run as Pending.
    assert captured["propose_submitting"] is False

    starter_kwargs = starter_spy.call_args.kwargs
    assert starter_kwargs["bundle"]["flow_run"]["id"] == str(captured["flow_run"].id)
    assert starter_kwargs["cwd"] == tmp_path
    assert starter_kwargs["env"]["ADHOC_TEST_VAR"] == "present"
    assert starter_kwargs["control_channel"] is captured["control_channel"]

    # Runner-side hooks resolve to the submitted flow object.
    assert await captured["resolve_flow"](captured["flow_run"]) is test_flow


@pytest.mark.usefixtures("use_hosted_api_server", "skip_bundle_dependency_capture")
async def test_submit_adhoc_run_cancels_bundle_and_runs_cancellation_hooks(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    caplog: pytest.LogCaptureFixture,
):
    @flow
    def flow_to_cancel():
        time.sleep(100)

    @flow_to_cancel.on_cancellation
    def log_cancellation(flow: Any, flow_run: Any, state: Any) -> None:
        flow_run_logger(flow_run, flow).info("This ad hoc flow was cancelled!")

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        async with anyio.create_task_group() as tg:
            flow_run = await tg.start(
                partial(worker._submit_adhoc_run, flow=flow_to_cancel, parameters={})
            )

            with anyio.fail_after(60):
                while True:
                    flow_run = await prefect_client.read_flow_run(flow_run.id)
                    assert flow_run.state is not None
                    if flow_run.state.is_running():
                        break
                    await anyio.sleep(0.5)

            await prefect_client.set_flow_run_state(
                flow_run_id=flow_run.id, state=Cancelling()
            )

    flow_run = await prefect_client.read_flow_run(flow_run.id)
    assert flow_run.state is not None
    assert flow_run.state.is_cancelled()
    assert "This ad hoc flow was cancelled!" in caplog.text


@pytest.mark.usefixtures("use_hosted_api_server", "skip_bundle_dependency_capture")
async def test_submit_adhoc_run_runs_crashed_hooks_once(
    process_work_pool: WorkPool,
    prefect_client: PrefectClient,
    tmp_path: Path,
):
    hook_marker = tmp_path / "crashed-hook.txt"

    @flow
    def crashing_flow():
        os._exit(7)

    @crashing_flow.on_crashed
    def record_crash(flow: Any, flow_run: Any, state: Any) -> None:
        with hook_marker.open("a") as marker:
            marker.write("ran\n")

    async with ProcessWorker(work_pool_name=process_work_pool.name) as worker:
        async with anyio.create_task_group() as tg:
            flow_run = await tg.start(
                partial(worker._submit_adhoc_run, flow=crashing_flow, parameters={})
            )

    flow_run = await prefect_client.read_flow_run(flow_run.id)
    assert flow_run.state is not None
    assert flow_run.state.is_crashed()
    assert hook_marker.read_text().splitlines() == ["ran"]


@pytest.mark.parametrize("signal_count", [0, 1, 2])
async def test_process_worker_restores_existing_loop_sigterm_handler(
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
    signal_count: int,
):
    """After draining, replay only a single consumed signal to the original loop callback."""
    loop = asyncio.get_running_loop()
    marker = contextvars.ContextVar("sigterm_context")
    marker.set("application")
    original_context = contextvars.copy_context()
    marker.set("worker")
    observed: list[tuple[str, int]] = []

    def original_callback(value: int) -> None:
        observed.append((marker.get(), value))

    previous_handler = asyncio.Handle(
        original_callback, (42,), loop, context=original_context
    )
    registered_handlers: list[tuple[int, asyncio.Handle]] = []
    removed_signals: list[int] = []
    raw_handler = MagicMock()

    monkeypatch.setattr("prefect.workers.base.sys.platform", "linux")
    monkeypatch.setattr("prefect.workers.base.signal.getsignal", lambda _: raw_handler)
    monkeypatch.setattr(
        loop, "_signal_handlers", {signal.SIGTERM: previous_handler}, raising=False
    )
    monkeypatch.setattr(
        loop,
        "add_signal_handler",
        lambda sig, callback, *args: registered_handlers.append(
            (sig, asyncio.Handle(callback, args, loop))
        ),
    )
    monkeypatch.setattr(
        loop,
        "remove_signal_handler",
        lambda sig: removed_signals.append(sig) or True,
    )

    worker = ProcessWorker(work_pool_name=process_work_pool.name)
    monkeypatch.setattr(worker, "get_and_submit_flow_runs", AsyncMock())
    monkeypatch.setattr(worker, "_sync_and_initialize", AsyncMock())
    active = anyio.Event()
    release = anyio.Event()
    started = anyio.Event()
    original_emit = worker._emit_worker_started_event

    async def hold_active_run() -> None:
        active.set()
        await release.wait()

    async def emit():
        if signal_count:
            worker._runs_task_group.start_soon(hold_active_run)
        return await original_emit()

    monkeypatch.setattr(worker, "_emit_worker_started_event", emit)
    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(
                partial(
                    worker.start,
                    run_once=not signal_count,
                    printer=lambda message: (
                        started.set() if message.endswith("started!") else None
                    ),
                )
            )
            if signal_count:
                await started.wait()
                await active.wait()
                for _ in range(signal_count):
                    registered_handlers[0][1]._run()
                await anyio.sleep(0)
                assert observed == ([("application", 42)] if signal_count == 2 else [])
                release.set()

    # The single-signal replay is queued only after the run and teardown finish.
    await anyio.sleep(0)
    assert observed == ([("application", 42)] if signal_count else [])
    assert len(registered_handlers) == 2
    assert registered_handlers[0][0] == signal.SIGTERM
    assert registered_handlers[1][0] == signal.SIGTERM
    registered_handlers[1][1]._run()
    assert observed[-1] == ("application", 42)
    assert removed_signals == []
    raw_handler.assert_not_called()


async def test_process_workers_share_sigterm_handler(
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
):
    """One signal stops every worker sharing an event loop."""
    loop = asyncio.get_running_loop()
    handlers: list[Any] = []
    monkeypatch.setattr("prefect.workers.base.sys.platform", "linux")
    monkeypatch.setattr(
        loop,
        "add_signal_handler",
        lambda sig, cb, *args: handlers.append(cb),
    )
    monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: True)
    monkeypatch.setattr(
        "prefect.workers.base.signal.getsignal", lambda sig: signal.SIG_DFL
    )
    monkeypatch.setattr("prefect.workers.base.signal.signal", lambda sig, h: None)

    started = [anyio.Event(), anyio.Event()]
    workers = [ProcessWorker(work_pool_name=process_work_pool.name) for _ in range(2)]
    for worker in workers:
        monkeypatch.setattr(worker, "get_and_submit_flow_runs", AsyncMock())
        monkeypatch.setattr(worker, "_sync_and_initialize", AsyncMock())

    async with anyio.create_task_group() as group:
        for index, worker in enumerate(workers):
            group.start_soon(
                partial(worker.start, printer=lambda _, i=index: started[i].set())
            )
        for event in started:
            await event.wait()
        assert len(handlers) == 1
        handlers[0]()

    assert len(handlers) == 1


@pytest.mark.parametrize("second_drains", [True, False])
async def test_process_worker_does_not_poll_when_setup_finishes_after_sigterm(
    monkeypatch: pytest.MonkeyPatch,
    second_drains: bool,
):
    loop = asyncio.get_running_loop()
    handlers: list[Any] = []
    removed_signals: list[int] = []
    monkeypatch.setattr("prefect.workers.base.sys.platform", "linux")
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda sig, cb, *args: handlers.append(cb)
    )
    monkeypatch.setattr(
        loop, "remove_signal_handler", lambda sig: removed_signals.append(sig) or True
    )
    monkeypatch.setattr(
        "prefect.workers.base.signal.getsignal", lambda sig: signal.SIG_DFL
    )
    monkeypatch.setattr("prefect.workers.base.signal.signal", lambda sig, h: None)

    first = ProcessWorker(work_pool_name="test-pool")
    second = ProcessWorker(work_pool_name="test-pool")
    monkeypatch.setattr(second, "_drain_on_sigterm", second_drains)
    first_started = anyio.Event()
    first_stopped = anyio.Event()
    second_starting = anyio.Event()
    release_setup = anyio.Event()

    for worker in (first, second):
        monkeypatch.setattr(worker, "_sync_and_initialize", AsyncMock())
        monkeypatch.setattr(
            worker, "_emit_worker_started_event", AsyncMock(return_value=None)
        )
    monkeypatch.setattr(first, "get_and_submit_flow_runs", AsyncMock())
    second_poll = AsyncMock()
    monkeypatch.setattr(second, "get_and_submit_flow_runs", second_poll)

    async def run_first() -> None:
        await first.start(printer=lambda _: first_started.set())
        first_stopped.set()

    second_setup = second.setup

    async def delayed_setup() -> None:
        second_starting.set()
        await release_setup.wait()
        await second_setup()

    monkeypatch.setattr(second, "setup", delayed_setup)
    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(run_first)
            await first_started.wait()
            group.start_soon(
                partial(second.start, run_once=True, printer=lambda _: None)
            )
            await second_starting.wait()
            assert len(handlers) == 1
            handlers[0]()
            await first_stopped.wait()
            if not second_drains:
                # The last opted-in worker already removed the shared handler.
                assert loop not in base_worker_module._worker_sigterm_handlers
            release_setup.set()

    second_poll.assert_not_awaited()
    assert len(handlers) == 1
    assert removed_signals == [signal.SIGTERM]


async def test_process_worker_interrupts_pending_startup_sync_on_sigterm(
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
):
    loop = asyncio.get_running_loop()
    handlers: list[Any] = []
    removed_signals: list[int] = []
    monkeypatch.setattr("prefect.workers.base.sys.platform", "linux")
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda sig, cb, *args: handlers.append(cb)
    )
    monkeypatch.setattr(
        loop, "remove_signal_handler", lambda sig: removed_signals.append(sig) or True
    )
    monkeypatch.setattr(
        "prefect.workers.base.signal.getsignal", lambda sig: signal.SIG_DFL
    )
    monkeypatch.setattr("prefect.workers.base.signal.signal", lambda sig, h: None)

    first = ProcessWorker(work_pool_name=process_work_pool.name)
    second = ProcessWorker(work_pool_name=process_work_pool.name)
    first_started = anyio.Event()
    first_stopped = anyio.Event()
    second_starting = anyio.Event()
    interrupted = anyio.Event()

    for worker in (first, second):
        monkeypatch.setattr(worker, "_sync_and_initialize", AsyncMock())
    monkeypatch.setattr(first, "get_and_submit_flow_runs", AsyncMock())
    second_poll = AsyncMock()
    monkeypatch.setattr(second, "get_and_submit_flow_runs", second_poll)

    async def run_first() -> None:
        await first.start(printer=lambda _: first_started.set())
        first_stopped.set()

    async def pending_startup_sync() -> None:
        second_starting.set()
        try:
            await anyio.sleep_forever()
        finally:
            interrupted.set()

    monkeypatch.setattr(second, "_sync_and_initialize", pending_startup_sync)
    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(run_first)
            await first_started.wait()
            group.start_soon(
                partial(second.start, run_once=True, printer=lambda _: None)
            )
            await second_starting.wait()
            assert len(handlers) == 1
            handlers[0]()
            await first_stopped.wait()
            await interrupted.wait()

    second_poll.assert_not_awaited()
    assert second._client is None
    assert second._runs_task_group is None
    assert len(handlers) == 1
    assert removed_signals == [signal.SIGTERM]


async def test_process_worker_drains_active_runs_on_sigterm(
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
):
    """ProcessWorker stops polling on SIGTERM and waits for active runs to finish."""
    assert ProcessWorker._drain_on_sigterm is True

    registered_handlers: dict[int, Any] = {}
    removed_signals: list[int] = []

    loop = asyncio.get_running_loop()
    monkeypatch.setattr("prefect.workers.base.sys.platform", "linux")
    monkeypatch.setattr(
        loop,
        "add_signal_handler",
        lambda sig, cb, *args: registered_handlers.__setitem__(sig, cb),
    )
    monkeypatch.setattr(
        loop,
        "remove_signal_handler",
        lambda sig: removed_signals.append(sig) or True,
    )
    monkeypatch.setattr(
        "prefect.workers.base.signal.getsignal", lambda sig: signal.SIG_DFL
    )
    monkeypatch.setattr("prefect.workers.base.signal.signal", lambda sig, h: None)

    run_started = anyio.Event()
    run_finished = anyio.Event()
    run_can_finish = anyio.Event()
    signal_sent = anyio.Event()
    worker_started = anyio.Event()

    worker = ProcessWorker(work_pool_name=process_work_pool.name)

    async def fake_poll() -> None:
        if not run_started.is_set():
            assert worker._runs_task_group is not None

            async def active_run() -> None:
                run_started.set()
                await run_can_finish.wait()
                run_finished.set()

            async def release_after_sigterm() -> None:
                await signal_sent.wait()
                await anyio.sleep(0)
                run_can_finish.set()

            worker._runs_task_group.start_soon(active_run)
            worker._runs_task_group.start_soon(release_after_sigterm)
            await run_started.wait()
            await worker_started.wait()
            await anyio.sleep(0)
            assert signal.SIGTERM not in removed_signals
            assert not run_finished.is_set()
            registered_handlers[signal.SIGTERM]()
            signal_sent.set()
        await anyio.sleep(10)

    monkeypatch.setattr(worker, "get_and_submit_flow_runs", fake_poll)
    monkeypatch.setattr(worker, "_sync_and_initialize", AsyncMock())

    await worker.start(run_once=False, printer=lambda _: worker_started.set())

    assert run_started.is_set()
    assert run_finished.is_set()
    assert signal.SIGTERM in removed_signals


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM handling")
@pytest.mark.parametrize("ordering", ["signal-first", "child-first", "api-finishes"])
async def test_pid_retry_waits_for_active_run_without_blocking_drain(
    monkeypatch: pytest.MonkeyPatch, ordering: str
):
    worker = ProcessWorker(work_pool_name="test-pool")
    flow_run = FlowRun(flow_id=uuid.uuid4())
    pid_started = anyio.Event()
    pid_finished = anyio.Event()
    release_pid = anyio.Event()
    release_child = anyio.Event()
    child_finished = anyio.Event()
    handlers = {}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", handlers.__setitem__)
    startup = anyio.CancelScope()
    entry = base_worker_module._register_worker_sigterm(loop, startup, worker._logger)
    assert entry is not None
    monkeypatch.setitem(base_worker_module._worker_sigterm_handlers, loop, entry)

    async def update_pid(**_kwargs):
        pid_started.set()
        try:
            await release_pid.wait()
        finally:
            pid_finished.set()

    async def run_child(_flow_run, *, task_status):
        task_status.started(1234)
        await release_child.wait()
        child_finished.set()

    monkeypatch.setattr(worker, "_client", MagicMock(update_flow_run=update_pid))
    monkeypatch.setattr(
        worker, "_check_deployment_before_submission", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(worker, "_propose_pending_state", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "_submit_run_and_capture_errors", run_child)
    observer = MagicMock()
    monkeypatch.setattr(worker, "_cancelling_observer", observer)
    worker._submitting_flow_run_ids.add(flow_run.id)

    with anyio.fail_after(2):
        async with anyio.create_task_group() as tg:
            monkeypatch.setattr(worker, "_runs_task_group", tg)
            tg.start_soon(worker._submit_run, flow_run)
            await pid_started.wait()
            if ordering == "child-first":
                release_child.set()
                await child_finished.wait()
                await anyio.wait_all_tasks_blocked()
                assert not pid_finished.is_set()
                handlers[signal.SIGTERM]()
            else:
                handlers[signal.SIGTERM]()
                await anyio.wait_all_tasks_blocked()
                assert not pid_finished.is_set()
                if ordering == "api-finishes":
                    release_pid.set()
                    await pid_finished.wait()
                    assert not child_finished.is_set()
                release_child.set()
                await child_finished.wait()

    assert pid_finished.is_set()
    assert flow_run.id not in worker._submitting_flow_run_ids
    observer.remove_in_flight_flow_run_id.assert_called_once_with(flow_run.id)
    assert entry["scopes"] == {startup}


@pytest.mark.parametrize("lookup_released", [True, False])
async def test_process_worker_leaves_run_unclaimed_on_sigterm_during_deployment_lookup(
    process_work_pool: WorkPool,
    flow_run: FlowRun,
    prefect_client: PrefectClient,
    monkeypatch: pytest.MonkeyPatch,
    lookup_released: bool,
):
    loop = asyncio.get_running_loop()
    handlers: dict[int, Any] = {}
    monkeypatch.setattr("prefect.workers.base.sys.platform", "linux")
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda sig, cb, *args: handlers.__setitem__(sig, cb)
    )
    monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: True)
    monkeypatch.setattr(
        "prefect.workers.base.signal.getsignal", lambda sig: signal.SIG_DFL
    )
    monkeypatch.setattr("prefect.workers.base.signal.signal", lambda sig, h: None)

    worker = ProcessWorker(work_pool_name=process_work_pool.name, limit=1)
    observer = MagicMock()
    monkeypatch.setattr(worker, "_sync_and_initialize", AsyncMock())
    propose_pending = AsyncMock(return_value=False)
    monkeypatch.setattr(worker, "_propose_pending_state", propose_pending)

    lookup_started = anyio.Event()
    lookup_can_finish = anyio.Event()
    lookup_exited = anyio.Event()

    async def read_deployment(*args, **kwargs):
        lookup_started.set()
        try:
            await lookup_can_finish.wait()
        finally:
            lookup_exited.set()

    async def poll_once():
        monkeypatch.setattr(worker.client, "read_deployment", read_deployment)
        monkeypatch.setattr(worker, "_cancelling_observer", observer)
        await worker._submit_scheduled_flow_runs(
            [
                client_schemas.responses.WorkerFlowRunResponse(
                    work_pool_id=process_work_pool.id,
                    work_queue_id=process_work_pool.default_queue_id,
                    flow_run=flow_run,
                )
            ]
        )
        await anyio.sleep_forever()

    monkeypatch.setattr(worker, "get_and_submit_flow_runs", poll_once)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            group.start_soon(partial(worker.start, printer=lambda _: None))
            await lookup_started.wait()
            handlers[signal.SIGTERM]()
            if lookup_released:
                lookup_can_finish.set()

    assert lookup_exited.is_set()
    propose_pending.assert_not_awaited()
    persisted_run = await prefect_client.read_flow_run(flow_run.id)
    assert persisted_run.state is not None and persisted_run.state.is_scheduled()
    assert flow_run.id not in worker._submitting_flow_run_ids
    assert worker._limiter is not None
    assert worker._limiter.borrowed_tokens == 0
    observer.remove_in_flight_flow_run_id.assert_called_once_with(flow_run.id)


@pytest.mark.parametrize(
    ("signal_count", "prefect_forwarder", "raises"),
    [
        (1, False, False),
        (2, False, False),
        (1, True, False),
        (1, False, True),
        (2, False, True),
    ],
)
async def test_process_worker_restores_sigterm_handler_for_subsequent_signal(
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
    signal_count: int,
    prefect_forwarder: bool,
    raises: bool,
):
    """Replay raw host notifications but not Prefect's own CLI forwarding."""
    loop = asyncio.get_running_loop()
    registered_handlers: dict[int, Any] = {}
    restored_posix_handlers: list[Any] = []
    removed_signals: list[int] = []
    previous_handler = MagicMock(
        side_effect=TerminationSignal(signal=signal.SIGTERM) if raises else None
    )
    if prefect_forwarder:
        previous_handler._prefect_forwards_signal = True

    monkeypatch.setattr("prefect.workers.base.sys.platform", "linux")
    monkeypatch.setattr(loop, "_signal_handlers", {}, raising=False)
    monkeypatch.setattr(
        loop,
        "add_signal_handler",
        lambda sig, cb, *args: registered_handlers.__setitem__(sig, cb),
    )
    monkeypatch.setattr(
        loop,
        "remove_signal_handler",
        lambda sig: removed_signals.append(sig) or True,
    )
    monkeypatch.setattr(
        "prefect.workers.base.signal.getsignal", lambda sig: previous_handler
    )
    monkeypatch.setattr(
        "prefect.workers.base.signal.signal",
        lambda sig, h: restored_posix_handlers.append((sig, h)),
    )

    run_started = anyio.Event()
    run_can_finish = anyio.Event()
    worker_started = anyio.Event()

    worker = ProcessWorker(work_pool_name=process_work_pool.name)

    async def fake_poll() -> None:
        if not run_started.is_set():
            assert worker._runs_task_group is not None

            async def active_run() -> None:
                run_started.set()
                await run_can_finish.wait()

            worker._runs_task_group.start_soon(active_run)
            await run_started.wait()
            await worker_started.wait()
            registered_handlers[signal.SIGTERM]()
            assert removed_signals == []
            assert restored_posix_handlers == []
            previous_handler.assert_not_called()
            if signal_count == 2 and raises:
                # asyncio delivers signals from a Handle, not from the worker
                # task. A second signal must interrupt a drain that cannot end.
                loop.call_soon(registered_handlers[signal.SIGTERM])
            else:
                if signal_count == 2:
                    registered_handlers[signal.SIGTERM]()
                    previous_handler.assert_called_once_with(signal.SIGTERM, None)
                run_can_finish.set()
        await anyio.sleep(10)

    monkeypatch.setattr(worker, "get_and_submit_flow_runs", fake_poll)
    monkeypatch.setattr(worker, "_sync_and_initialize", AsyncMock())

    with anyio.fail_after(5):
        with pytest.raises(TerminationSignal) if raises else nullcontext():
            await worker.start(run_once=False, printer=lambda _: worker_started.set())

    assert removed_signals == [signal.SIGTERM]
    assert restored_posix_handlers == [(signal.SIGTERM, previous_handler)]
    await anyio.lowlevel.checkpoint()
    if prefect_forwarder:
        previous_handler.assert_not_called()
    else:
        previous_handler.assert_called_once_with(signal.SIGTERM, None)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM handling")
@pytest.mark.parametrize("prior_uncertain_attempt", [False, True])
async def test_process_worker_claim_maintenance_retry_on_sigterm(
    monkeypatch: pytest.MonkeyPatch, prior_uncertain_attempt: bool
):
    worker = ProcessWorker(work_pool_name="test-pool", limit=1)
    flow_run = FlowRun(flow_id=uuid.uuid4())
    loop = asyncio.get_running_loop()
    handlers = {}
    monkeypatch.setattr(loop, "add_signal_handler", handlers.__setitem__)
    startup = anyio.CancelScope()
    entry = base_worker_module._register_worker_sigterm(loop, startup, worker._logger)
    assert entry is not None
    monkeypatch.setitem(base_worker_module._worker_sigterm_handlers, loop, entry)

    proposals = []
    maintenance = anyio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/set_state")
        proposals.append(request)
        if prior_uncertain_attempt and len(proposals) == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        if len(proposals) == (2 if prior_uncertain_attempt else 1):
            maintenance.set()
            return httpx.Response(
                503,
                headers={
                    "Prefect-Maintenance": "true",
                    "Retry-After": "0" if prior_uncertain_attempt else "60",
                },
            )
        return httpx.Response(
            201,
            json={
                "status": "ACCEPT",
                "state": Pending().model_dump(mode="json"),
                "details": {"type": "accept_details"},
            },
        )

    launched = []

    async def run_child(run: FlowRun, *, task_status: anyio.abc.TaskStatus):
        launched.append(run.id)
        task_status.started(None)

    observer = MagicMock()
    monkeypatch.setattr(worker, "_cancelling_observer", observer)
    monkeypatch.setattr(worker, "_submit_run_and_capture_errors", run_child)
    worker._limiter = anyio.CapacityLimiter(1)
    worker._limiter.acquire_on_behalf_of_nowait(flow_run.id)
    worker._submitting_flow_run_ids.add(flow_run.id)

    async with PrefectClient(
        "http://test/api", httpx_settings={"transport": httpx.MockTransport(respond)}
    ) as client:
        monkeypatch.setattr(worker, "_client", client)
        # The mocked transport stands in for Cloud's claim endpoint.
        client._client.enable_csrf_support = False
        with anyio.fail_after(15):
            async with anyio.create_task_group() as group:
                monkeypatch.setattr(worker, "_runs_task_group", group)
                group.start_soon(worker._submit_run, flow_run)
                await maintenance.wait()
                handlers[signal.SIGTERM]()

    assert len(proposals) == (3 if prior_uncertain_attempt else 1)
    assert launched == ([flow_run.id] if prior_uncertain_attempt else [])
    assert worker._limiter.borrowed_tokens == 0
    assert flow_run.id not in worker._submitting_flow_run_ids
    observer.remove_in_flight_flow_run_id.assert_called_once_with(flow_run.id)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM handling")
async def test_process_worker_escalates_saved_cli_forwarder_on_second_sigterm(
    monkeypatch: pytest.MonkeyPatch,
):
    loop = asyncio.get_running_loop()
    raw_handlers = {}
    loop_handlers = {}
    monkeypatch.setattr(signal, "signal", raw_handlers.__setitem__)
    monkeypatch.setattr(signal, "getsignal", raw_handlers.get)
    monkeypatch.setattr(loop, "_signal_handlers", {})
    monkeypatch.setattr(loop, "add_signal_handler", loop_handlers.__setitem__)
    kill = MagicMock()
    monkeypatch.setattr(os, "kill", kill)
    setup_signal_handlers_worker(os.getpid(), "worker", lambda _: None)

    worker = ProcessWorker(work_pool_name="test-pool")
    startup = anyio.CancelScope()
    entry = base_worker_module._register_worker_sigterm(loop, startup, worker._logger)
    assert entry is not None

    loop_handlers[signal.SIGTERM]()
    assert startup.cancel_called
    kill.assert_not_called()

    loop_handlers[signal.SIGTERM]()
    kill.assert_called_once_with(os.getpid(), signal.SIGKILL)


@pytest.mark.parametrize("start_order", ["process-first", "other-first"])
async def test_mixed_workers_sharing_loop_stop_on_sigterm(
    process_work_pool: WorkPool,
    monkeypatch: pytest.MonkeyPatch,
    start_order: str,
):
    loop = asyncio.get_running_loop()
    handlers: dict[int, Any] = {}
    monkeypatch.setattr("prefect.workers.base.sys.platform", "linux")
    monkeypatch.setattr(loop, "_signal_handlers", {}, raising=False)
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda sig, cb, *args: handlers.__setitem__(sig, cb)
    )
    monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: True)
    monkeypatch.setattr(
        "prefect.workers.base.signal.getsignal", lambda sig: signal.SIG_DFL
    )
    monkeypatch.setattr("prefect.workers.base.signal.signal", lambda sig, h: None)

    class NonDrainingWorker(base_worker_module.BaseWorker):
        type = f"test-non-draining-{start_order}"
        _drain_on_sigterm = False

        async def run(
            self, flow_run: FlowRun, configuration: Any, task_status: Any = None
        ):
            raise NotImplementedError

    process_worker = ProcessWorker(work_pool_name=process_work_pool.name)
    other_worker = NonDrainingWorker(work_pool_name=process_work_pool.name)
    for w in (process_worker, other_worker):
        monkeypatch.setattr(w, "_sync_and_initialize", AsyncMock())

    process_polling = anyio.Event()
    other_polling = anyio.Event()

    async def process_poll() -> None:
        process_polling.set()
        await anyio.sleep_forever()

    async def other_poll() -> None:
        other_polling.set()
        await anyio.sleep_forever()

    monkeypatch.setattr(process_worker, "get_and_submit_flow_runs", process_poll)
    monkeypatch.setattr(other_worker, "get_and_submit_flow_runs", other_poll)

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            if start_order == "process-first":
                group.start_soon(partial(process_worker.start, printer=lambda _: None))
                await process_polling.wait()
                group.start_soon(partial(other_worker.start, printer=lambda _: None))
                await other_polling.wait()
            else:
                group.start_soon(partial(other_worker.start, printer=lambda _: None))
                await other_polling.wait()
                group.start_soon(partial(process_worker.start, printer=lambda _: None))
                await process_polling.wait()
            handlers[signal.SIGTERM]()
