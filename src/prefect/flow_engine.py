from __future__ import annotations

import asyncio
import contextvars
import datetime
import hashlib
import json
import logging
import math
import multiprocessing
import multiprocessing.context
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import (
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass, field
from functools import wraps
from typing import (
    Any,
    AsyncGenerator,
    Coroutine,
    Dict,
    Generator,
    Generic,
    Iterable,
    Literal,
    Optional,
    Sequence,
    Type,
    TypeVar,
    Union,
    cast,
)
from uuid import UUID

import anyio
from anyio import CancelScope
from opentelemetry import propagate, trace
from typing_extensions import ParamSpec

from prefect import Task, __version__
from prefect._flow_run_suspension import (
    FlowRunSuspensionRequest,
    PrestartedFlowRunSuspensionObserver,
    adopt_prestarted_flow_run_suspension_observer,
    is_suspended_flow_run_state,
    observe_flow_run_suspension,
    observe_flow_run_suspension_async,
    prestart_flow_run_suspension_observer,
    raise_if_flow_run_suspension_requested,
    register_flow_run_suspension_request,
)
from prefect._internal.attempt_control import EngineOutcomeReceipt
from prefect._internal.compatibility.deprecated import deprecated_callable
from prefect._internal.control_listener import (
    Intent,
    configure_from_env,
    get_intent,
    report_engine_outcome,
)
from prefect._internal.engine import (
    get_hook_name,
    resolve_custom_flow_run_name,
    resolve_flow_hook_arguments,
)
from prefect._internal.metrics import RunMetrics
from prefect.client.orchestration import PrefectClient, SyncPrefectClient, get_client
from prefect.client.schemas import FlowRun, TaskRun
from prefect.client.schemas.filters import FlowFilter, FlowRunFilter
from prefect.client.schemas.sorting import FlowRunSort
from prefect.concurrency._leases import (
    amaintain_concurrency_lease,
    maintain_concurrency_lease,
)
from prefect.concurrency.context import ConcurrencyContext
from prefect.concurrency.v1.context import ConcurrencyContext as ConcurrencyContextV1
from prefect.context import (
    AsyncClientContext,
    FlowRunContext,
    SettingsContext,
    SyncClientContext,
    TagsContext,
    _deployment_id,
    _deployment_parameters,
    get_settings_context,
    hydrated_context,
    serialize_context,
)
from prefect.engine import _drive_run_flow_result, handle_engine_signals
from prefect.events.related import RelatedResource, tags_as_related_resources
from prefect.events.utilities import emit_event
from prefect.exceptions import (
    Abort,
    MissingFlowError,
    Pause,
    PrefectException,
    TerminationSignal,
    UpstreamTaskError,
)
from prefect.flows import (
    Flow,
    load_flow_from_entrypoint,
    load_flow_from_flow_run,
    load_function_and_convert_to_flow,
)
from prefect.futures import PrefectFuture, resolve_futures_to_states
from prefect.logging.loggers import (
    flow_run_logger,
    get_logger,
    get_run_logger,
    patch_print,
)
from prefect.results import (
    ResultRecord,
    ResultRecordMetadata,
    ResultStore,
    _aget_default_persist_result,
    _get_default_persist_result,
    get_result_store,
    should_persist_result,
)
from prefect.settings import PREFECT_DEBUG_MODE
from prefect.settings.context import get_current_settings
from prefect.settings.models.root import Settings
from prefect.states import (
    Cancelled,
    Cancelling,
    Failed,
    Pending,
    Running,
    State,
    exception_to_crashed_state,
    exception_to_failed_state,
    return_value_to_state,
)
from prefect.telemetry.run_telemetry import (
    LABELS_TRACEPARENT_KEY,
    TRACEPARENT_KEY,
    OTELSetter,
    RunTelemetry,
)
from prefect.types import KeyValueLabels
from prefect.utilities.annotations import NotSet
from prefect.utilities.asyncutils import run_coro_as_sync
from prefect.utilities.callables import (
    _run_serialized_call,
    call_with_parameters,
    cloudpickle_wrapped_call,
    get_call_parameters,
    parameters_to_args_kwargs,
)
from prefect.utilities.collections import visit_collection
from prefect.utilities.engine import (
    capture_sigterm,
    link_state_to_flow_run_result,
    propose_state,
    propose_state_sync,
    resolve_to_final_result,
)
from prefect.utilities.processutils import sanitize_subprocess_env
from prefect.utilities.timeout import timeout, timeout_async
from prefect.utilities.urls import url_for

P = ParamSpec("P")
R = TypeVar("R")

MINIMUM_HEARTBEAT_INTERVAL = 30
_engine_logger = get_logger("engine")
_CONTROL_CHANNEL_ENV_KEYS = frozenset(
    {"PREFECT__CONTROL_PORT", "PREFECT__CONTROL_TOKEN"}
)


def _run_serialized_call_with_control_bootstrap(
    payload: bytes,
    startup_env: dict[str, str] | None = None,
) -> bytes:
    """Consume control-channel bootstrap env before deserializing payload."""
    if startup_env:
        os.environ.update(startup_env)

    configure_from_env()
    return _run_serialized_call(payload)


def _runtime_subprocess_env(
    env: Mapping[str, str | None] | None,
) -> dict[str, str]:
    """Remove one-shot control-channel bootstrap vars from runtime child env."""
    sanitized_env = sanitize_subprocess_env(env)
    return {
        key: value
        for key, value in sanitized_env.items()
        if key not in _CONTROL_CHANNEL_ENV_KEYS
    }


def _termination_intent() -> Intent | None:
    """Return the runner-delivered control intent for an in-flight
    `TerminationSignal`, if any.

    The single source of truth is the control listener's intent flag,
    which the runner sets via the loopback channel before sending the kill.
    Reading at exception-handling time (rather than via a ContextVar set
    during the signal handler) avoids token-reset races and works uniformly
    for the outermost flow run as well as nested subflows running in the
    same process.

    Adding an intent means extending `Intent` in
    `prefect._internal.control_listener` and the `except TerminationSignal`
    dispatch below with a matching branch.
    """
    return get_intent()


# Intents where the `prefect flow-run execute` supervisor owns the run's next state
# (`reschedule` proposes it; `relinquish` leaves it to retrying infrastructure), so
# the engine must exit without proposing one.
_SUPERVISOR_OWNED_INTENTS: frozenset[Intent] = frozenset({"reschedule", "relinquish"})


def _is_async_runtime_cancellation(exc: BaseException) -> bool:
    """Return whether an async exception represents runtime task cancellation."""
    try:
        return isinstance(exc, anyio.get_cancelled_exc_class())
    except RuntimeError:
        return False


class FlowRunTimeoutError(TimeoutError):
    """Raised when a flow run exceeds its defined timeout."""


def load_flow_run(flow_run_id: UUID) -> FlowRun:
    client = get_client(sync_client=True)
    flow_run = client.read_flow_run(flow_run_id)
    return flow_run


def _load_flow_from_runtime_entrypoint(entrypoint: str) -> Flow[..., Any]:
    try:
        return load_flow_from_entrypoint(entrypoint, use_placeholder_flow=False)
    except MissingFlowError:
        return load_function_and_convert_to_flow(entrypoint)


def load_flow(flow_run: FlowRun) -> Flow[..., Any]:
    entrypoint = os.environ.get("PREFECT__FLOW_ENTRYPOINT")

    if entrypoint:
        flow = _load_flow_from_runtime_entrypoint(entrypoint)
    else:
        flow = run_coro_as_sync(
            load_flow_from_flow_run(flow_run, use_placeholder_flow=False)
        )
    return flow


def load_flow_and_flow_run(flow_run_id: UUID) -> tuple[FlowRun, Flow[..., Any]]:
    flow_run = load_flow_run(flow_run_id)
    flow = load_flow(flow_run)
    return flow_run, flow


def _run_flow_from_runtime_entrypoint(flow_run_id: UUID, entrypoint: str) -> None:
    configure_from_env()

    with (
        handle_engine_signals(flow_run_id),
        prestart_flow_run_suspension_observer(flow_run_id) as stop_suspension_observer,
    ):
        flow_run = load_flow_run(flow_run_id=flow_run_id)
        if not flow_run.deployment_id:
            stop_suspension_observer()
        run_logger = flow_run_logger(flow_run=flow_run)

        try:
            flow = _load_flow_from_runtime_entrypoint(entrypoint)
        except Exception:
            run_logger.error(
                "Unexpected exception encountered when trying to load flow",
                exc_info=True,
            )
            raise

        with RunMetrics(flow_run, flow):
            run_result = run_flow(flow, flow_run=flow_run, error_logger=run_logger)
            _drive_run_flow_result(flow, run_result)


def _main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        _engine_logger.error(
            "Invalid flow entrypoint. Expected one argument; received: %s", args
        )
        return 1

    flow_run_id_value = os.environ.get("PREFECT__FLOW_RUN_ID")
    try:
        flow_run_id = UUID(flow_run_id_value) if flow_run_id_value else None
    except ValueError:
        flow_run_id = None

    if flow_run_id is None:
        _engine_logger.error(
            "Invalid flow run id. Expected PREFECT__FLOW_RUN_ID to contain a UUID."
        )
        return 1

    _run_flow_from_runtime_entrypoint(flow_run_id, args[0])
    return 0


@contextmanager
def _send_heartbeats(
    engine: "BaseFlowRunEngine[Any, Any]",
    join_on_exit: bool = True,
) -> Generator[None, None, None]:
    """Context manager that maintains heartbeats for a flow run using a daemon thread.

    Uses a background OS thread instead of an asyncio task so that heartbeats
    fire even when the event loop is blocked by CPU-bound work.

    Args:
        engine: The flow run engine instance to emit heartbeats for.
        join_on_exit: Whether to join the heartbeat thread on exit. Set to
            `False` in async engines to avoid blocking the event loop.

    Yields:
        None
    """
    heartbeat_seconds = engine.heartbeat_seconds
    if heartbeat_seconds is None:
        yield
        return
    heartbeat_seconds = max(heartbeat_seconds, MINIMUM_HEARTBEAT_INTERVAL)

    # Pre-compute the event template once to minimize per-heartbeat GIL hold time
    resource, related = engine._build_heartbeat_event_template()

    stop_event = threading.Event()
    # The heartbeat thread checks for a stop and emits while holding this lock,
    # so once `stop_heartbeats` returns, no heartbeat is mid-emit and none will
    # be emitted.
    emit_lock = threading.Lock()

    def stop_heartbeats() -> None:
        with emit_lock:
            stop_event.set()

    def heartbeat_loop() -> None:
        while True:
            with emit_lock:
                if stop_event.is_set():
                    return

                # Check state before emitting - don't emit if final
                if (
                    engine.flow_run
                    and engine.flow_run.state
                    and engine.flow_run.state.is_final()
                ):
                    engine.logger.debug(
                        "Flow run in terminal state, stopping heartbeat"
                    )
                    return

                try:
                    engine._emit_flow_run_heartbeat(resource, related)
                except Exception:
                    engine.logger.debug("Failed to emit heartbeat", exc_info=True)

            # Waiting on the event wakes the thread as soon as heartbeats stop
            if stop_event.wait(heartbeat_seconds):
                return

    # Copy the current context so the heartbeat thread sees the same
    # `SettingsContext` (and therefore the same `PREFECT_API_URL`) as the
    # calling thread. Without this, `threading.Thread` starts with an empty
    # context and `SettingsContext.get()` falls back to the process-wide
    # `GLOBAL_SETTINGS_CONTEXT`, which is initialized at import time and can
    # have a stale `api.url=None`. That caused `EventsWorker.instance()` from
    # the heartbeat path to spawn an ephemeral `SubprocessASGIServer` during
    # flow teardown, racing with interpreter shutdown and aborting the
    # process.
    heartbeat_ctx = contextvars.copy_context()
    thread = threading.Thread(
        target=heartbeat_ctx.run, args=(heartbeat_loop,), daemon=True
    )
    engine._stop_heartbeats = stop_heartbeats
    thread.start()
    engine.logger.debug("Started flow run heartbeat context")

    try:
        yield
    finally:
        stop_heartbeats()
        if join_on_exit:
            thread.join(timeout=2)
        engine.logger.debug("Stopped flow run heartbeat context")


@deprecated_callable(
    start_date=datetime.datetime(2026, 3, 1),
    help="Use `_send_heartbeats` instead.",
)
@contextmanager
def send_heartbeats_sync(
    engine: "FlowRunEngine[Any, Any]",
) -> Generator[None, None, None]:
    with _send_heartbeats(engine, join_on_exit=True):
        yield


@deprecated_callable(
    start_date=datetime.datetime(2026, 3, 1),
    help="Use `_send_heartbeats` instead.",
)
@asynccontextmanager
async def send_heartbeats_async(
    engine: "AsyncFlowRunEngine[Any, Any]",
) -> AsyncGenerator[None, None]:
    with _send_heartbeats(engine, join_on_exit=False):
        yield


_UNENCODABLE_SUBFLOW_PARAM = object()
_REUSED_SUBFLOW_LOCK = threading.Lock()


@dataclass
class BaseFlowRunEngine(Generic[P, R]):
    flow: Union[Flow[P, R], Flow[P, Coroutine[Any, Any, R]]]
    parameters: Optional[Dict[str, Any]] = None
    flow_run: Optional[FlowRun] = None
    flow_run_id: Optional[UUID] = None
    logger: logging.Logger = field(default_factory=lambda: get_logger("engine"))
    wait_for: Optional[Iterable[PrefectFuture[Any]]] = None
    context: Optional[dict[str, Any]] = None
    # holds the return value from the user code
    _return_value: Union[R, Type[NotSet]] = NotSet
    # holds the exception raised by the user code, if any
    _raised: Union[Exception, Type[NotSet]] = NotSet
    _is_started: bool = False
    short_circuit: bool = False
    _flow_run_name_set: bool = False
    _started_with_in_process_parent_flow_run_context: bool = False
    _telemetry: RunTelemetry = field(default_factory=RunTelemetry)
    _flow_run_suspension_request: FlowRunSuspensionRequest = field(
        default_factory=FlowRunSuspensionRequest
    )
    _attempt_conclusion: EngineOutcomeReceipt | None = field(default=None, init=False)
    # Stops the heartbeat thread started by the most recent `_send_heartbeats`.
    # `set_state` calls it before proposing a terminal state: the server
    # timestamps that state when it accepts it, but the heartbeat thread sees
    # it only after the response arrives.  A heartbeat sent in that gap occurs
    # after the terminal state, and an automation that expects every heartbeat
    # to be followed by another event then fires on the finished run.
    _stop_heartbeats: Callable[[], None] | None = field(
        default=None, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.flow is None and self.flow_run_id is None:
            raise ValueError("Either a flow or a flow_run_id must be provided.")

        if self.parameters is None:
            self.parameters = {}

    @property
    def state(self) -> State:
        return self.flow_run.state  # type: ignore

    def is_running(self) -> bool:
        if getattr(self, "flow_run", None) is None:
            return False
        return getattr(self, "flow_run").state.is_running()

    def is_pending(self) -> bool:
        if getattr(self, "flow_run", None) is None:
            return False  # TODO: handle this differently?
        return getattr(self, "flow_run").state.is_pending()

    @property
    def heartbeat_seconds(self) -> Optional[int]:
        """Get the heartbeat interval from settings."""
        value = get_current_settings().flows.heartbeat_frequency
        if value is not None:
            return max(value, MINIMUM_HEARTBEAT_INTERVAL)
        return value

    def cancel_all_tasks(self) -> None:
        task_runner = getattr(
            FlowRunContext.get(), "task_runner", self.flow.task_runner
        )
        if hasattr(task_runner, "cancel_all"):
            task_runner.cancel_all()  # type: ignore

    def _comparable_subflow_parameters(
        self, parameters: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        comparable = {}
        for key, value in (
            self.parameters if parameters is None else parameters
        ).items():
            if self.flow.ismethod and value is getattr(
                self.flow.fn, "__prefect_self__", None
            ):
                continue
            if self.flow.isclassmethod and value is getattr(
                self.flow.fn, "__prefect_cls__", None
            ):
                continue
            comparable[key] = value
        return comparable

    def _subflow_parameter_fingerprint(
        self, parameters: dict[str, Any] | None = None
    ) -> str | None:
        """Build a type-preserving fingerprint of subflow arguments before JSON coercion."""

        def _encode(value: Any, seen: set[int]) -> Any:
            if value is None:
                return ["none"]
            value_type = type(value)
            if value_type is bool:
                return ["bool", value]
            if value_type is int:
                return ["int", str(value)]
            if value_type is float:
                if not math.isfinite(value):
                    return _UNENCODABLE_SUBFLOW_PARAM
                return ["float", value.hex()]
            if value_type is str:
                return ["str", value]
            if value_type is bytes:
                return ["bytes", value.hex()]
            if value_type is bytearray:
                if id(value) in seen:
                    return _UNENCODABLE_SUBFLOW_PARAM
                seen.add(id(value))
                return ["bytearray", bytes(value).hex()]
            if value_type is datetime.datetime:
                if value.tzinfo is not None:
                    return _UNENCODABLE_SUBFLOW_PARAM
                return ["datetime", value.isoformat(), value.fold]
            if value_type is datetime.date:
                return ["date", value.isoformat()]
            if value_type is datetime.time:
                if value.tzinfo is not None:
                    return _UNENCODABLE_SUBFLOW_PARAM
                return ["time", value.isoformat(), value.fold]
            if value_type is datetime.timedelta:
                return [
                    "timedelta",
                    value.days,
                    value.seconds,
                    value.microseconds,
                ]
            if value_type is UUID:
                return ["uuid", str(value)]
            if value_type in (list, tuple, set, frozenset):
                if id(value) in seen:
                    return _UNENCODABLE_SUBFLOW_PARAM
                seen.add(id(value))
                try:
                    encoded_items = []
                    for item in value:
                        encoded = _encode(item, seen)
                        if encoded is _UNENCODABLE_SUBFLOW_PARAM:
                            return _UNENCODABLE_SUBFLOW_PARAM
                        encoded_items.append(encoded)
                    if value_type in (set, frozenset):
                        encoded_items.sort(key=lambda item: json.dumps(item))
                    return [value_type.__name__, encoded_items]
                finally:
                    # Mutable objects must stay in seen to flag shared references.
                    if value_type in (tuple, frozenset):
                        seen.remove(id(value))
            if value_type is dict:
                if id(value) in seen:
                    return _UNENCODABLE_SUBFLOW_PARAM
                seen.add(id(value))
                encoded_entries: list[list[Any]] = []
                for key, item in value.items():
                    encoded_key = _encode(key, seen)
                    if encoded_key is _UNENCODABLE_SUBFLOW_PARAM:
                        return _UNENCODABLE_SUBFLOW_PARAM
                    encoded_item = _encode(item, seen)
                    if encoded_item is _UNENCODABLE_SUBFLOW_PARAM:
                        return _UNENCODABLE_SUBFLOW_PARAM
                    # Argument mappings can expose their iteration order.
                    encoded_entries.append([encoded_key, encoded_item])
                return ["dict", encoded_entries]
            return _UNENCODABLE_SUBFLOW_PARAM

        # Bound receiver state is not part of the persisted explicit arguments.
        if self.flow.ismethod or self.flow.isclassmethod:
            return None
        try:
            comparable = self._comparable_subflow_parameters(parameters)
            encoded_params = _encode(comparable, set())
            if encoded_params is _UNENCODABLE_SUBFLOW_PARAM:
                return None
            # Legacy hashes could not distinguish aliases from independent values.
            # Include validation mode because it can coerce the same raw argument.
            payload = json.dumps(
                [2, self.flow.should_validate_parameters, encoded_params],
                separators=(",", ":"),
            )
            return hashlib.sha256(payload.encode("utf-8")).hexdigest()
        except Exception:
            return None

    def _subflow_parameters_match(self, loaded_parameters: dict[str, Any]) -> bool:
        """Compare retry parameters only when their stored JSON is unambiguous.

        JSON transport loses container and key types, so a completed child
        cannot safely be reused for values that do not round-trip exactly.
        """

        def _is_lossless(value: Any, seen: set[int]) -> bool:
            if type(value) is str:
                # Prefect records unserializable inputs as "<TypeName>".
                return not (value.startswith("<") and value.endswith(">"))
            if type(value) in (int, bool, type(None)):
                return True
            if type(value) is float:
                # Integral floats (e.g. 1e20) can be normalized to integer tokens
                # by JSONB backends and later collide with int arguments.
                return math.isfinite(value) and not value.is_integer()
            if type(value) not in (dict, list):
                return False
            if id(value) in seen:
                return False
            seen.add(id(value))
            try:
                if type(value) is list:
                    return all(_is_lossless(item, seen) for item in value)
                return all(
                    type(key) is str
                    and key.lower() not in ("true", "false", "null")
                    and not _looks_numeric(key)
                    and _is_lossless(item, seen)
                    for key, item in value.items()
                )
            finally:
                seen.remove(id(value))

        def _looks_numeric(key: str) -> bool:
            try:
                float(key)
            except ValueError:
                return False
            return True

        try:
            comparable = self._comparable_subflow_parameters()
            # Parameter names come from signature binding; only keys inside
            # argument values can have lost their type in JSON transport.
            if not all(
                type(key) is str and _is_lossless(value, set())
                for key, value in comparable.items()
            ) or not all(
                type(key) is str and _is_lossless(value, set())
                for key, value in loaded_parameters.items()
            ):
                return False
            return json.dumps(
                comparable, sort_keys=True, allow_nan=False
            ) == json.dumps(loaded_parameters, sort_keys=True, allow_nan=False)
        except Exception:
            # A failed comparison must execute a fresh child, not fail the retry.
            return False

    def _select_reusable_subflow_run(
        self,
        flow_runs: Sequence[FlowRun],
        parent_task_run: TaskRun,
        rerunning: bool,
        context: Any = None,
        require_completed: bool | None = None,
        direct_siblings_only: bool = False,
    ) -> FlowRun | None:
        assert isinstance(parent_task_run.state, State)
        check_completed = (
            rerunning and parent_task_run.state.is_completed()
            if require_completed is None
            else require_completed
        )
        reused_ids = getattr(context, "reused_subflow_run_ids", None)
        if check_completed and (self.flow.ismethod or self.flow.isclassmethod):
            # Neither the fingerprint nor the legacy lossless flag can prove
            # that two bound receivers are interchangeable.
            return None
        expected_task_key = getattr(parent_task_run, "task_key", None)
        current_fingerprint = self._subflow_parameter_fingerprint()
        for loaded_flow_run in flow_runs:
            run_id = getattr(loaded_flow_run, "id", None)
            if check_completed:
                if (
                    loaded_flow_run.state is None
                    or not loaded_flow_run.state.is_completed()
                ):
                    continue
                if loaded_flow_run.state.data is None:
                    # Without a persisted result the child must execute again. A
                    # fresh run preserves its history and restores its retry budget.
                    continue

                if loaded_flow_run.flow_version != self.flow.version:
                    continue

                if set(loaded_flow_run.tags) != TagsContext.get().current_tags:
                    continue

                loaded_context = getattr(loaded_flow_run, "context", None) or {}
                if direct_siblings_only and not loaded_context.get(
                    "_prefect_subflow_direct_tracking"
                ):
                    continue
                if isinstance(expected_task_key, str) and loaded_context.get(
                    "_prefect_subflow_task_key"
                ) not in (None, expected_task_key):
                    continue

                stored_fingerprint = loaded_context.get(
                    "_prefect_subflow_retry_parameter_fingerprint"
                )
                if (
                    current_fingerprint is None
                    or stored_fingerprint != current_fingerprint
                ):
                    # Historical runs lack a fingerprint that includes validation
                    # mode and retains argument order. Re-execute them safely.
                    continue

            if reused_ids is not None and run_id is not None:
                with _REUSED_SUBFLOW_LOCK:
                    if run_id in reused_ids:
                        continue
                    reused_ids.add(run_id)

            # Keep the previous state available when reusing a finished run.
            if parent_task_run.state.is_final():
                self._return_value = loaded_flow_run.state
            return loaded_flow_run
        return None

    @staticmethod
    def _reserve_created_subflow_run(
        run: FlowRun, context: FlowRunContext | None
    ) -> FlowRun:
        if context is not None:
            with _REUSED_SUBFLOW_LOCK:
                context.reused_subflow_run_ids.add(run.id)
        return run

    def _subflow_run_context_metadata(
        self, parent_task_run: TaskRun | None, serialized_parameters: dict[str, Any]
    ) -> dict[str, Any] | None:
        if parent_task_run is None:
            return None
        return {
            "_prefect_subflow_retry_parameters_lossless": self._subflow_parameters_match(
                serialized_parameters
            ),
            "_prefect_subflow_retry_parameter_fingerprint": self._subflow_parameter_fingerprint(),
            "_prefect_subflow_task_key": parent_task_run.task_key,
            # Submitted-task and detached tracking keys are UUIDs, not slots.
            "_prefect_subflow_direct_tracking": parent_task_run.dynamic_key.isdecimal(),
        }

    def _build_refreshed_tracking_task_state(
        self,
        match: FlowRun,
        parent_task_run: TaskRun,
        rerunning: bool,
    ) -> State | None:
        if (
            not rerunning
            or parent_task_run.state is None
            or not parent_task_run.state.is_final()
            or match.state is None
        ):
            return None
        current_child_id = getattr(
            parent_task_run.state.state_details, "child_flow_run_id", None
        )
        if parent_task_run.state.is_completed() and (
            current_child_id is None or current_child_id == match.id
        ):
            return None
        refreshed_state = match.state.fresh_copy(deep=True)
        refreshed_state.state_details.child_flow_run_id = match.id
        if isinstance(match.state.data, ResultRecordMetadata):
            record = ResultRecord(metadata=match.state.data, result=None)
            record.mark_persisted()
            refreshed_state.data = record
        return refreshed_state

    def _capture_state_report(self, state: State) -> None:
        if (
            (state.is_final() or state.is_paused())
            and state.id is not None
            and state.name is not None
        ):
            self._attempt_conclusion = EngineOutcomeReceipt.state_reported(
                state_id=state.id,
                state_type=state.type.value,
                state_name=state.name,
            )
        else:
            self._attempt_conclusion = None

    def _report_run_finished(self, *, non_completed_log_level: int) -> None:
        """Report the attempt and log its final state while SIGTERM is captured."""
        try:
            if (
                not self._started_with_in_process_parent_flow_run_context
                and self._attempt_conclusion is not None
            ):
                report_engine_outcome(self._attempt_conclusion)

            state = self.state
            display_state = repr(state) if PREFECT_DEBUG_MODE else str(state)
            self.logger.log(
                logging.INFO
                if state and state.is_completed()
                else non_completed_log_level,
                f"Finished in state {display_state}",
            )
        except TerminationSignal as exc:
            # A raw signal can arrive while waiting for the outcome acknowledgment.
            if (
                not self._started_with_in_process_parent_flow_run_context
                and self.flow_run
                and self.flow_run.state
                and self.flow_run.state.is_final()
            ):
                exc._after_final_state = True
            raise

    def _build_heartbeat_event_template(
        self,
    ) -> tuple[dict[str, str], list[RelatedResource]]:
        """Pre-compute the heartbeat event resource and related list.

        Called once before starting the heartbeat thread to avoid repeated
        Pydantic validation (RelatedResource.model_validate) on every tick.
        """
        resource: dict[str, str] = {}
        related: list[RelatedResource] = []

        if not self.flow_run:
            return resource, related

        resource = {
            "prefect.resource.id": f"prefect.flow-run.{self.flow_run.id}",
            "prefect.resource.name": self.flow_run.name or "",
            "prefect.version": __version__,
        }

        tags: list[str] = list(self.flow_run.tags or [])

        if self.flow_run.flow_id:
            related.append(
                RelatedResource.model_validate(
                    {
                        "prefect.resource.id": f"prefect.flow.{self.flow_run.flow_id}",
                        "prefect.resource.role": "flow",
                        "prefect.resource.name": self.flow.name if self.flow else "",
                    }
                )
            )

        if self.flow_run.deployment_id:
            related.append(
                RelatedResource.model_validate(
                    {
                        "prefect.resource.id": f"prefect.deployment.{self.flow_run.deployment_id}",
                        "prefect.resource.role": "deployment",
                    }
                )
            )

        related += tags_as_related_resources(set(tags))

        return resource, related

    def _emit_flow_run_heartbeat(
        self,
        resource: dict[str, str] | None = None,
        related: list[RelatedResource] | None = None,
    ) -> None:
        """Emit a heartbeat event for the current flow run.

        Args:
            resource: Pre-computed resource dict from _build_heartbeat_event_template.
            related: Pre-computed related list from _build_heartbeat_event_template.
                If not provided, builds the template on the fly (backward compat).
        """
        if not self.flow_run:
            return

        if resource is None or related is None:
            resource, related = self._build_heartbeat_event_template()

        emit_event(
            event="prefect.flow-run.heartbeat",
            resource=resource,
            related=related,
        )

    def _update_otel_labels(
        self, span: trace.Span, client: Union[SyncPrefectClient, PrefectClient]
    ):
        parent_flow_run_ctx = FlowRunContext.get()

        if parent_flow_run_ctx and parent_flow_run_ctx.flow_run:
            if traceparent := parent_flow_run_ctx.flow_run.labels.get(
                LABELS_TRACEPARENT_KEY
            ):
                carrier: KeyValueLabels = {TRACEPARENT_KEY: traceparent}
                propagate.get_global_textmap().inject(
                    carrier={TRACEPARENT_KEY: traceparent},
                    setter=OTELSetter(),
                )

            else:
                carrier: KeyValueLabels = {}
                propagate.get_global_textmap().inject(
                    carrier,
                    context=trace.set_span_in_context(span),
                    setter=OTELSetter(),
                )
            if carrier.get(TRACEPARENT_KEY):
                if self.flow_run:
                    client.update_flow_run_labels(
                        flow_run_id=self.flow_run.id,
                        labels={LABELS_TRACEPARENT_KEY: carrier[TRACEPARENT_KEY]},
                    )
                else:
                    self.logger.info(
                        f"Tried to set traceparent {carrier[TRACEPARENT_KEY]} for flow run, but None was found"
                    )

    def _engine_owns_cancellation_handling(self) -> bool:
        """Return whether this engine owns cancellation state and hooks.

        Runner-managed subprocesses set `PREFECT__ENABLE_CANCELLATION_AND_CRASHED_HOOKS=false`
        and retain ownership of acknowledged cancellation state and hooks.
        Engine-reported Crashed states are different: their hooks remain
        engine-owned and are not governed by this switch. Same-process nested
        subflows have no external supervisor, so the engine ignores suppression
        when it started inside a non-detached parent `FlowRunContext`. Top-level
        non-runner flows also fall through to engine ownership because the env
        defaults to enabled.
        """

        return self._started_with_in_process_parent_flow_run_context or (
            os.environ.get(
                "PREFECT__ENABLE_CANCELLATION_AND_CRASHED_HOOKS", "true"
            ).lower()
            == "true"
        )

    def _get_flow_run_suspension_request(self) -> FlowRunSuspensionRequest:
        parent_flow_run_context = FlowRunContext.get()
        if parent_flow_run_context:
            return parent_flow_run_context.flow_run_suspension_request
        return self._flow_run_suspension_request

    def _adopt_flow_run_suspension_request(
        self, flow_run: FlowRun
    ) -> tuple[FlowRunSuspensionRequest, PrestartedFlowRunSuspensionObserver | None]:
        """
        Returns the suspension request of `flow_run`, and the observer prestarted
        for it if the engine adopts one.
        """
        flow_run_suspension_request = self._get_flow_run_suspension_request()
        prestarted_observer = (
            adopt_prestarted_flow_run_suspension_observer(flow_run.id)
            if flow_run.deployment_id
            and flow_run_suspension_request is self._flow_run_suspension_request
            else None
        )
        if prestarted_observer is not None:
            # The prestarted observer marks its own request, so the engine and
            # its tasks must check that same object.
            self._flow_run_suspension_request = prestarted_observer.suspension_request
            flow_run_suspension_request = prestarted_observer.suspension_request
        return flow_run_suspension_request, prestarted_observer

    @contextmanager
    def setup_flow_run_suspension_request(
        self,
    ) -> Generator[FlowRunSuspensionRequest, None, None]:
        if not self.flow_run:
            raise ValueError("Flow run not set")

        flow_run_suspension_request, prestarted_observer = (
            self._adopt_flow_run_suspension_request(self.flow_run)
        )
        with ExitStack() as stack:
            stack.enter_context(
                register_flow_run_suspension_request(
                    self.flow_run.id, flow_run_suspension_request
                )
            )
            if prestarted_observer is not None:
                prestarted_observer.ready_event.wait()
            elif self.flow_run.deployment_id:
                stack.enter_context(
                    observe_flow_run_suspension(
                        self.flow_run.id, flow_run_suspension_request
                    )
                )

            flow_run_suspension_request.raise_if_requested()
            yield flow_run_suspension_request


@dataclass
class FlowRunEngine(BaseFlowRunEngine[P, R]):
    _client: Optional[SyncPrefectClient] = None
    flow_run: FlowRun | None = None
    parameters: dict[str, Any] | None = None

    @property
    def client(self) -> SyncPrefectClient:
        if not self._is_started or self._client is None:
            raise RuntimeError("Engine has not started.")
        return self._client

    def _resolve_parameters(self):
        if not self.parameters:
            return

        resolved_parameters = {}
        for parameter, value in self.parameters.items():
            try:
                resolved_parameters[parameter] = visit_collection(
                    value,
                    visit_fn=resolve_to_final_result,
                    return_data=True,
                    max_depth=-1,
                    remove_annotations=True,
                    context={"parameter_name": parameter},
                )
            except UpstreamTaskError:
                raise
            except Exception as exc:
                raise PrefectException(
                    f"Failed to resolve inputs in parameter {parameter!r}. If your"
                    " parameter type is not supported, consider using the `quote`"
                    " annotation to skip resolution of inputs."
                ) from exc

        self.parameters = resolved_parameters

    def _wait_for_dependencies(self):
        if not self.wait_for:
            return

        visit_collection(
            self.wait_for,
            visit_fn=resolve_to_final_result,
            return_data=False,
            max_depth=-1,
            remove_annotations=True,
            context={},
        )

    def begin_run(self) -> State:
        try:
            self._resolve_parameters()
            self._wait_for_dependencies()
        except UpstreamTaskError as upstream_exc:
            state = self.set_state(
                Pending(
                    name="NotReady",
                    message=str(upstream_exc),
                ),
                # if orchestrating a run already in a pending state, force orchestration to
                # update the state name
                force=self.state.is_pending(),
            )
            return state

        # validate prior to context so that context receives validated params
        if self.flow.should_validate_parameters:
            try:
                self.parameters = self.flow.validate_parameters(self.parameters or {})
            except Exception as exc:
                message = "Validation of flow parameters failed with error:"
                self.logger.error("%s %s", message, exc)
                self.handle_exception(
                    exc,
                    msg=message,
                    result_store=get_result_store().update_for_flow(
                        self.flow, _sync=True
                    ),
                )
                self.short_circuit = True

        if (
            not self.short_circuit
            and not self._flow_run_name_set
            and self.flow.flow_run_name
        ):
            if self.flow_run is None:
                raise ValueError("Flow run not set")

            with FlowRunContext(
                flow=self.flow,
                flow_run=self.flow_run,
                parameters=self.parameters,
                client=self.client,
                task_runner=self.flow.task_runner,
                result_store=get_result_store().update_for_flow(self.flow, _sync=True),
            ):
                flow_run_name = resolve_custom_flow_run_name(
                    flow=self.flow, parameters=self.parameters or {}
                )
            self.client.set_flow_run_name(
                flow_run_id=self.flow_run.id, name=flow_run_name
            )
            self.flow_run.name = flow_run_name
            self._flow_run_name_set = True
            self._telemetry.update_run_name(name=flow_run_name)

        self._get_flow_run_suspension_request().raise_if_requested()
        new_state = Running()
        state = self.set_state(new_state)
        while state.is_pending():
            time.sleep(0.2)
            state = self.set_state(new_state)
        return state

    def set_state(self, state: State, force: bool = False) -> State:
        """ """
        # prevents any state-setting activity
        if self.short_circuit:
            return self.state

        if state.is_final() and self._stop_heartbeats is not None:
            self._stop_heartbeats()

        state = propose_state_sync(
            self.client, state, flow_run_id=self.flow_run.id, force=force
        )  # type: ignore
        self.flow_run.state = state  # type: ignore
        self.flow_run.state_name = state.name  # type: ignore
        self.flow_run.state_type = state.type  # type: ignore

        self._capture_state_report(state)
        self._telemetry.update_state(state)
        self.call_hooks(state)

        return state

    def result(self, raise_on_failure: bool = True) -> "Union[R, State, None]":
        if self._return_value is not NotSet and not isinstance(
            self._return_value, State
        ):
            _result = self._return_value
            link_state_to_flow_run_result(self.state, _result)

            if asyncio.iscoroutine(_result):
                # getting the value for a BaseResult may return an awaitable
                # depending on whether the parent frame is sync or not
                _result = run_coro_as_sync(_result)
            return _result

        if self._raised is not NotSet:
            if raise_on_failure:
                raise self._raised
            return self._raised

        # This is a fall through case which leans on the existing state result mechanics to get the
        # return value. This is necessary because we currently will return a State object if the
        # the State was Prefect-created.
        # TODO: Remove the need to get the result from a State except in cases where the return value
        # is a State object.
        _result = self.state.result(raise_on_failure=raise_on_failure, _sync=True)  # type: ignore
        return _result

    def handle_success(self, result: R) -> R:
        raise_if_flow_run_suspension_requested()
        result_store = getattr(FlowRunContext.get(), "result_store", None)
        if result_store is None:
            raise ValueError("Result store is not set")
        resolved_result = resolve_futures_to_states(result)
        terminal_state = run_coro_as_sync(
            return_value_to_state(
                resolved_result,
                result_store=result_store,
                write_result=should_persist_result(),
            )
        )
        raise_if_flow_run_suspension_requested()
        self._return_value = resolved_result
        state = self.set_state(terminal_state)
        if terminal_state.is_failed() and state.is_scheduled():
            self.logger.info(
                f"Received non-final state {state.name!r} when proposing final"
                f" state {terminal_state.name!r} and will attempt to run again..."
            )
            raise_if_flow_run_suspension_requested()
            self._return_value = NotSet
            self.set_state(Running())
            return result

        link_state_to_flow_run_result(terminal_state, resolved_result)
        self._telemetry.end_span_on_success()

        # Track first flow run milestone for analytics
        try:
            from prefect._internal.analytics import try_mark_milestone

            try_mark_milestone("first_flow_run")
        except Exception:
            pass

        return result

    def handle_exception(
        self,
        exc: Exception,
        msg: Optional[str] = None,
        result_store: Optional[ResultStore] = None,
    ) -> State:
        self._get_flow_run_suspension_request().raise_if_requested()
        context = FlowRunContext.get()
        terminal_state = cast(
            State,
            run_coro_as_sync(
                exception_to_failed_state(
                    exc,
                    message=msg or "Flow run encountered an exception:",
                    result_store=result_store or getattr(context, "result_store", None),
                    write_result=True,
                )
            ),
        )
        self._get_flow_run_suspension_request().raise_if_requested()
        state = self.set_state(terminal_state)
        if self.state.is_scheduled():
            self.logger.info(
                (
                    f"Received non-final state {state.name!r} when proposing final"
                    f" state {terminal_state.name!r} and will attempt to run again..."
                ),
            )
            self._get_flow_run_suspension_request().raise_if_requested()
            state = self.set_state(Running())
        self._raised = exc
        self._telemetry.record_exception(exc)
        self._telemetry.end_span_on_failure(state.message)

        return state

    def handle_timeout(self, exc: TimeoutError) -> None:
        if isinstance(exc, FlowRunTimeoutError):
            message = (
                f"Flow run exceeded timeout of {self.flow.timeout_seconds} second(s)"
            )
        else:
            message = f"Flow run failed due to timeout: {exc!r}"
        self.logger.error(message)
        self._get_flow_run_suspension_request().raise_if_requested()
        state = Failed(
            data=exc,
            message=message,
            name="TimedOut",
        )
        self.set_state(state)
        if self.state.is_scheduled():
            self.logger.info(
                f"Received non-final state {self.state.name!r} when proposing final"
                f" state {state.name!r} and will attempt to run again..."
            )
            self._get_flow_run_suspension_request().raise_if_requested()
            self.set_state(Running())
            return
        self._raised = exc
        self._telemetry.record_exception(exc)
        self._telemetry.end_span_on_failure(message)

    def _handle_crash_unless_final_on_server(self, exc: Exception) -> None:
        """
        Crash the run unless the server already has a final or paused state,
        e.g. a `Completed` proposal that committed but whose response was lost.
        """
        if self._adopt_final_or_paused_server_state():
            return
        try:
            # Not forced, so the server rejects the crash if the run became
            # final after the read above
            self._set_crashed_state(exc, force=False)
        except Abort as abort:
            self.logger.debug(f"Crash not reported: {abort}")
            self._attempt_conclusion = EngineOutcomeReceipt.orchestration_aborted()
        except Exception:
            self.logger.debug("Unable to report crash", exc_info=True)
            # The crash may have committed even though its response was lost
            self._adopt_final_or_paused_server_state()

    def _adopt_final_or_paused_server_state(self) -> bool:
        try:
            server_state = self.client.read_flow_run(self.flow_run.id).state
        except Exception:
            self.logger.debug("Unable to read flow run state", exc_info=True)
            return False
        if server_state and (server_state.is_final() or server_state.is_paused()):
            self.flow_run.state = server_state
            self._capture_state_report(server_state)
            self._telemetry.update_state(server_state)
            if server_state.is_completed():
                self._telemetry.end_span_on_success()
            elif server_state.is_final():
                self._telemetry.end_span_on_failure(server_state.message)
            return True
        return False

    def handle_crash(self, exc: BaseException) -> None:
        self._set_crashed_state(exc, force=True)

    def _set_crashed_state(self, exc: BaseException, force: bool) -> None:
        state = run_coro_as_sync(exception_to_crashed_state(exc))
        self.logger.error(f"Crash detected! {state.message}")
        self.logger.debug("Crash details:", exc_info=exc)
        self.set_state(state, force=force)
        self._raised = exc
        self._telemetry.record_exception(exc)
        self._telemetry.end_span_on_failure(state.message if state else None)

    def handle_cancellation(self, exc: BaseException) -> None:
        """Force this run through Cancelling -> Cancelled.

        Used when `capture_sigterm` has determined (via the cancellation
        listener) that the SIGTERM was the runner asking for cancellation,
        not an unrelated termination. The same ownership rule governs the
        `on_cancellation` hook: if the engine owns cancellation handling, it
        must drive `Cancelling -> Cancelled` and run the hook locally; if an
        external runner owns cancellation, the child avoids duplicating state
        history and hooks. Engine-reported Crashed states and `on_crashed`
        hooks always remain engine-owned.
        """
        msg = "Flow run was cancelled."
        self.logger.info(msg)
        if self._engine_owns_cancellation_handling():
            self.set_state(Cancelling(message=msg), force=True)
            self.set_state(Cancelled(message=msg), force=True)
        self._raised = exc
        self._telemetry.record_exception(exc)
        self._telemetry.end_span_on_failure(msg)

    def load_subflow_run(
        self,
        parent_task_run: TaskRun,
        client: SyncPrefectClient,
        context: FlowRunContext,
    ) -> Union[FlowRun, None]:
        """
        This method attempts to load an existing flow run for a subflow task
        run, if appropriate.

        If the parent task run is in a final state, we return the existing
        subflow run unless the parent is being rerun and the subflow either
        did not complete or has no persisted result. In those cases a fresh
        run gives the subflow its full retry budget while preserving the
        previous run's history.

        If the parent task run is in a non-final state (e.g. still Running
        after a process restart), we also look for an existing subflow run
        to reattach to, preventing duplicate subflow runs from being created
        under the same parent task run.

        If no existing flow run is found, or if the subflow should be rerun,
        then no flow run is returned.
        """

        # check if the parent flow run is rerunning
        rerunning = (
            context.flow_run.run_count > 1
            if getattr(context, "flow_run", None)
            and isinstance(context.flow_run, FlowRun)
            else False
        )

        assert isinstance(parent_task_run.state, State)

        # Look for an existing subflow run attached to this parent task run first
        # unless this positional slot already holds a non-completed attempt.
        if not (
            parent_task_run.state.is_final()
            and rerunning
            and not parent_task_run.state.is_completed()
        ):
            # A completed match can be older than the API's default page size.
            # Inspect every page before creating a new child with duplicate effects.
            search_all = rerunning and parent_task_run.state.is_completed()
            page_size = None if search_all else 1
            offset = 0
            while True:
                flow_runs = client.read_flow_runs(
                    flow_run_filter=FlowRunFilter(
                        parent_task_run_id={"any_": [parent_task_run.id]}
                    ),
                    sort=FlowRunSort.EXPECTED_START_TIME_DESC,
                    limit=page_size,
                    offset=offset,
                )
                if match := self._select_reusable_subflow_run(
                    flow_runs, parent_task_run, rerunning=rerunning, context=context
                ):
                    if refreshed_state := self._build_refreshed_tracking_task_state(
                        match, parent_task_run, rerunning=rerunning
                    ):
                        client.set_task_run_state(
                            task_run_id=parent_task_run.id,
                            state=refreshed_state,
                            force=True,
                        )
                    return match
                if not search_all or not flow_runs:
                    break
                offset += len(flow_runs)

        # If subflow call order changed across parent retries, a completed child run
        # with matching arguments may be attached to a sibling tracking task.
        parent_flow_run_id = getattr(getattr(context, "flow_run", None), "id", None)
        if (
            rerunning
            and parent_task_run.state.is_final()
            and isinstance(parent_flow_run_id, UUID)
            and isinstance(getattr(parent_task_run, "task_key", None), str)
            and parent_task_run.dynamic_key.isdecimal()
        ):
            offset = 0
            while True:
                flow_runs = client.read_flow_runs(
                    flow_filter=FlowFilter(name={"any_": [self.flow.name]}),
                    flow_run_filter=FlowRunFilter(
                        parent_flow_run_id={"any_": [parent_flow_run_id]}
                    ),
                    sort=FlowRunSort.EXPECTED_START_TIME_DESC,
                    limit=None,
                    offset=offset,
                )
                if match := self._select_reusable_subflow_run(
                    flow_runs,
                    parent_task_run,
                    rerunning=rerunning,
                    context=context,
                    require_completed=True,
                    direct_siblings_only=True,
                ):
                    if refreshed_state := self._build_refreshed_tracking_task_state(
                        match, parent_task_run, rerunning=rerunning
                    ):
                        client.set_task_run_state(
                            task_run_id=parent_task_run.id,
                            state=refreshed_state,
                            force=True,
                        )
                    return match
                if not flow_runs:
                    break
                offset += len(flow_runs)

        return None

    def create_flow_run(self, client: SyncPrefectClient) -> FlowRun:
        flow_run_ctx = FlowRunContext.get()
        parameters = self.parameters or {}

        parent_task_run = None

        # this is a subflow run
        if flow_run_ctx:
            raise_if_flow_run_suspension_requested()

            # add a task to a parent flow run that represents the execution of a subflow run
            parent_task = Task(
                name=self.flow.name, fn=self.flow.fn, version=self.flow.version
            )
            setattr(parent_task, "_is_subflow_tracking_task", True)

            parent_task_run = run_coro_as_sync(
                parent_task.create_run(
                    flow_run_context=flow_run_ctx,
                    parameters=self.parameters,
                    wait_for=self.wait_for,
                )
            )

            # check if there is already a flow run for this subflow
            if subflow_run := self.load_subflow_run(
                parent_task_run=parent_task_run, client=client, context=flow_run_ctx
            ):
                return subflow_run

        serialized_parameters = self.flow.serialize_parameters(parameters)
        run = client.create_flow_run(
            flow=self.flow,
            parameters=serialized_parameters,
            state=Pending(),
            parent_task_run_id=getattr(parent_task_run, "id", None),
            context=self._subflow_run_context_metadata(
                parent_task_run, serialized_parameters
            ),
            tags=TagsContext.get().current_tags,
        )
        return self._reserve_created_subflow_run(run, flow_run_ctx)

    def call_hooks(self, state: Optional[State] = None) -> None:
        if state is None:
            state = self.state
        flow = self.flow
        flow_run = self.flow_run

        if not flow_run:
            raise ValueError("Flow run is not set")

        engine_owns_cancellation_handling = self._engine_owns_cancellation_handling()

        if state.is_failed() and flow.on_failure_hooks:
            hooks = flow.on_failure_hooks
        elif state.is_completed() and flow.on_completion_hooks:
            hooks = flow.on_completion_hooks
        elif (
            engine_owns_cancellation_handling
            and state.is_cancelling()
            and flow.on_cancellation_hooks
        ):
            hooks = flow.on_cancellation_hooks
        elif state.is_crashed() and flow.on_crashed_hooks:
            hooks = flow.on_crashed_hooks
        elif state.is_running() and flow.on_running_hooks:
            hooks = flow.on_running_hooks
        else:
            hooks = None

        for hook in hooks or []:
            hook_name = get_hook_name(hook)

            try:
                self.logger.info(
                    f"Running hook {hook_name!r} in response to entering state"
                    f" {state.name!r}"
                )
                args, kwargs = resolve_flow_hook_arguments(hook, flow, flow_run, state)
                result = hook(*args, **kwargs)
                if asyncio.iscoroutine(result):
                    run_coro_as_sync(result)
            except Exception:
                self.logger.error(
                    f"An error was encountered while running hook {hook_name!r}",
                    exc_info=True,
                )
            else:
                self.logger.info(f"Hook {hook_name!r} finished running successfully")

    @contextmanager
    def setup_run_context(self, client: Optional[SyncPrefectClient] = None):
        from prefect.utilities.engine import (
            should_log_prints,
        )

        if client is None:
            client = self.client
        if not self.flow_run:
            raise ValueError("Flow run not set")

        self.flow_run = client.read_flow_run(self.flow_run.id)
        log_prints = should_log_prints(self.flow)
        flow_run_suspension_request = self._get_flow_run_suspension_request()
        if (state := self.flow_run.state) and is_suspended_flow_run_state(state):
            flow_run_suspension_request.mark_requested(state)

        with ExitStack() as stack:
            # TODO: Explore closing task runner before completing the flow to
            # wait for futures to complete
            if log_prints:
                stack.enter_context(patch_print())
            task_runner = stack.enter_context(self.flow.task_runner.duplicate())
            result_store = get_result_store().update_for_flow(self.flow, _sync=True)
            persist_result = (
                self.flow.persist_result
                if self.flow.persist_result is not None
                else _get_default_persist_result()
            )
            stack.enter_context(
                FlowRunContext(
                    flow=self.flow,
                    log_prints=log_prints,
                    flow_run=self.flow_run,
                    parameters=self.parameters,
                    client=client,
                    result_store=result_store,
                    task_runner=task_runner,
                    persist_result=persist_result,
                    flow_run_suspension_request=flow_run_suspension_request,
                )
            )
            # Set deployment context vars only if this is the top-level deployment run
            # (nested flows will inherit via ContextVar propagation)
            if self.flow_run.deployment_id and not _deployment_id.get():
                id_token = _deployment_id.set(self.flow_run.deployment_id)
                params_token = _deployment_parameters.set(self.flow_run.parameters)
                stack.callback(_deployment_id.reset, id_token)
                stack.callback(_deployment_parameters.reset, params_token)
            stack.enter_context(ConcurrencyContextV1())
            stack.enter_context(ConcurrencyContext())
            if lease_id := self.state.state_details.deployment_concurrency_lease_id:
                stack.enter_context(
                    maintain_concurrency_lease(
                        lease_id,
                        300,
                        raise_on_lease_renewal_failure=True,
                        flow_run_id=self.flow_run.id,
                    )
                )

            # set the logger to the flow run logger

            self.logger: "logging.Logger" = flow_run_logger(
                flow_run=self.flow_run, flow=self.flow
            )  # type: ignore

            # update the flow run name if necessary
            if not self._flow_run_name_set and self.flow.flow_run_name:
                flow_run_name = resolve_custom_flow_run_name(
                    flow=self.flow, parameters=self.parameters
                )
                self.client.set_flow_run_name(
                    flow_run_id=self.flow_run.id, name=flow_run_name
                )

                self.logger.extra["flow_run_name"] = flow_run_name
                self.logger.debug(
                    f"Renamed flow run {self.flow_run.name!r} to {flow_run_name!r}"
                )
                self.flow_run.name = flow_run_name
                self._flow_run_name_set = True

                self._telemetry.update_run_name(name=flow_run_name)

            if self.flow_run.parent_task_run_id:
                _logger = get_run_logger(FlowRunContext.get())
                run_type = "subflow"
            else:
                _logger = self.logger
                run_type = "flow"

            _logger.info(
                f"Beginning {run_type} run {self.flow_run.name!r} for flow {self.flow.name!r}"
            )

            if flow_run_url := url_for(self.flow_run):
                self.logger.info(
                    f"View at {flow_run_url}", extra={"send_to_api": False}
                )

            yield

    @contextmanager
    def initialize_run(self):
        """
        Enters a client context and creates a flow run if needed.
        """
        with hydrated_context(self.context):
            parent_flow_run_context = FlowRunContext.get()
            self._started_with_in_process_parent_flow_run_context = (
                parent_flow_run_context is not None
                and not parent_flow_run_context.detached
            )
            with SyncClientContext.get_or_create() as client_ctx:
                self._client = client_ctx.client
                self._is_started = True

                if not self.flow_run:
                    self.flow_run = self.create_flow_run(self.client)
                else:
                    # Update the empirical policy to match the flow if it is not set
                    if self.flow_run.empirical_policy.retry_delay is None:
                        self.flow_run.empirical_policy.retry_delay = (
                            self.flow.retry_delay_seconds
                        )

                    if self.flow_run.empirical_policy.retries is None:
                        self.flow_run.empirical_policy.retries = self.flow.retries

                    self.client.update_flow_run(
                        flow_run_id=self.flow_run.id,
                        flow_version=self.flow.version,
                        empirical_policy=self.flow_run.empirical_policy,
                    )

                self._telemetry.start_span(
                    run=self.flow_run,
                    client=self.client,
                    parameters=self.parameters,
                )

                # Keep the control session open until the terminal outcome receipt
                # has been acknowledged by the supervising process.
                with capture_sigterm():
                    try:
                        yield self

                    except TerminationSignal as exc:
                        self.cancel_all_tasks()
                        intent = _termination_intent()
                        if intent == "cancel":
                            self.handle_cancellation(exc)
                            raise
                        if intent in _SUPERVISOR_OWNED_INTENTS:
                            raise
                        if intent is not None:
                            # Defensive: an unknown intent means the control
                            # listener was extended (e.g. "suspend" in a
                            # follow-up PR) without extending this dispatch.
                            # Treat as crash so the flow run still reaches a
                            # terminal state rather than silently hanging.
                            self.logger.error(
                                "Unhandled termination intent %r; treating as"
                                " crash. A follow-up PR needs to add a matching"
                                " dispatch branch.",
                                intent,
                            )
                        if self.flow_run.state and self.flow_run.state.is_final():
                            # A termination signal that lands during teardown
                            # must not overwrite an already-reported final state
                            if not self._started_with_in_process_parent_flow_run_context:
                                exc._after_final_state = True
                            self.logger.debug(
                                "Termination signal was received after the flow"
                                " run reached a final state",
                                exc_info=exc,
                            )
                        else:
                            self.handle_crash(exc)
                        raise
                    except Exception as exc:
                        # Exceptions from user code are handled in `run_context`;
                        # one that escapes before the run is final (e.g. from
                        # `setup_run_context`) would otherwise leave it Running
                        if self.flow_run.state and not self.flow_run.state.is_final():
                            self._handle_crash_unless_final_on_server(exc)
                        raise
                    except (Abort, Pause) as exc:
                        if state := getattr(exc, "state", None):
                            # we set attribute explicitly because
                            # internals will have already called the state change API
                            self.flow_run.state = state
                            self._capture_state_report(state)
                        elif isinstance(exc, Abort):
                            self._attempt_conclusion = (
                                EngineOutcomeReceipt.orchestration_aborted()
                            )
                        raise
                    except GeneratorExit:
                        # Do not capture generator exits as crashes
                        raise
                    except BaseException as exc:
                        # We don't want to crash a flow run if the user code finished executing
                        if self.flow_run.state and not self.flow_run.state.is_final():
                            # BaseExceptions are caught and handled as crashes
                            self.handle_crash(exc)
                            raise
                        else:
                            self.logger.debug(
                                "BaseException was raised after user code finished executing",
                                exc_info=exc,
                            )
                    finally:
                        self._report_run_finished(non_completed_log_level=logging.INFO)
                        self._is_started = False
                        self._client = None

    # --------------------------
    #
    # The following methods compose the main task run loop
    #
    # --------------------------

    @contextmanager
    def start(self) -> Generator[None, None, None]:
        with self.initialize_run():
            with (
                trace.use_span(self._telemetry.span)
                if self._telemetry.span
                else nullcontext()
            ):
                with self.setup_flow_run_suspension_request():
                    self.begin_run()

                    yield

    @contextmanager
    def run_context(self):
        timeout_context = timeout_async if self.flow.isasync else timeout
        # reenter the run context to ensure it is up to date for every run
        with self.setup_run_context():
            raise_if_flow_run_suspension_requested()
            try:
                with timeout_context(
                    seconds=self.flow.timeout_seconds,
                    timeout_exc_type=FlowRunTimeoutError,
                ):
                    with _send_heartbeats(self):
                        self.logger.debug(
                            f"Executing flow {self.flow.name!r} for flow run {self.flow_run.name!r}..."
                        )
                        yield self
            except TerminationSignal:
                self.cancel_all_tasks()
                raise
            except TimeoutError as exc:
                self.handle_timeout(exc)
            except Exception as exc:
                self.logger.exception("Encountered exception during execution: %r", exc)
                if self.state.is_final() or self._return_value is not NotSet:
                    raise
                self.handle_exception(exc)

    def call_flow_fn(self) -> Union[R, Coroutine[Any, Any, R]]:
        """
        Convenience method to call the flow function. Returns a coroutine if the
        flow is async.
        """
        if self.flow.isasync:

            async def _call_flow_fn():
                result = await call_with_parameters(self.flow.fn, self.parameters)
                self.handle_success(result)

            return _call_flow_fn()
        else:
            result = call_with_parameters(self.flow.fn, self.parameters)
            self.handle_success(result)


@dataclass
class AsyncFlowRunEngine(BaseFlowRunEngine[P, R]):
    """
    Async version of the flow run engine.

    NOTE: This has not been fully asyncified yet which may lead to async flows
    not being fully asyncified.
    """

    _client: Optional[PrefectClient] = None
    parameters: dict[str, Any] | None = None
    flow_run: FlowRun | None = None

    @property
    def client(self) -> PrefectClient:
        if not self._is_started or self._client is None:
            raise RuntimeError("Engine has not started.")
        return self._client

    def _resolve_parameters(self):
        if not self.parameters:
            return

        resolved_parameters = {}
        for parameter, value in self.parameters.items():
            try:
                resolved_parameters[parameter] = visit_collection(
                    value,
                    visit_fn=resolve_to_final_result,
                    return_data=True,
                    max_depth=-1,
                    remove_annotations=True,
                    context={"parameter_name": parameter},
                )
            except UpstreamTaskError:
                raise
            except Exception as exc:
                raise PrefectException(
                    f"Failed to resolve inputs in parameter {parameter!r}. If your"
                    " parameter type is not supported, consider using the `quote`"
                    " annotation to skip resolution of inputs."
                ) from exc

        self.parameters = resolved_parameters

    def _wait_for_dependencies(self):
        if not self.wait_for:
            return

        visit_collection(
            self.wait_for,
            visit_fn=resolve_to_final_result,
            return_data=False,
            max_depth=-1,
            remove_annotations=True,
            context={},
        )

    async def begin_run(self) -> State:
        try:
            self._resolve_parameters()
            self._wait_for_dependencies()
        except UpstreamTaskError as upstream_exc:
            state = await self.set_state(
                Pending(
                    name="NotReady",
                    message=str(upstream_exc),
                ),
                # if orchestrating a run already in a pending state, force orchestration to
                # update the state name
                force=self.state.is_pending(),
            )
            return state

        # validate prior to context so that context receives validated params
        if self.flow.should_validate_parameters:
            try:
                self.parameters = self.flow.validate_parameters(self.parameters or {})
            except Exception as exc:
                message = "Validation of flow parameters failed with error:"
                self.logger.error("%s %s", message, exc)
                await self.handle_exception(
                    exc,
                    msg=message,
                    result_store=get_result_store().update_for_flow(
                        self.flow, _sync=True
                    ),
                )
                self.short_circuit = True

        if (
            not self.short_circuit
            and not self._flow_run_name_set
            and self.flow.flow_run_name
        ):
            if self.flow_run is None:
                raise ValueError("Flow run not set")

            with FlowRunContext(
                flow=self.flow,
                flow_run=self.flow_run,
                parameters=self.parameters,
                client=self.client,
                task_runner=self.flow.task_runner,
                result_store=get_result_store().update_for_flow(self.flow, _sync=True),
            ):
                flow_run_name = resolve_custom_flow_run_name(
                    flow=self.flow, parameters=self.parameters or {}
                )
            await self.client.set_flow_run_name(
                flow_run_id=self.flow_run.id, name=flow_run_name
            )
            self.flow_run.name = flow_run_name
            self._flow_run_name_set = True
            self._telemetry.update_run_name(name=flow_run_name)

        self._get_flow_run_suspension_request().raise_if_requested()
        new_state = Running()
        state = await self.set_state(new_state)
        while state.is_pending():
            await asyncio.sleep(0.2)
            state = await self.set_state(new_state)
        return state

    async def set_state(self, state: State, force: bool = False) -> State:
        """ """
        # prevents any state-setting activity
        if self.short_circuit:
            return self.state

        if state.is_final() and self._stop_heartbeats is not None:
            self._stop_heartbeats()

        state = await propose_state(
            self.client, state, flow_run_id=self.flow_run.id, force=force
        )  # type: ignore
        self.flow_run.state = state  # type: ignore
        self.flow_run.state_name = state.name  # type: ignore
        self.flow_run.state_type = state.type  # type: ignore

        self._capture_state_report(state)
        self._telemetry.update_state(state)
        await self.call_hooks(state)

        return state

    async def result(self, raise_on_failure: bool = True) -> "Union[R, State, None]":
        if self._return_value is not NotSet and not isinstance(
            self._return_value, State
        ):
            _result = self._return_value
            link_state_to_flow_run_result(self.state, _result)

            if asyncio.iscoroutine(_result):
                # getting the value for a BaseResult may return an awaitable
                # depending on whether the parent frame is sync or not
                _result = await _result
            return _result

        if self._raised is not NotSet:
            if raise_on_failure:
                raise self._raised
            return self._raised

        # This is a fall through case which leans on the existing state result mechanics to get the
        # return value. This is necessary because we currently will return a State object if the
        # the State was Prefect-created.
        # TODO: Remove the need to get the result from a State except in cases where the return value
        # is a State object.
        return await self.state.aresult(raise_on_failure=raise_on_failure)  # type: ignore

    async def handle_success(self, result: R) -> R:
        raise_if_flow_run_suspension_requested()
        result_store = getattr(FlowRunContext.get(), "result_store", None)
        if result_store is None:
            raise ValueError("Result store is not set")
        resolved_result = resolve_futures_to_states(result)
        terminal_state = await return_value_to_state(
            resolved_result,
            result_store=result_store,
            write_result=should_persist_result(),
        )
        raise_if_flow_run_suspension_requested()
        self._return_value = resolved_result
        state = await self.set_state(terminal_state)
        if terminal_state.is_failed() and state.is_scheduled():
            self.logger.info(
                f"Received non-final state {state.name!r} when proposing final"
                f" state {terminal_state.name!r} and will attempt to run again..."
            )
            raise_if_flow_run_suspension_requested()
            self._return_value = NotSet
            await self.set_state(Running())
            return result

        self._telemetry.end_span_on_success()

        # Track first flow run milestone for analytics
        try:
            from prefect._internal.analytics import try_mark_milestone

            try_mark_milestone("first_flow_run")
        except Exception:
            pass

        return result

    async def handle_exception(
        self,
        exc: Exception,
        msg: Optional[str] = None,
        result_store: Optional[ResultStore] = None,
    ) -> State:
        self._get_flow_run_suspension_request().raise_if_requested()
        context = FlowRunContext.get()
        terminal_state = cast(
            State,
            await exception_to_failed_state(
                exc,
                message=msg or "Flow run encountered an exception:",
                result_store=result_store or getattr(context, "result_store", None),
                write_result=True,
            ),
        )
        self._get_flow_run_suspension_request().raise_if_requested()
        state = await self.set_state(terminal_state)
        if self.state.is_scheduled():
            self.logger.info(
                (
                    f"Received non-final state {state.name!r} when proposing final"
                    f" state {terminal_state.name!r} and will attempt to run again..."
                ),
            )
            self._get_flow_run_suspension_request().raise_if_requested()
            state = await self.set_state(Running())
        self._raised = exc
        self._telemetry.record_exception(exc)
        self._telemetry.end_span_on_failure(state.message)

        return state

    async def handle_timeout(self, exc: TimeoutError) -> None:
        if isinstance(exc, FlowRunTimeoutError):
            message = (
                f"Flow run exceeded timeout of {self.flow.timeout_seconds} second(s)"
            )
        else:
            message = f"Flow run failed due to timeout: {exc!r}"
        self.logger.error(message)
        self._get_flow_run_suspension_request().raise_if_requested()
        state = Failed(
            data=exc,
            message=message,
            name="TimedOut",
        )
        await self.set_state(state)
        if self.state.is_scheduled():
            self.logger.info(
                f"Received non-final state {self.state.name!r} when proposing final"
                f" state {state.name!r} and will attempt to run again..."
            )
            self._get_flow_run_suspension_request().raise_if_requested()
            await self.set_state(Running())
            return
        self._raised = exc

        self._telemetry.record_exception(exc)
        self._telemetry.end_span_on_failure(message)

    async def _handle_crash_unless_final_on_server(self, exc: Exception) -> None:
        """
        Crash the run unless the server already has a final or paused state,
        e.g. a `Completed` proposal that committed but whose response was lost.
        """
        # need to shield from asyncio cancellation to ensure we update the state
        # on the server before exiting
        with CancelScope(shield=True):
            if await self._adopt_final_or_paused_server_state():
                return
            try:
                # Not forced, so the server rejects the crash if the run became
                # final after the read above
                await self._set_crashed_state(exc, force=False)
            except Abort as abort:
                self.logger.debug(f"Crash not reported: {abort}")
                self._attempt_conclusion = EngineOutcomeReceipt.orchestration_aborted()
            except Exception:
                self.logger.debug("Unable to report crash", exc_info=True)
                # The crash may have committed even though its response was lost
                await self._adopt_final_or_paused_server_state()

    async def _adopt_final_or_paused_server_state(self) -> bool:
        try:
            server_state = (await self.client.read_flow_run(self.flow_run.id)).state
        except Exception:
            self.logger.debug("Unable to read flow run state", exc_info=True)
            return False
        if server_state and (server_state.is_final() or server_state.is_paused()):
            self.flow_run.state = server_state
            self._capture_state_report(server_state)
            self._telemetry.update_state(server_state)
            if server_state.is_completed():
                self._telemetry.end_span_on_success()
            elif server_state.is_final():
                self._telemetry.end_span_on_failure(server_state.message)
            return True
        return False

    async def handle_crash(self, exc: BaseException) -> None:
        await self._set_crashed_state(exc, force=True)

    async def _set_crashed_state(self, exc: BaseException, force: bool) -> None:
        # need to shield from asyncio cancellation to ensure we update the state
        # on the server before exiting
        with CancelScope(shield=True):
            state = await exception_to_crashed_state(exc)
            self.logger.error(f"Crash detected! {state.message}")
            self.logger.debug("Crash details:", exc_info=exc)
            await self.set_state(state, force=force)
            self._raised = exc

            self._telemetry.record_exception(exc)
            self._telemetry.end_span_on_failure(state.message)

    async def handle_cancellation(self, exc: BaseException) -> None:
        """Force this run through Cancelling -> Cancelled.

        Async counterpart to `FlowRunEngine.handle_cancellation`. Shielded
        from asyncio cancellation so engine-owned transitions always reach
        the server.
        """
        with CancelScope(shield=True):
            msg = "Flow run was cancelled."
            self.logger.info(msg)
            if self._engine_owns_cancellation_handling():
                await self.set_state(Cancelling(message=msg), force=True)
                await self.set_state(Cancelled(message=msg), force=True)
            self._raised = exc
            self._telemetry.record_exception(exc)
            self._telemetry.end_span_on_failure(msg)

    async def load_subflow_run(
        self,
        parent_task_run: TaskRun,
        client: PrefectClient,
        context: FlowRunContext,
    ) -> Union[FlowRun, None]:
        """
        This method attempts to load an existing flow run for a subflow task
        run, if appropriate.

        If the parent task run is in a final state, we return the existing
        subflow run unless the parent is being rerun and the subflow either
        did not complete or has no persisted result. In those cases a fresh
        run gives the subflow its full retry budget while preserving the
        previous run's history.

        If the parent task run is in a non-final state (e.g. still Running
        after a process restart), we also look for an existing subflow run
        to reattach to, preventing duplicate subflow runs from being created
        under the same parent task run.

        If no existing flow run is found, or if the subflow should be rerun,
        then no flow run is returned.
        """

        # check if the parent flow run is rerunning
        rerunning = (
            context.flow_run.run_count > 1
            if getattr(context, "flow_run", None)
            and isinstance(context.flow_run, FlowRun)
            else False
        )

        assert isinstance(parent_task_run.state, State)

        # Look for an existing subflow run attached to this parent task run first
        # unless this positional slot already holds a non-completed attempt.
        if not (
            parent_task_run.state.is_final()
            and rerunning
            and not parent_task_run.state.is_completed()
        ):
            # A completed match can be older than the API's default page size.
            # Inspect every page before creating a new child with duplicate effects.
            search_all = rerunning and parent_task_run.state.is_completed()
            page_size = None if search_all else 1
            offset = 0
            while True:
                flow_runs = await client.read_flow_runs(
                    flow_run_filter=FlowRunFilter(
                        parent_task_run_id={"any_": [parent_task_run.id]}
                    ),
                    sort=FlowRunSort.EXPECTED_START_TIME_DESC,
                    limit=page_size,
                    offset=offset,
                )
                if match := self._select_reusable_subflow_run(
                    flow_runs, parent_task_run, rerunning=rerunning, context=context
                ):
                    if refreshed_state := self._build_refreshed_tracking_task_state(
                        match, parent_task_run, rerunning=rerunning
                    ):
                        await client.set_task_run_state(
                            task_run_id=parent_task_run.id,
                            state=refreshed_state,
                            force=True,
                        )
                    return match
                if not search_all or not flow_runs:
                    break
                offset += len(flow_runs)

        # If subflow call order changed across parent retries, a completed child run
        # with matching arguments may be attached to a sibling tracking task.
        parent_flow_run_id = getattr(getattr(context, "flow_run", None), "id", None)
        if (
            rerunning
            and parent_task_run.state.is_final()
            and isinstance(parent_flow_run_id, UUID)
            and isinstance(getattr(parent_task_run, "task_key", None), str)
            and parent_task_run.dynamic_key.isdecimal()
        ):
            offset = 0
            while True:
                flow_runs = await client.read_flow_runs(
                    flow_filter=FlowFilter(name={"any_": [self.flow.name]}),
                    flow_run_filter=FlowRunFilter(
                        parent_flow_run_id={"any_": [parent_flow_run_id]}
                    ),
                    sort=FlowRunSort.EXPECTED_START_TIME_DESC,
                    limit=None,
                    offset=offset,
                )
                if match := self._select_reusable_subflow_run(
                    flow_runs,
                    parent_task_run,
                    rerunning=rerunning,
                    context=context,
                    require_completed=True,
                    direct_siblings_only=True,
                ):
                    if refreshed_state := self._build_refreshed_tracking_task_state(
                        match, parent_task_run, rerunning=rerunning
                    ):
                        await client.set_task_run_state(
                            task_run_id=parent_task_run.id,
                            state=refreshed_state,
                            force=True,
                        )
                    return match
                if not flow_runs:
                    break
                offset += len(flow_runs)

        return None

    async def create_flow_run(self, client: PrefectClient) -> FlowRun:
        flow_run_ctx = FlowRunContext.get()
        parameters = self.parameters or {}

        parent_task_run = None

        # this is a subflow run
        if flow_run_ctx:
            raise_if_flow_run_suspension_requested()

            # add a task to a parent flow run that represents the execution of a subflow run
            parent_task = Task(
                name=self.flow.name, fn=self.flow.fn, version=self.flow.version
            )
            setattr(parent_task, "_is_subflow_tracking_task", True)

            parent_task_run = await parent_task.create_run(
                flow_run_context=flow_run_ctx,
                parameters=self.parameters,
                wait_for=self.wait_for,
            )

            # check if there is already a flow run for this subflow
            if subflow_run := await self.load_subflow_run(
                parent_task_run=parent_task_run, client=client, context=flow_run_ctx
            ):
                return subflow_run

        serialized_parameters = self.flow.serialize_parameters(parameters)
        run = await client.create_flow_run(
            flow=self.flow,
            parameters=serialized_parameters,
            state=Pending(),
            parent_task_run_id=getattr(parent_task_run, "id", None),
            context=self._subflow_run_context_metadata(
                parent_task_run, serialized_parameters
            ),
            tags=TagsContext.get().current_tags,
        )
        return self._reserve_created_subflow_run(run, flow_run_ctx)

    async def call_hooks(self, state: Optional[State] = None) -> None:
        if state is None:
            state = self.state
        flow = self.flow
        flow_run = self.flow_run

        if not flow_run:
            raise ValueError("Flow run is not set")

        engine_owns_cancellation_handling = self._engine_owns_cancellation_handling()

        if state.is_failed() and flow.on_failure_hooks:
            hooks = flow.on_failure_hooks
        elif state.is_completed() and flow.on_completion_hooks:
            hooks = flow.on_completion_hooks
        elif (
            engine_owns_cancellation_handling
            and state.is_cancelling()
            and flow.on_cancellation_hooks
        ):
            hooks = flow.on_cancellation_hooks
        elif state.is_crashed() and flow.on_crashed_hooks:
            hooks = flow.on_crashed_hooks
        elif state.is_running() and flow.on_running_hooks:
            hooks = flow.on_running_hooks
        else:
            hooks = None

        for hook in hooks or []:
            hook_name = get_hook_name(hook)

            try:
                self.logger.info(
                    f"Running hook {hook_name!r} in response to entering state"
                    f" {state.name!r}"
                )
                args, kwargs = resolve_flow_hook_arguments(hook, flow, flow_run, state)
                result = hook(*args, **kwargs)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                self.logger.error(
                    f"An error was encountered while running hook {hook_name!r}",
                    exc_info=True,
                )
            else:
                self.logger.info(f"Hook {hook_name!r} finished running successfully")

    @asynccontextmanager
    async def setup_run_context(self, client: Optional[PrefectClient] = None):
        from prefect.utilities.engine import (
            should_log_prints,
        )

        if client is None:
            client = self.client
        if not self.flow_run:
            raise ValueError("Flow run not set")

        self.flow_run = await client.read_flow_run(self.flow_run.id)
        log_prints = should_log_prints(self.flow)
        flow_run_suspension_request = self._get_flow_run_suspension_request()
        if (state := self.flow_run.state) and is_suspended_flow_run_state(state):
            flow_run_suspension_request.mark_requested(state)

        async with AsyncExitStack() as stack:
            # TODO: Explore closing task runner before completing the flow to
            # wait for futures to complete
            if log_prints:
                stack.enter_context(patch_print())
            task_runner = stack.enter_context(self.flow.task_runner.duplicate())
            result_store = get_result_store().update_for_flow(self.flow, _sync=True)
            persist_result = (
                self.flow.persist_result
                if self.flow.persist_result is not None
                else await _aget_default_persist_result()
            )
            stack.enter_context(
                FlowRunContext(
                    flow=self.flow,
                    log_prints=log_prints,
                    flow_run=self.flow_run,
                    parameters=self.parameters,
                    client=client,
                    result_store=result_store,
                    task_runner=task_runner,
                    persist_result=persist_result,
                    flow_run_suspension_request=flow_run_suspension_request,
                )
            )
            # Set deployment context vars only if this is the top-level deployment run
            # (nested flows will inherit via ContextVar propagation)
            if self.flow_run.deployment_id and not _deployment_id.get():
                id_token = _deployment_id.set(self.flow_run.deployment_id)
                params_token = _deployment_parameters.set(self.flow_run.parameters)
                stack.callback(_deployment_id.reset, id_token)
                stack.callback(_deployment_parameters.reset, params_token)
            stack.enter_context(ConcurrencyContextV1())
            stack.enter_context(ConcurrencyContext())
            if lease_id := self.state.state_details.deployment_concurrency_lease_id:
                await stack.enter_async_context(
                    amaintain_concurrency_lease(
                        lease_id,
                        300,
                        raise_on_lease_renewal_failure=True,
                        flow_run_id=self.flow_run.id,
                    )
                )

            # set the logger to the flow run logger
            self.logger: "logging.Logger" = flow_run_logger(
                flow_run=self.flow_run, flow=self.flow
            )

            # update the flow run name if necessary

            if not self._flow_run_name_set and self.flow.flow_run_name:
                flow_run_name = resolve_custom_flow_run_name(
                    flow=self.flow, parameters=self.parameters
                )
                await self.client.set_flow_run_name(
                    flow_run_id=self.flow_run.id, name=flow_run_name
                )
                self.logger.extra["flow_run_name"] = flow_run_name
                self.logger.debug(
                    f"Renamed flow run {self.flow_run.name!r} to {flow_run_name!r}"
                )
                self.flow_run.name = flow_run_name
                self._flow_run_name_set = True

                self._telemetry.update_run_name(name=flow_run_name)
            if self.flow_run.parent_task_run_id:
                _logger = get_run_logger(FlowRunContext.get())
                run_type = "subflow"
            else:
                _logger = self.logger
                run_type = "flow"

            _logger.info(
                f"Beginning {run_type} run {self.flow_run.name!r} for flow {self.flow.name!r}"
            )

            if flow_run_url := url_for(self.flow_run):
                self.logger.info(
                    f"View at {flow_run_url}", extra={"send_to_api": False}
                )

            yield

    @asynccontextmanager
    async def initialize_run(self):
        """
        Enters a client context and creates a flow run if needed.
        """
        with hydrated_context(self.context):
            parent_flow_run_context = FlowRunContext.get()
            self._started_with_in_process_parent_flow_run_context = (
                parent_flow_run_context is not None
                and not parent_flow_run_context.detached
            )
            async with AsyncClientContext.get_or_create() as client_ctx:
                self._client = client_ctx.client
                self._is_started = True

                if not self.flow_run:
                    self.flow_run = await self.create_flow_run(self.client)
                    flow_run_url = url_for(self.flow_run)

                    if flow_run_url:
                        self.logger.info(
                            f"View at {flow_run_url}", extra={"send_to_api": False}
                        )
                else:
                    # Update the empirical policy to match the flow if it is not set
                    if self.flow_run.empirical_policy.retry_delay is None:
                        self.flow_run.empirical_policy.retry_delay = (
                            self.flow.retry_delay_seconds
                        )

                    if self.flow_run.empirical_policy.retries is None:
                        self.flow_run.empirical_policy.retries = self.flow.retries

                    await self.client.update_flow_run(
                        flow_run_id=self.flow_run.id,
                        flow_version=self.flow.version,
                        empirical_policy=self.flow_run.empirical_policy,
                    )

                await self._telemetry.async_start_span(
                    run=self.flow_run,
                    client=self.client,
                    parameters=self.parameters,
                )

                # Keep the control session open until the terminal outcome receipt
                # has been acknowledged by the supervising process.
                with capture_sigterm():
                    try:
                        yield self

                    except TerminationSignal as exc:
                        self.cancel_all_tasks()
                        intent = _termination_intent()
                        if intent == "cancel":
                            await self.handle_cancellation(exc)
                            raise
                        if intent in _SUPERVISOR_OWNED_INTENTS:
                            raise
                        if intent is not None:
                            # Defensive: see sync engine's dispatch for why.
                            self.logger.error(
                                "Unhandled termination intent %r; treating as"
                                " crash. A follow-up PR needs to add a matching"
                                " dispatch branch.",
                                intent,
                            )
                        if self.flow_run.state and self.flow_run.state.is_final():
                            # A termination signal that lands during teardown
                            # must not overwrite an already-reported final state
                            if not self._started_with_in_process_parent_flow_run_context:
                                exc._after_final_state = True
                            self.logger.debug(
                                "Termination signal was received after the flow"
                                " run reached a final state",
                                exc_info=exc,
                            )
                        else:
                            await self.handle_crash(exc)
                        raise
                    except Exception as exc:
                        # Exceptions from user code are handled in `run_context`;
                        # one that escapes before the run is final (e.g. from
                        # `setup_run_context`) would otherwise leave it Running
                        if self.flow_run.state and not self.flow_run.state.is_final():
                            await self._handle_crash_unless_final_on_server(exc)
                        raise
                    except (Abort, Pause) as exc:
                        if state := getattr(exc, "state", None):
                            # we set attribute explicitly because
                            # internals will have already called the state change API
                            self.flow_run.state = state
                            self._capture_state_report(state)
                        elif isinstance(exc, Abort):
                            self._attempt_conclusion = (
                                EngineOutcomeReceipt.orchestration_aborted()
                            )
                        raise
                    except GeneratorExit:
                        # Do not capture generator exits as crashes
                        raise
                    except BaseException as exc:
                        if (
                            _is_async_runtime_cancellation(exc)
                            and _termination_intent() == "cancel"
                        ):
                            if (
                                self.flow_run.state
                                and not self.flow_run.state.is_final()
                            ):
                                await self.handle_cancellation(exc)
                                raise TerminationSignal(signal.SIGTERM) from exc
                            else:
                                self.logger.debug(
                                    "Async cancellation was raised after user code"
                                    " finished executing",
                                    exc_info=exc,
                                )
                                raise
                        if (
                            _is_async_runtime_cancellation(exc)
                            and _termination_intent() in _SUPERVISOR_OWNED_INTENTS
                        ):
                            # A supervisor-driven SIGTERM can surface here as a cancellation
                            # rather than a TerminationSignal.
                            raise TerminationSignal(signal.SIGTERM) from exc
                        # We don't want to crash a flow run if the user code finished executing
                        if self.flow_run.state and not self.flow_run.state.is_final():
                            # BaseExceptions are caught and handled as crashes
                            await self.handle_crash(exc)
                            raise
                        else:
                            self.logger.debug(
                                "BaseException was raised after user code finished executing",
                                exc_info=exc,
                            )
                    finally:
                        self._report_run_finished(non_completed_log_level=logging.ERROR)
                        self._is_started = False
                        self._client = None

    # --------------------------
    #
    # The following methods compose the main task run loop
    #
    # --------------------------

    @asynccontextmanager
    async def _setup_flow_run_suspension_request_async(
        self,
    ) -> AsyncGenerator[FlowRunSuspensionRequest, None]:
        """
        Async counterpart of `setup_flow_run_suspension_request`, which waits for
        the observer's first check without blocking the event loop.
        """
        if not self.flow_run:
            raise ValueError("Flow run not set")

        flow_run_suspension_request, prestarted_observer = (
            self._adopt_flow_run_suspension_request(self.flow_run)
        )
        async with AsyncExitStack() as stack:
            stack.enter_context(
                register_flow_run_suspension_request(
                    self.flow_run.id, flow_run_suspension_request
                )
            )
            if prestarted_observer is not None:
                await prestarted_observer.ready_event.wait_async()
            elif self.flow_run.deployment_id:
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        self.flow_run.id, flow_run_suspension_request
                    )
                )

            flow_run_suspension_request.raise_if_requested()
            yield flow_run_suspension_request

    @asynccontextmanager
    async def start(self) -> AsyncGenerator[None, None]:
        async with self.initialize_run():
            with (
                trace.use_span(self._telemetry.span)
                if self._telemetry.span
                else nullcontext()
            ):
                async with AsyncExitStack() as stack:
                    if (
                        type(self).setup_flow_run_suspension_request
                        is BaseFlowRunEngine.setup_flow_run_suspension_request
                    ):
                        await stack.enter_async_context(
                            self._setup_flow_run_suspension_request_async()
                        )
                    else:
                        stack.enter_context(self.setup_flow_run_suspension_request())
                    await self.begin_run()

                    yield

    @asynccontextmanager
    async def run_context(self):
        timeout_context = timeout_async if self.flow.isasync else timeout
        # reenter the run context to ensure it is up to date for every run
        async with self.setup_run_context():
            raise_if_flow_run_suspension_requested()
            try:
                with timeout_context(
                    seconds=self.flow.timeout_seconds,
                    timeout_exc_type=FlowRunTimeoutError,
                ):
                    with _send_heartbeats(self, join_on_exit=False):
                        self.logger.debug(
                            f"Executing flow {self.flow.name!r} for flow run {self.flow_run.name!r}..."
                        )
                        yield self
            except TerminationSignal:
                self.cancel_all_tasks()
                raise
            except TimeoutError as exc:
                await self.handle_timeout(exc)
            except Exception as exc:
                self.logger.exception("Encountered exception during execution: %r", exc)
                if self.state.is_final() or self._return_value is not NotSet:
                    raise
                await self.handle_exception(exc)

    async def call_flow_fn(self) -> Coroutine[Any, Any, R]:
        """
        Convenience method to call the flow function. Returns a coroutine if the
        flow is async.
        """
        assert self.flow.isasync, "Flow must be async to be run with AsyncFlowRunEngine"

        result = await call_with_parameters(self.flow.fn, self.parameters)
        await self.handle_success(result)
        return result


def run_flow_sync(
    flow: Flow[P, R],
    flow_run: Optional[FlowRun] = None,
    parameters: Optional[Dict[str, Any]] = None,
    wait_for: Optional[Iterable[PrefectFuture[Any]]] = None,
    return_type: Literal["state", "result"] = "result",
    context: Optional[dict[str, Any]] = None,
) -> Union[R, State, None]:
    engine = FlowRunEngine[P, R](
        flow=flow,
        parameters=parameters,
        flow_run=flow_run,
        wait_for=wait_for,
        context=context,
    )

    with engine.start():
        while engine.is_running():
            with engine.run_context():
                engine.call_flow_fn()

    return engine.state if return_type == "state" else engine.result()


async def run_flow_async(
    flow: Flow[P, R],
    flow_run: Optional[FlowRun] = None,
    parameters: Optional[Dict[str, Any]] = None,
    wait_for: Optional[Iterable[PrefectFuture[Any]]] = None,
    return_type: Literal["state", "result"] = "result",
    context: Optional[dict[str, Any]] = None,
) -> Union[R, State, None]:
    engine = AsyncFlowRunEngine[P, R](
        flow=flow,
        parameters=parameters,
        flow_run=flow_run,
        wait_for=wait_for,
        context=context,
    )

    async with engine.start():
        while engine.is_running():
            async with engine.run_context():
                await engine.call_flow_fn()

    return engine.state if return_type == "state" else await engine.result()


def run_generator_flow_sync(
    flow: Flow[P, R],
    flow_run: Optional[FlowRun] = None,
    parameters: Optional[Dict[str, Any]] = None,
    wait_for: Optional[Iterable[PrefectFuture[Any]]] = None,
    return_type: Literal["state", "result"] = "result",
    context: Optional[dict[str, Any]] = None,
) -> Generator[R, None, None]:
    if return_type != "result":
        raise ValueError("The return_type for a generator flow must be 'result'")

    engine = FlowRunEngine[P, R](
        flow=flow,
        parameters=parameters,
        flow_run=flow_run,
        wait_for=wait_for,
        context=context,
    )

    with engine.start():
        while engine.is_running():
            with engine.run_context():
                call_args, call_kwargs = parameters_to_args_kwargs(
                    flow.fn, engine.parameters or {}
                )
                gen = flow.fn(*call_args, **call_kwargs)
                try:
                    while True:
                        gen_result = next(gen)
                        # link the current state to the result for dependency tracking
                        link_state_to_flow_run_result(engine.state, gen_result)
                        yield gen_result
                except StopIteration as exc:
                    engine.handle_success(exc.value)
                except GeneratorExit as exc:
                    engine.handle_success(None)
                    gen.throw(exc)

    return engine.result()


async def run_generator_flow_async(
    flow: Flow[P, R],
    flow_run: Optional[FlowRun] = None,
    parameters: Optional[Dict[str, Any]] = None,
    wait_for: Optional[Iterable[PrefectFuture[R]]] = None,
    return_type: Literal["state", "result"] = "result",
    context: Optional[dict[str, Any]] = None,
) -> AsyncGenerator[R, None]:
    if return_type != "result":
        raise ValueError("The return_type for a generator flow must be 'result'")

    engine = AsyncFlowRunEngine[P, R](
        flow=flow,
        parameters=parameters,
        flow_run=flow_run,
        wait_for=wait_for,
        context=context,
    )

    async with engine.start():
        while engine.is_running():
            async with engine.run_context():
                call_args, call_kwargs = parameters_to_args_kwargs(
                    flow.fn, engine.parameters or {}
                )
                gen = flow.fn(*call_args, **call_kwargs)
                try:
                    while True:
                        # can't use anext in Python < 3.10
                        gen_result = await gen.__anext__()
                        # link the current state to the result for dependency tracking
                        link_state_to_flow_run_result(engine.state, gen_result)
                        yield gen_result
                except StopAsyncIteration:
                    await engine.handle_success(None)
                except GeneratorExit:
                    await engine.handle_success(None)
                    await gen.aclose()
                    raise

    # async generators can't return, but we can raise failures here
    if engine.state.is_failed():
        await engine.result()


def run_flow(
    flow: Flow[P, R],
    flow_run: Optional[FlowRun] = None,
    parameters: Optional[Dict[str, Any]] = None,
    wait_for: Optional[Iterable[PrefectFuture[R]]] = None,
    return_type: Literal["state", "result"] = "result",
    error_logger: Optional[logging.Logger] = None,
    context: Optional[dict[str, Any]] = None,
) -> (
    R
    | State
    | None
    | Coroutine[Any, Any, R | State | None]
    | Generator[R, None, None]
    | AsyncGenerator[R, None]
):
    ret_val: Union[
        R,
        State,
        None,
        Coroutine[Any, Any, R | State | None],
        Generator[R, None, None],
        AsyncGenerator[R, None],
    ] = None

    try:
        kwargs: dict[str, Any] = dict(
            flow=flow,
            flow_run=flow_run,
            parameters=_flow_parameters(
                flow=flow, flow_run=flow_run, parameters=parameters
            ),
            wait_for=wait_for,
            return_type=return_type,
            context=context,
        )

        if flow.isasync and flow.isgenerator:
            ret_val = run_generator_flow_async(**kwargs)
        elif flow.isgenerator:
            ret_val = run_generator_flow_sync(**kwargs)
        elif flow.isasync:
            ret_val = run_flow_async(**kwargs)
        else:
            ret_val = run_flow_sync(**kwargs)
    except (Abort, Pause):
        raise
    except Exception:
        if error_logger:
            error_logger.error(
                "Engine execution exited with unexpected exception", exc_info=True
            )
        raise
    except BaseException as exc:
        # This top-level wrapper can fail before setup_run_context() installs
        # the flow-run-scoped logger onto the engine.  This branch
        # intentionally preserves per-run error logging for interrupts such
        # as KeyboardInterrupt and SystemExit that would otherwise bypass
        # the Exception handler above. Runner-delivered control intents
        # (cancel today; suspend in a follow-up) and termination signals that
        # arrive after the run has already reached a final state already have
        # dedicated engine handling, so logging them again here is just noisy.
        is_handled_termination = isinstance(exc, TerminationSignal) and (
            _termination_intent() is not None or exc._after_final_state
        )
        if error_logger and not is_handled_termination:
            error_logger.error(
                "Engine execution interrupted by base exception", exc_info=True
            )
        raise
    return ret_val


def _flow_parameters(
    flow: Flow[P, R], flow_run: Optional[FlowRun], parameters: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    if parameters:
        # This path is taken when a flow is being called directly with
        # parameters, in that case just return the parameters as-is.
        return parameters

    # Otherwise the flow is being executed indirectly and we may need to grab
    # the parameters from the flow run. We also need to resolve any default
    # parameters that are defined on the flow function itself.

    parameters = flow_run.parameters if flow_run else {}
    call_args, call_kwargs = parameters_to_args_kwargs(flow.fn, parameters)
    return get_call_parameters(flow.fn, call_args, call_kwargs)


def run_flow_in_subprocess(
    flow: "Flow[..., Any]",
    flow_run: "FlowRun | None" = None,
    parameters: dict[str, Any] | None = None,
    wait_for: Iterable[PrefectFuture[Any]] | None = None,
    context: dict[str, Any] | None = None,
    env: dict[str, str | None] | None = None,
) -> multiprocessing.context.SpawnProcess:
    """
    Run a flow in a subprocess.

    Note the result of the flow will only be accessible if the flow is configured to
    persist its result.

    Args:
        flow: The flow to run.
        flow_run: The flow run object containing run metadata.
        parameters: The parameters to use when invoking the flow.
        wait_for: The futures to wait for before starting the flow.
        context: A serialized context to hydrate before running the flow. If not provided,
            the current context will be used. A serialized context should be provided if
            this function is called in a separate memory space from the parent run (e.g.
            in a subprocess or on another machine).
        env: Additional environment variables to set in the subprocess.

    Returns:
        A multiprocessing.context.SpawnProcess representing the process that is running the flow.
    """
    from prefect.flow_engine import run_flow

    @wraps(run_flow)
    def run_flow_with_env(
        *args: Any,
        env: dict[str, str | None] | None = None,
        remove_env: set[str] | None = None,
        **kwargs: Any,
    ):
        """
        Wrapper function to update environment variables and settings before running the flow.
        """
        for key in remove_env or ():
            os.environ.pop(key, None)
        os.environ.update(_runtime_subprocess_env(env))
        settings_context = get_settings_context()
        # Create a new settings context with a new settings object to pick up the updated
        # environment variables
        with SettingsContext(
            profile=settings_context.profile,
            settings=Settings(),
        ):
            with handle_engine_signals(getattr(flow_run, "id", None)):
                maybe_coro = run_flow(*args, **kwargs)
                if asyncio.iscoroutine(maybe_coro):
                    # This is running in a brand new process, so there won't be an existing
                    # event loop.
                    asyncio.run(maybe_coro)

    ctx = multiprocessing.get_context("spawn")

    context = context or serialize_context()
    merged_env: dict[str, str | None] = (
        get_current_settings().to_environment_variables(exclude_unset=True)
        | os.environ
        | {
            # TODO: make this a thing we can pass into the engine
            "PREFECT__ENABLE_CANCELLATION_AND_CRASHED_HOOKS": "false",
        }
        | (env or {})
    )
    sanitized_merged_env = sanitize_subprocess_env(merged_env)
    runtime_env = _runtime_subprocess_env(sanitized_merged_env)
    startup_env = {
        key: value
        for key, value in sanitized_merged_env.items()
        if key in _CONTROL_CHANNEL_ENV_KEYS
    }
    wrapped_call = cloudpickle_wrapped_call(
        run_flow_with_env,
        env=runtime_env,
        remove_env={key for key, value in merged_env.items() if value is None},
        flow=flow,
        flow_run=flow_run,
        parameters=parameters,
        wait_for=wait_for,
        context=context,
    )

    process = ctx.Process(
        target=_run_serialized_call_with_control_bootstrap,
        args=(cast(bytes, wrapped_call.args[0]), startup_env),
    )
    process.start()

    return process


if __name__ == "__main__":
    raise SystemExit(_main())
