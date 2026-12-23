"""
Worker command — native cyclopts implementation.

Start and interact with workers.
"""

import asyncio
import contextlib
import json
import os
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import anyio
import cyclopts

import prefect.cli._app as _cli
from prefect.cli._background_worker import (
    _claim_worker,
    _report_startup_maintenance,
    _start_worker,
    _stop_command,
    _stop_worker,
    _watch_stop_request,
)
from prefect.cli._utilities import (
    exit_with_error,
    print_verbatim,
    with_cli_exception_handling,
)
from prefect.context import get_settings_context
from prefect.settings import PREFECT_API_URL

worker_app: cyclopts.App = cyclopts.App(
    name="worker", help="Start and interact with workers."
)


class InstallPolicy(str, Enum):
    ALWAYS = "always"
    IF_NOT_PRESENT = "if-not-present"
    NEVER = "never"
    PROMPT = "prompt"


@worker_app.command()
@with_cli_exception_handling
async def start(
    *,
    worker_name: Annotated[
        str | None,
        cyclopts.Parameter(
            "--name", alias="-n", help="The name to give to the started worker."
        ),
    ] = None,
    work_pool_name: Annotated[
        str | None,
        cyclopts.Parameter(
            "--pool", alias="-p", help="The work pool the started worker should poll."
        ),
    ] = None,
    work_queues: Annotated[
        list[str] | None,
        cyclopts.Parameter(
            "--work-queue",
            alias="-q",
            help="Work queue names to pull from (repeatable).",
        ),
    ] = None,
    worker_type: Annotated[
        str | None,
        cyclopts.Parameter(
            "--type",
            alias="-t",
            help="The type of worker to start.",
        ),
    ] = None,
    prefetch_seconds: Annotated[
        int | None,
        cyclopts.Parameter(
            "--prefetch-seconds",
            help="Seconds to look ahead for scheduled flow runs. [from PREFECT_WORKER_PREFETCH_SECONDS]",
        ),
    ] = None,
    run_once: Annotated[
        bool,
        cyclopts.Parameter("--run-once", help="Only run worker polling once."),
    ] = False,
    limit: Annotated[
        int | None,
        cyclopts.Parameter(
            "--limit",
            alias="-l",
            help="Maximum concurrent flow runs.",
        ),
    ] = None,
    with_healthcheck: Annotated[
        bool,
        cyclopts.Parameter("--with-healthcheck", help="Start a healthcheck server."),
    ] = False,
    install_policy: Annotated[
        InstallPolicy,
        cyclopts.Parameter(
            "--install-policy",
            help="Install policy for worker packages.",
        ),
    ] = InstallPolicy.PROMPT,
    base_job_template: Annotated[
        Path | None,
        cyclopts.Parameter(
            "--base-job-template",
            help="Path to JSON file containing base job template.",
        ),
    ] = None,
    create_pool_if_not_found: Annotated[
        bool,
        cyclopts.Parameter(
            "--create-pool-if-not-found",
            help=(
                "Create the work pool if it does not exist. "
                "Set to false when the work pool is managed externally "
                "(e.g. via Terraform or another provisioning tool)."
            ),
        ),
    ] = True,
    background: Annotated[
        bool,
        cyclopts.Parameter("--background", alias="-b", help="Run in the background."),
    ] = False,
):
    """Start a worker process to poll a work pool for flow runs."""
    from prefect.cli._prompts import confirm
    from prefect.cli._worker_utils import (
        _check_work_pool_paused,
        _check_work_queues_paused,
        _find_package_for_worker_type,
        _install_package,
        _load_worker_class,
        _retrieve_worker_type_from_pool,
    )
    from prefect.settings import (
        PREFECT_WORKER_HEARTBEAT_SECONDS,
        PREFECT_WORKER_PREFETCH_SECONDS,
        PREFECT_WORKER_QUERY_SECONDS,
    )
    from prefect.utilities.processutils import setup_signal_handlers_worker

    managed_directory = _claim_worker()

    # Prompt for work pool name if not provided (matches typer's prompt=True)
    if work_pool_name is None:
        if _cli.is_interactive():
            from rich.prompt import Prompt

            work_pool_name = Prompt.ask("Work pool name", console=_cli.console)
        else:
            exit_with_error("Missing required option '--pool' / '-p'.")

    if background and not PREFECT_API_URL.value():
        exit_with_error(
            "Background workers require a configured PREFECT_API_URL. "
            "Connect to Prefect Cloud or start a dedicated Prefect server first."
        )

    # Resolve settings-backed defaults
    if prefetch_seconds is None and not background:
        prefetch_seconds = PREFECT_WORKER_PREFETCH_SECONDS.value()

    healthcheck = None
    healthcheck_server = contextlib.nullcontext()
    if with_healthcheck:
        from prefect.workers.server import (
            _run_healthcheck_server,  # pyright: ignore[reportPrivateUsage]
            _WorkerStartupHealthcheck,  # pyright: ignore[reportPrivateUsage]
        )

        # Served before the pool checks and worker-type discovery, which wait
        # out API maintenance like any other request.
        healthcheck = _WorkerStartupHealthcheck(
            query_interval_seconds=PREFECT_WORKER_QUERY_SECONDS.value()
        )
        healthcheck_server = _run_healthcheck_server(healthcheck)

    async with contextlib.AsyncExitStack() as healthcheck_stack:
        await healthcheck_stack.enter_async_context(
            _report_startup_maintenance(managed_directory)
        )
        healthcheck_stack.enter_context(healthcheck_server)
        is_paused = await _check_work_pool_paused(work_pool_name)
        if is_paused:
            _cli.console.print(
                (
                    f"The work pool {work_pool_name!r} is currently paused. This worker"
                    " will not execute any flow runs until the work pool is unpaused."
                ),
                style="yellow",
            )

        is_queues_paused = await _check_work_queues_paused(work_pool_name, work_queues)
        if is_queues_paused:
            queue_scope = (
                "All work queues" if not work_queues else "Specified work queue(s)"
            )
            _cli.console.print(
                (
                    f"{queue_scope} in the work pool {work_pool_name!r} are currently"
                    " paused. This worker will not execute any flow runs until the work"
                    " queues are unpaused."
                ),
                style="yellow",
            )

        if worker_type == "prefect-agent":
            exit_with_error(
                "'prefect-agent' is not a worker type; Prefect Agents were removed"
                " in Prefect 3. Remove `--type` to use the work pool's type, or pass"
                " a worker type such as `--type process`."
            )

        # Resolve worker type
        if worker_type is None:
            worker_type = await _retrieve_worker_type_from_pool(
                _cli.console, exit_with_error, work_pool_name
            )

        if worker_type == "prefect-agent":
            exit_with_error(
                "Workers cannot poll 'prefect-agent' typed work pools, and Prefect"
                " Agents were removed in Prefect 3. Create a work pool with a worker"
                " type (for example, `prefect work-pool create '<WORK POOL NAME>'"
                " --type process`) and start a worker for that pool instead. See"
                " https://www.prefect.io/docs/v3/how-to-guides/migrate/upgrade-agents-to-workers"
                " for more information."
            )

        # Load or install worker class (matches typer's _get_worker_class flow)
        if install_policy == InstallPolicy.ALWAYS:
            package = await _find_package_for_worker_type(_cli.console, worker_type)
            if package:
                await _install_package(_cli.console, package, upgrade=True)

        worker_cls = _load_worker_class(worker_type)

        if worker_cls is None:
            package = await _find_package_for_worker_type(_cli.console, worker_type)
            if package:
                should_install = False
                if install_policy == InstallPolicy.IF_NOT_PRESENT:
                    should_install = True
                elif install_policy == InstallPolicy.PROMPT and _cli.is_interactive():
                    message = (
                        "Could not find the Prefect integration library for the"
                        f" {worker_type} worker in the current environment."
                        " Install the library now?"
                    )
                    should_install = confirm(message, default=True)

                if should_install:
                    await _install_package(_cli.console, package)
                    worker_cls = _load_worker_class(worker_type)

        if worker_cls is None:
            exit_with_error(
                "Unable to start worker. Please ensure you have the necessary dependencies"
                " installed to run your desired worker type."
            )

        if background:
            local_id = uuid4().hex
            worker_name = worker_name or f"worker-{local_id}"
            arguments = [
                "--pool",
                work_pool_name,
                "--name",
                worker_name,
                "--type",
                worker_type,
                "--install-policy",
                InstallPolicy.NEVER.value,
            ]
            if prefetch_seconds is not None:
                arguments.extend(["--prefetch-seconds", str(prefetch_seconds)])
            for queue in work_queues or []:
                arguments.extend(["--work-queue", queue])
            if run_once:
                arguments.append("--run-once")
            if limit is not None:
                arguments.extend(["--limit", str(limit)])
            if with_healthcheck:
                arguments.append("--with-healthcheck")
            if base_job_template is not None:
                # Validate before detaching; the child retains the same working directory.
                json.loads(base_job_template.read_text())
                arguments.extend(
                    ["--base-job-template", str(base_job_template.resolve())]
                )
            if not create_pool_if_not_found:
                arguments.append("--no-create-pool-if-not-found")
            settings = get_settings_context()
            env = os.environ.copy()
            env.update(settings.settings.to_environment_variables(exclude_unset=True))
            env["PREFECT_PROFILE"] = settings.profile.name
            # The child serves its own healthcheck; release the parent's port
            # only after all API preflight and worker-type discovery completes.
            await healthcheck_stack.aclose()
            try:
                directory = await _start_worker(local_id, arguments, env)
            except (OSError, RuntimeError) as exc:
                exit_with_error(str(exc))
            print_verbatim(
                f"Worker {worker_name!r} in pool {work_pool_name!r} started in the background.\n"
                f"Local ID: {local_id}\nLogs: {directory / 'worker.log'}\n"
                f"Stop: {_stop_command(local_id, settings.profile.name)}",
            )
            return

        worker_process_id = os.getpid()
        setup_signal_handlers_worker(
            worker_process_id, f"the {worker_type} worker", _cli.console.print
        )

        template_contents = None
        if base_job_template is not None:
            template_contents = json.loads(base_job_template.read_text())

        worker = worker_cls(
            name=worker_name,
            work_pool_name=work_pool_name,
            work_queues=work_queues,
            limit=limit,
            prefetch_seconds=prefetch_seconds,
            heartbeat_interval_seconds=int(PREFECT_WORKER_HEARTBEAT_SECONDS.value()),
            base_job_template=template_contents,
            create_pool_if_not_found=create_pool_if_not_found,
        )
        if healthcheck is not None:
            healthcheck.worker = worker
        stop_watcher = None
        if managed_directory is not None:
            worker._stop_event = anyio.Event()
            stop_watcher = asyncio.create_task(
                _watch_stop_request(managed_directory, worker._stop_event)
            )

        try:
            start_worker = partial(
                worker.start,
                run_once=run_once,
                with_healthcheck=False,
                printer=_cli.console.print,
            )
            if managed_directory is None:
                await start_worker()
            else:
                async with anyio.create_task_group() as task_group:
                    await task_group.start(start_worker)
                    (managed_directory / "ready").touch(mode=0o600)
        except asyncio.CancelledError:
            _cli.console.print(f"Worker {worker.name!r} stopped!", style="yellow")
        finally:
            if stop_watcher is not None:
                stop_watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stop_watcher


@worker_app.command()
@with_cli_exception_handling
async def stop(
    local_id: str,
    *,
    timeout: Annotated[
        float,
        cyclopts.Parameter(help="Seconds to wait for exit while active work drains."),
    ] = 60,
):
    """Gracefully stop a worker started locally with `worker start --background`."""
    try:
        await _stop_worker(local_id, timeout)
    except (ValueError, OSError, RuntimeError) as exc:
        exit_with_error(str(exc))
    print_verbatim(f"Background worker {local_id} has exited.")
