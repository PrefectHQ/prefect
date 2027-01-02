"""
Core primitives for running Prefect deployment steps.

Deployment steps are YAML representations of Python functions along with their inputs.

Whenever a step is run, the following actions are taken:

- The step's inputs and block / variable references are resolved (see [the `prefect deploy` documentation](https://www.prefect.io/docs/v3/how-to-guides/deployments/prefect-yaml#templating-options) for more details)
- The step's function is imported; if it cannot be found, the `requires` keyword is used to install the necessary packages
- The step's function is called with the resolved inputs
- The step's output is returned and used to resolve inputs for subsequent steps
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

from prefect._internal.compatibility.deprecated import PrefectDeprecationWarning
from prefect._internal.concurrency.api import Call, from_async
from prefect._internal.installation import install_packages
from prefect._internal.integrations import KNOWN_EXTRAS_FOR_PACKAGES
from prefect.events.clients import get_events_client
from prefect.events.schemas.events import Event, RelatedResource, Resource
from prefect.exceptions import ScriptError, exception_traceback
from prefect.filesystems import _get_directory_for_deployment
from prefect.logging.loggers import get_logger
from prefect.settings import PREFECT_DEBUG_MODE, get_current_settings
from prefect.utilities.importtools import import_object
from prefect.utilities.processutils import get_sys_executable
from prefect.utilities.templating import (
    apply_values,
    find_placeholders,
    resolve_block_document_references,
    resolve_variables,
)

RESERVED_KEYWORDS = {"id", "requires"}

_StepCompletionObserver = Callable[
    [dict[str, Any], Any, Path | None, Path | None],
    None,
]
_STEP_COMPLETION_OBSERVER: ContextVar[_StepCompletionObserver | None] = ContextVar(
    "step_completion_observer",
    default=None,
)
_SLOW_PULL_WARNING_TIMEOUT_SECONDS = 60
_VALIDATION_TIMEOUT_SECONDS = 60

_T = TypeVar("_T")

_PULL_STEP_SOURCE_CWD: ContextVar[Path | None] = ContextVar(
    "pull_step_source_cwd",
    default=None,
)

_STEP_LOGGER: ContextVar[Any | None] = ContextVar(
    "step_logger",
    default=None,
)


class StepExecutionError(Exception):
    """
    Raised when a step fails to execute.
    """


class _UncheckedStepError(Exception):
    """
    Raised when a step cannot be checked in the current environment.

    Args:
        message: The reason that the step cannot be checked
        script_traceback: The traceback of the step's script, if it failed to load
        loaded: Whether the step function was loaded, but may not accept the inputs
    """

    def __init__(
        self,
        message: str,
        script_traceback: str | None = None,
        loaded: bool = False,
    ):
        super().__init__(message)
        self.script_traceback = script_traceback
        self.loaded = loaded


def _safe_current_working_directory() -> Path | None:
    try:
        return Path.cwd().resolve()
    except OSError:
        return None


async def _run_with_slow_warning(
    awaitable: Coroutine[Any, Any, _T],
    logger: Any,
    warning_message: str,
    *warning_args: Any,
) -> _T:
    """Run a pull operation, warning when it exceeds the slow-pull threshold."""
    task = asyncio.create_task(awaitable)
    try:
        completed, _ = await asyncio.wait(
            {task}, timeout=_SLOW_PULL_WARNING_TIMEOUT_SECONDS
        )
        if not completed:
            logger.warning(warning_message, *warning_args)
        return await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _pull_deployment_code_from_storage(
    storage_block: Any,
    from_path: str | None,
    local_path: str | None,
    logger: Any,
) -> None:
    """Retrieve deployment code with timing and a slow-copy warning."""
    download_started_at = time.perf_counter()
    await _run_with_slow_warning(
        _get_directory_for_deployment(storage_block, from_path, local_path),
        logger,
        "Deployment code retrieval from storage has been running for more than one minute. "
        "Reduce the amount of code copied by configuring a narrower storage path. "
        "See https://docs.prefect.io/v3/how-to-guides/deployments/store-flow-code.",
    )
    logger.info(
        "Downloaded flow code from storage in %.2f seconds",
        time.perf_counter() - download_started_at,
    )


@contextmanager
def _observe_step_completion(callback: _StepCompletionObserver) -> Iterator[None]:
    token = _STEP_COMPLETION_OBSERVER.set(callback)
    try:
        yield
    finally:
        _STEP_COMPLETION_OBSERVER.reset(token)


@contextmanager
def _use_step_logger(logger: Any | None) -> Iterator[None]:
    if logger is None:
        yield
        return
    token = _STEP_LOGGER.set(logger)
    try:
        yield
    finally:
        _STEP_LOGGER.reset(token)


def _strip_version(requirement: str) -> str:
    """
    Strips the version from a requirement string.

    Args:
        requirement: A requirement string, e.g. "requests>=2.0.0"

    Returns:
        The package name, e.g. "requests"

    Examples:
        ```python
        _strip_version("s3fs>=2.0.0<3.0.0")
        # "s3fs"
        ```
    """
    # split on any of the characters in the set [<>=!~]
    # and return the first element which will be the package name
    return re.split(r"[<>=!~]", requirement)[0].strip()


def _get_function_for_step(
    fully_qualified_name: str, requires: str | list[str] | None = None
):
    if not isinstance(requires, list):
        packages = [requires] if requires else []
    else:
        packages = requires

    try:
        for package in packages:
            import_module(_strip_version(package).replace("-", "_"))
        step_func = import_object(fully_qualified_name)
        return step_func
    except ImportError:
        if requires:
            print(
                f"Unable to load step function: {fully_qualified_name}. Attempting"
                f" install of {requires}."
            )
        else:
            raise

    try:
        packages = [
            KNOWN_EXTRAS_FOR_PACKAGES.get(package, package)
            for package in packages
            if package
        ]
        install_packages(packages, stream_output=True)

    except subprocess.CalledProcessError:
        get_logger("deployments.steps.core").warning(
            "Unable to install required packages for %s", fully_qualified_name
        )
    step_func = import_object(fully_qualified_name)
    return step_func


def _is_prefect_step(fqn: str) -> bool:
    # A script can be named `prefect.py`
    return fqn.startswith("prefect.") and ".py:" not in fqn


def _is_integration_step(fqn: str) -> bool:
    package = fqn.split(".")[0].replace("_", "-")
    return package in KNOWN_EXTRAS_FOR_PACKAGES and ".py:" not in fqn


def _validate_step(step: dict[str, Any], version_may_change: bool = False) -> None:
    """
    Checks that a step can be called with its inputs, without running it.

    The step function is imported into this process to read its signature. Use
    `_validate_steps` if steps are run afterwards. Packages in `requires` are not
    installed, and templates in the inputs are not resolved.

    Args:
        step: A step in the format accepted by `run_step`
        version_may_change: Whether a different version of a custom step may be used
            when it runs, for example because an earlier step installs a package

    Raises:
        ValueError: If the step is malformed or has inputs its function does not accept
        _UncheckedStepError: If the step may be valid, but that cannot be determined in
            the current environment
    """
    (fqn, inputs), *additional_keys = step.items()

    if additional_keys:
        raise ValueError(
            f"{fqn!r} has unexpected additional keys:"
            f" {', '.join(key for key, _ in additional_keys)}. Indent the inputs of a"
            " step below its name."
        )

    # Besides `module.function`, a step can be `module:function` or `script.py:function`
    path_parts = fqn.rsplit(":", 1) if ".py:" in fqn else re.split(r"[.:]", fqn)
    if len(path_parts) < 2 or not all(path_parts):
        raise ValueError(
            f"{fqn!r} is not a full import path, such as"
            " 'prefect.deployments.steps.set_working_directory'."
        )

    # A template can be replaced with a mapping before the step runs
    inputs_are_templated = isinstance(inputs, str) and bool(find_placeholders(inputs))
    if not isinstance(inputs, dict) and not inputs_are_templated:
        raise ValueError(
            f"The inputs of {fqn!r} must be a mapping. Use {{}} if it has no inputs."
        )

    if ".py:" in fqn and not Path(path_parts[0]).exists():
        raise _UncheckedStepError(
            f"{fqn!r} could not be loaded: the script does not exist here. Make sure it"
            " is available in the environment where the flow will run."
        )

    try:
        step_func = import_object(fqn)
        if not callable(step_func):
            raise TypeError(f"{fqn!r} is not callable")
    except (Exception, SystemExit) as exc:
        # Other packages can differ between environments, but Prefect is always installed
        if _is_prefect_step(fqn) and (
            isinstance(exc, (AttributeError, TypeError))
            or (
                isinstance(exc, ModuleNotFoundError)
                and (exc.name or "").startswith("prefect.")
            )
        ):
            raise ValueError(
                f"{fqn!r} does not exist in the installed version of Prefect."
            ) from exc
        raise _UncheckedStepError(
            f"{fqn!r} could not be loaded: {type(exc).__name__}: {exc}. Make sure it is"
            " available in the environment where the flow will run.",
            script_traceback=exception_traceback(exc.user_exc)
            if isinstance(exc, ScriptError)
            else None,
        ) from exc

    if inputs_are_templated:
        return

    try:
        parameters = inspect.signature(step_func).parameters.values()
    except (TypeError, ValueError):
        # Some callables, such as builtins, do not have a signature
        return

    if any(p.kind is p.VAR_KEYWORD for p in parameters):
        return
    accepted = [
        p.name
        for p in parameters
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    ]
    ignored = set(RESERVED_KEYWORDS)
    if hasattr(step_func, "aio"):
        # Consumed by the `async_dispatch` decorator, so it is not in the signature
        ignored.add("_sync")

    unsupported = [key for key in inputs if key not in ignored and key not in accepted]
    if not unsupported:
        return

    message = (
        f"{fqn!r} does not accept {', '.join(map(repr, unsupported))}."
        f" Accepted inputs: {', '.join(accepted) or 'none'}."
    )
    if version_may_change and not _is_prefect_step(fqn):
        raise _UncheckedStepError(
            f"{message} Ignore this if a different version of {fqn!r} is used when the"
            " step runs.",
            loaded=True,
        )
    if hasattr(step_func, "__wrapped__") and not (
        _is_prefect_step(fqn) or _is_integration_step(fqn)
    ):
        # The signature is the one of the wrapped function. A custom decorator can
        # accept inputs that are not part of it.
        raise _UncheckedStepError(
            f"{message} Ignore this if they are handled by a decorator.", loaded=True
        )
    raise ValueError(message)


def _validate_steps(
    steps: list[tuple[dict[str, Any], bool]],
) -> list[ValueError | _UncheckedStepError | None]:
    """
    Checks steps with `_validate_step`, without affecting steps that run afterwards.

    An earlier step can change which module a later step imports, for example by
    changing the working directory or by installing a package. Steps that are not part
    of Prefect are each checked in a separate process, so their modules are not cached
    here and do not affect each other.

    Args:
        steps: The arguments of `_validate_step` for each step

    Returns:
        The error for each step, or `None` if the step is valid
    """
    sys_path = [str(path) for path in sys.path]
    env = os.environ | get_current_settings().to_environment_variables(
        exclude_unset=True
    )
    results: list[Any] = []
    with ThreadPoolExecutor(max_workers=4) as executor:
        for step, version_may_change in steps:
            fqn = str(next(iter(step)))
            if _is_prefect_step(fqn):
                # Not in a thread, because `import_object` is not thread safe
                try:
                    results.append(_validate_step(step, version_may_change))
                except (ValueError, _UncheckedStepError) as exc:
                    results.append(exc)
                continue

            # The flow may have imported another module with the same name. It is used
            # when the step runs, but not in the separate process.
            if re.split(r"[.:]", fqn)[0] in sys.modules and not (
                ".py:" in fqn or _is_integration_step(fqn)
            ):
                version_may_change = True
            results.append(
                executor.submit(
                    _validate_step_in_subprocess,
                    step,
                    version_may_change,
                    sys_path=sys_path,
                    env=env,
                )
            )
        return [
            result.result() if isinstance(result, Future) else result
            for result in results
        ]


def _validate_step_in_subprocess(
    step: dict[str, Any],
    version_may_change: bool,
    sys_path: list[str],
    env: dict[str, str],
) -> ValueError | _UncheckedStepError | None:
    # Import Prefect before the current `sys.path` is used, so that files next to the flow
    # or in the working directory are not imported instead of Prefect or its dependencies
    command = (
        "import sys; sys.path[:] = filter(None, sys.path);"
        " from prefect.deployments.steps.core import _validate_step_from_stdin;"
        " _validate_step_from_stdin(sys.argv[1])"
    )
    validation_input = {
        "sys_path": sys_path,
        "step": step,
        "version_may_change": version_may_change,
    }
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        # Modules can print when they are imported, so the result is not sent to stdout
        result_file = Path(directory) / "result.json"
        try:
            subprocess.run(
                # Do not write bytecode, because it can be used instead of a module that
                # an earlier step replaces
                [get_sys_executable(), "-B", "-c", command, str(result_file)],
                check=True,
                timeout=_VALIDATION_TIMEOUT_SECONDS,
                env=env,
                input=json.dumps(validation_input, default=str, skipkeys=True).encode(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            result = json.loads(result_file.read_bytes())
        except (OSError, subprocess.SubprocessError):
            return _UncheckedStepError(
                f"{next(iter(step))!r} could not be checked: the process that loads it"
                " stopped unexpectedly or took too long."
            )

    if result is None:
        return None
    if result["invalid"]:
        return ValueError(result["message"])
    return _UncheckedStepError(
        result["message"], result["script_traceback"], result["loaded"]
    )


def _validate_step_from_stdin(result_path: str) -> None:
    """
    Checks the JSON step in stdin with `_validate_step` and writes the result to a file.
    """
    validation_input = json.loads(sys.stdin.buffer.read())
    sys.path[:] = validation_input["sys_path"]
    result: dict[str, Any] | None = None
    try:
        _validate_step(validation_input["step"], validation_input["version_may_change"])
    except (ValueError, _UncheckedStepError) as exc:
        result = {
            "invalid": isinstance(exc, ValueError),
            "message": str(exc),
            "script_traceback": getattr(exc, "script_traceback", None),
            "loaded": getattr(exc, "loaded", False),
        }
    Path(result_path).write_text(json.dumps(result))
    # Do not wait for threads that were started when the module was imported
    os._exit(0)


async def run_step(
    step: dict[str, Any], upstream_outputs: dict[str, Any] | None = None
) -> dict[str, Any]:
    """
    Runs a step, returns the step's output.

    Steps are assumed to be in the format `{"importable.func.name": {"kwarg1": "value1", ...}}`.

    The 'id and 'requires' keywords are reserved for specific purposes and will be removed from the
    inputs before passing to the step function:

    This keyword is used to specify packages that should be installed before running the step.
    """
    fqn, inputs = _get_step_fully_qualified_name_and_inputs(step)
    upstream_outputs = upstream_outputs or {}

    if len(step.keys()) > 1:
        raise ValueError(
            f"Step has unexpected additional keys: {', '.join(list(step.keys())[1:])}"
        )

    keywords = {
        keyword: inputs.pop(keyword)
        for keyword in RESERVED_KEYWORDS
        if keyword in inputs
    }

    inputs = apply_values(inputs, upstream_outputs)
    inputs = await resolve_block_document_references(inputs)
    inputs = await resolve_variables(inputs)
    inputs = apply_values(inputs, os.environ)
    step_func = _get_function_for_step(fqn, requires=keywords.get("requires"))
    result = await from_async.call_soon_in_new_thread(
        Call.new(step_func, **inputs)
    ).aresult()
    return result


async def run_steps(
    steps: list[dict[str, Any]],
    upstream_outputs: dict[str, Any] | None = None,
    print_function: Any = print,
    deployment: Any | None = None,
    flow_run: Any | None = None,
    logger: Any | None = None,
) -> dict[str, Any]:
    upstream_outputs = deepcopy(upstream_outputs) if upstream_outputs else {}
    step_completion_observer = _STEP_COMPLETION_OBSERVER.get()
    for step_index, step in enumerate(steps):
        if not step:
            continue
        fqn, inputs = _get_step_fully_qualified_name_and_inputs(step)
        step_name = fqn.split(".")[-1]
        if logger:
            logger.info("Executing deployment step: %s", step_name)
        else:
            print_function(f" > Running {step_name} step...")

        # SECURITY: Serialize inputs BEFORE running the step (and thus before templating).
        # This ensures that the event payload contains template strings like
        # "{{ prefect.blocks.secret.api-key }}" rather than resolved secret values.
        # Templating (which resolves blocks, variables, and env vars) happens inside
        # run_step(), so by serializing here we prevent secrets from leaking in events.
        serialized_step = {
            "index": step_index,
            "qualified_name": fqn,
            "step_name": step_name,
            "id": inputs.get("id"),
            "inputs": inputs,  # Keep all inputs including reserved keywords like 'requires'
        }

        try:
            # catch warnings to ensure deprecation warnings are printed
            step_start_cwd = (
                _safe_current_working_directory()
                if step_completion_observer is not None
                else None
            )
            step_started_at = time.perf_counter()
            with warnings.catch_warnings(record=True) as w:
                warnings.simplefilter(
                    "always",
                    category=PrefectDeprecationWarning,
                )
                warnings.simplefilter(
                    "always",
                    category=DeprecationWarning,
                )
                with _use_step_logger(logger):
                    if logger and flow_run is not None:
                        step_output = await _run_with_slow_warning(
                            run_step(step, upstream_outputs),
                            logger,
                            "Deployment pull step '%s' has been running for more than %s seconds. "
                            "If this step retrieves flow code, reduce the amount of data it pulls "
                            "(for example, use a narrower storage URL or Git sparse checkout). "
                            "See https://docs.prefect.io/v3/how-to-guides/deployments/store-flow-code.",
                            step_name,
                            _SLOW_PULL_WARNING_TIMEOUT_SECONDS,
                        )
                    else:
                        step_output = await run_step(step, upstream_outputs)
            step_duration = time.perf_counter() - step_started_at
            serialized_step["duration_seconds"] = round(step_duration, 3)
            if w:
                printed_messages = []
                for warning in w:
                    message = str(warning.message)
                    # prevent duplicate warnings from being printed
                    if message not in printed_messages:
                        try:
                            # try using rich styling
                            print_function(message, style="yellow")
                        except Exception:
                            # default to printing without styling
                            print_function(message)
                        printed_messages.append(message)

            if step_completion_observer is not None:
                step_completion_observer(
                    step,
                    step_output,
                    step_start_cwd,
                    _safe_current_working_directory(),
                )

            if not isinstance(step_output, dict):
                if PREFECT_DEBUG_MODE:
                    get_logger().warning(
                        "Step function %s returned unexpected type: %s",
                        fqn,
                        type(step_output),
                    )
                continue
            # store step output under step id to prevent clobbering
            if inputs.get("id"):
                upstream_outputs[inputs.get("id")] = step_output
            upstream_outputs.update(step_output)

            if logger:
                logger.info(
                    "Deployment step '%s' completed successfully in %.2f seconds",
                    step_name,
                    step_duration,
                )

            # Emit success event for this step
            await _emit_pull_step_event(
                serialized_step,
                event_type="prefect.flow-run.pull-step.executed",
                deployment=deployment,
                flow_run=flow_run,
                logger=logger,
            )
        except Exception as exc:
            serialized_step["duration_seconds"] = round(
                time.perf_counter() - step_started_at, 3
            )
            # Emit failure event for this step
            await _emit_pull_step_event(
                serialized_step,
                event_type="prefect.flow-run.pull-step.failed",
                deployment=deployment,
                flow_run=flow_run,
                logger=logger,
            )
            raise StepExecutionError(f"Encountered error while running {fqn}") from exc

    if logger:
        logger.info("All deployment steps completed successfully")
    return upstream_outputs


def _get_step_fully_qualified_name_and_inputs(step: dict) -> tuple[str, dict]:
    step = deepcopy(step)
    return step.popitem()


async def _emit_pull_step_event(
    serialized_step: dict[str, Any],
    *,
    event_type: str,
    deployment: Any | None = None,
    flow_run: Any | None = None,
    logger: Any | None = None,
) -> None:
    # Get flow_run_id from flow_run param or environment
    flow_run_id = None
    if flow_run:
        flow_run_id = flow_run.id
    else:
        # Read directly from environment variable
        flow_run_id_str = os.getenv("PREFECT__FLOW_RUN_ID")
        if flow_run_id_str:
            flow_run_id = UUID(flow_run_id_str)

    if not flow_run_id:
        return

    # Build related resources
    related: list[RelatedResource] = []
    if deployment:
        related.append(
            RelatedResource(
                {
                    "prefect.resource.id": f"prefect.deployment.{deployment.id}",
                    "prefect.resource.role": "deployment",
                }
            )
        )

    try:
        # Use events client directly with checkpoint_every=1 to avoid buffering issues
        async with get_events_client(checkpoint_every=1) as events_client:
            await events_client.emit(
                Event(
                    event=event_type,
                    resource=Resource(
                        {
                            "prefect.resource.id": f"prefect.flow-run.{flow_run_id}",
                        }
                    ),
                    related=related,
                    payload=serialized_step,
                )
            )
    except Exception:
        if logger:
            logger.warning(
                "Failed to emit pull-step event for flow run %s", flow_run_id
            )
        else:
            get_logger(__name__).warning(
                "Failed to emit pull-step event for flow run %s", flow_run_id
            )
