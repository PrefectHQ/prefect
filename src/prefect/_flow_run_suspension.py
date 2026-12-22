from __future__ import annotations

import asyncio
import contextvars
import os
import threading
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, NamedTuple
from uuid import UUID

from prefect._internal.concurrency.primitives import Event
from prefect.client.schemas.objects import State
from prefect.exceptions import Pause
from prefect.logging.loggers import get_logger
from prefect.settings import get_current_settings


class FlowRunSuspensionRequest:
    """
    Mutable in-process suspension request shared by flow, child flow, and task contexts.

    The stored state is the server-accepted `Suspended` state that should be raised
    through Prefect's existing `Pause` control-flow path at the next orchestration
    boundary.
    """

    def __init__(self) -> None:
        self._suspended_state: State | None = None
        self._lock = threading.Lock()

    def mark_requested(self, state: State) -> None:
        with self._lock:
            self._suspended_state = state

    def get_state(self) -> State | None:
        with self._lock:
            return self._suspended_state

    def is_requested(self) -> bool:
        return self.get_state() is not None

    def raise_if_requested(self) -> None:
        if state := self.get_state():
            raise Pause(state=state)


def is_suspended_flow_run_state(state: State | None) -> bool:
    return bool(state and state.is_paused() and state.name == "Suspended")


_active_flow_run_suspension_requests: dict[UUID, FlowRunSuspensionRequest] = {}
_active_flow_run_suspension_requests_lock = threading.Lock()


@contextmanager
def register_flow_run_suspension_request(
    flow_run_id: UUID,
    suspension_request: FlowRunSuspensionRequest,
) -> Generator[None, None, None]:
    with _active_flow_run_suspension_requests_lock:
        _active_flow_run_suspension_requests[flow_run_id] = suspension_request

    try:
        yield
    finally:
        with _active_flow_run_suspension_requests_lock:
            if (
                _active_flow_run_suspension_requests.get(flow_run_id)
                is suspension_request
            ):
                _active_flow_run_suspension_requests.pop(flow_run_id, None)


def mark_flow_run_suspension_requested(flow_run_id: UUID, state: State) -> bool:
    with _active_flow_run_suspension_requests_lock:
        suspension_request = _active_flow_run_suspension_requests.get(flow_run_id)

    if suspension_request is None:
        return False

    suspension_request.mark_requested(state)
    return True


def raise_if_flow_run_suspension_requested() -> None:
    from prefect.context import FlowRunContext

    if flow_run_context := FlowRunContext.get():
        flow_run_context.flow_run_suspension_request.raise_if_requested()


class ObserverReadyEvent:
    """
    An event that a thread and an event loop can both wait for.

    The async flow run engine waits for the suspension observer without blocking
    its event loop, which other flow runs may share.
    """

    def __init__(self) -> None:
        self._event = threading.Event()
        self._async_event = Event()

    def set(self) -> None:
        self._event.set()
        self._async_event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)

    async def wait_async(self) -> None:
        await self._async_event.wait()


_SharedObserverKey = tuple[
    type[Any],
    str | None,
    str | None,
    str | None,
    bool,
    str | None,
    bool,
    float,
    str,
    tuple[tuple[str, str], ...],
    bool,
    int,
    float,
    frozenset[int],
    bool,
    float,
]


@dataclass(eq=False)
class _SuspensionWatchEntry:
    flow_run_id: UUID
    suspension_request: FlowRunSuspensionRequest
    ready_event: ObserverReadyEvent = field(default_factory=ObserverReadyEvent)
    stopped: bool = False
    started: bool = False
    initial_check_task: asyncio.Task[None] | None = None


class _SharedFlowRunSuspensionObserver:
    """
    A single daemon thread, event loop, and `FlowRunSuspendingObserver` shared
    by concurrent flow runs using the same connection settings.
    """

    def __init__(
        self,
        key: _SharedObserverKey,
        observer_cls: type[Any],
        polling_interval: float,
        context: contextvars.Context,
    ) -> None:
        self._key = key
        self._observer_cls = observer_cls
        self._polling_interval = polling_interval
        self._context = context
        self._logger = get_logger("flow_run_suspension")
        self._pid = os.getpid()
        self._watches: set[_SuspensionWatchEntry] = set()
        self._retiring_watches: set[_SuspensionWatchEntry] = set()
        self._pending_ready: set[_SuspensionWatchEntry] = set()
        self._stopping = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._run_task: asyncio.Task[None] | None = None
        self._shutdown_event: asyncio.Event | None = None
        self._observer: Any = None
        self._watch_tasks: dict[asyncio.Task[None], _SuspensionWatchEntry] = {}
        self.thread = threading.Thread(target=self._observer_thread, daemon=True)

    @property
    def is_stopping(self) -> bool:
        with _shared_observers_lock:
            return self._stopping

    @property
    def should_join_thread(self) -> bool:
        with _shared_observers_lock:
            return (
                self._stopping and not self._watches and self.thread.ident is not None
            )

    def accepts_watches_locked(self) -> bool:
        return not self._stopping and self._pid == os.getpid()

    def has_watch_for_locked(self, flow_run_id: UUID) -> bool:
        return any(w.flow_run_id == flow_run_id for w in self._watches) or any(
            w.flow_run_id == flow_run_id for w in self._retiring_watches
        )

    def notify_pending_watches(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            loop.call_soon_threadsafe(self._start_pending_watches)
        except RuntimeError:
            pass

    def add_watch_locked(
        self, watch: _SuspensionWatchEntry
    ) -> asyncio.AbstractEventLoop | None:
        self._watches.add(watch)
        self._pending_ready.add(watch)
        return self._loop

    def stop_watch(self, watch: _SuspensionWatchEntry) -> None:
        with _shared_observers_lock:
            if watch.stopped:
                return
            watch.stopped = True
            self._watches.discard(watch)

            should_shutdown = not self._watches
            if should_shutdown:
                self._stopping = True
                if _shared_observers.get(self._key) is self:
                    _shared_observers.pop(self._key, None)

            loop = self._loop
            if loop is not None and not should_shutdown:
                self._retiring_watches.add(watch)

        if loop is not None:
            try:
                loop.call_soon_threadsafe(
                    self._on_watch_stopped,
                    watch,
                    should_shutdown,
                )
            except RuntimeError:
                with _shared_observers_lock:
                    self._retiring_watches.discard(watch)
                self._mark_watch_ready(watch)
        else:
            self._mark_watch_ready(watch)

    def _mark_watch_ready(self, watch: _SuspensionWatchEntry) -> None:
        with _shared_observers_lock:
            self._pending_ready.discard(watch)
        watch.ready_event.set()

    def _mark_suspended(self, flow_run_id: UUID, state: State) -> None:
        with _shared_observers_lock:
            watches = [w for w in self._watches if w.flow_run_id == flow_run_id]

        for watch in watches:
            watch.suspension_request.mark_requested(state)

    def _handle_failure(self, failed_flow_run_ids: set[UUID]) -> None:
        with _shared_observers_lock:
            self._stopping = True
            if _shared_observers.get(self._key) is self:
                _shared_observers.pop(self._key, None)
            loop = self._loop
            shutdown_event = self._shutdown_event

        if loop is not None and shutdown_event is not None:
            try:
                loop.call_soon_threadsafe(shutdown_event.set)
            except RuntimeError:
                pass

    def _start_pending_watches(self) -> None:
        if self._observer is None:
            return
        with _shared_observers_lock:
            to_start = [w for w in self._watches if not w.started and not w.stopped]
            for w in to_start:
                w.started = True

        for watch in to_start:
            task = asyncio.create_task(self._watch_flow_run(watch))
            watch.initial_check_task = task
            self._watch_tasks[task] = watch
            task.add_done_callback(
                lambda done_task, w=watch: self._on_watch_task_done(w, done_task)
            )

    def _on_watch_task_done(
        self,
        watch: _SuspensionWatchEntry,
        task: asyncio.Task[None],
    ) -> None:
        self._watch_tasks.pop(task, None)
        self._mark_watch_ready(watch)

    def _on_watch_stopped(
        self,
        watch: _SuspensionWatchEntry,
        should_shutdown: bool,
    ) -> None:
        # The first check retries until it reads the flow run, so a watch still
        # in it must be cancelled to exit. Checking `ready_event` on the loop
        # thread, where it is set, keeps a finished check from being cancelled.
        if watch.initial_check_task is not None and not watch.ready_event.is_set():
            watch.initial_check_task.cancel()
        elif not watch.started:
            self._mark_watch_ready(watch)

        if self._observer is not None:
            remove = getattr(self._observer, "remove_in_flight_flow_run_id", None)
            if remove is not None:
                remove(watch.flow_run_id)

        with _shared_observers_lock:
            self._retiring_watches.discard(watch)

        if should_shutdown:
            if self._observer is None and self._run_task is not None:
                self._run_task.cancel()
            elif self._shutdown_event is not None:
                self._shutdown_event.set()

    async def _watch_flow_run(self, watch: _SuspensionWatchEntry) -> None:
        assert self._observer is not None
        try:
            await self._observer.watch_flow_run_id(watch.flow_run_id)
        except asyncio.CancelledError:
            if not watch.stopped:
                raise
        except Exception:
            self._logger.debug(
                "Flow run suspension initial check failed for flow run %s",
                watch.flow_run_id,
                exc_info=True,
            )
        finally:
            self._mark_watch_ready(watch)
            current_task = asyncio.current_task()
            if current_task is not None:
                self._watch_tasks.pop(current_task, None)

    async def _run(self) -> None:
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        shutdown_event = asyncio.Event()

        with _shared_observers_lock:
            if self._stopping or not self._watches or task is None:
                return
            self._loop = loop
            self._run_task = task
            self._shutdown_event = shutdown_event

        try:
            async with self._observer_cls(
                on_suspended=self._mark_suspended,
                polling_interval=self._polling_interval,
                on_failure=self._handle_failure,
            ) as observer:
                self._observer = observer
                self._start_pending_watches()
                with _shared_observers_lock:
                    if self._stopping or not self._watches:
                        shutdown_event.set()
                try:
                    await shutdown_event.wait()
                finally:
                    while True:
                        self._start_pending_watches()
                        pending_watch_tasks = list(self._watch_tasks.items())
                        for watch_task, watch in pending_watch_tasks:
                            if watch.stopped and not watch_task.done():
                                watch_task.cancel()

                        pending_tasks: list[asyncio.Task[None]] = [
                            watch_task for watch_task, _ in pending_watch_tasks
                        ]
                        get_confirmations = getattr(
                            observer, "pending_confirmation_tasks", None
                        )
                        if get_confirmations is not None:
                            pending_tasks.extend(get_confirmations())

                        if not pending_tasks:
                            break

                        await asyncio.gather(*pending_tasks, return_exceptions=True)
        except asyncio.CancelledError:
            if not self._stopping:
                raise
        finally:
            self._observer = None
            with _shared_observers_lock:
                self._stopping = True
                self._loop = None
                self._run_task = None
                self._shutdown_event = None
                if _shared_observers.get(self._key) is self:
                    _shared_observers.pop(self._key, None)

    def abort_startup(self) -> None:
        with _shared_observers_lock:
            self._stopping = True
            self._loop = None
            self._run_task = None
            self._shutdown_event = None
            if _shared_observers.get(self._key) is self:
                _shared_observers.pop(self._key, None)
            self._watches.clear()
            self._retiring_watches.clear()
            pending_ready = list(self._pending_ready)
            self._pending_ready.clear()
        for watch in pending_ready:
            watch.ready_event.set()

    def _observer_thread(self) -> None:
        try:
            self._context.run(lambda: asyncio.run(self._run()))
        except Exception:
            self._logger.debug(
                "Flow run suspension observer exited with an exception",
                exc_info=True,
            )
        finally:
            with _shared_observers_lock:
                self._stopping = True
                self._loop = None
                self._run_task = None
                self._shutdown_event = None
                if _shared_observers.get(self._key) is self:
                    _shared_observers.pop(self._key, None)
                self._watches.clear()
                self._retiring_watches.clear()
                pending_ready = list(self._pending_ready)
                self._pending_ready.clear()
            for watch in pending_ready:
                watch.ready_event.set()


class _StopWatch:
    def __init__(
        self,
        shared: _SharedFlowRunSuspensionObserver,
        watch: _SuspensionWatchEntry,
    ) -> None:
        self._shared = shared
        self._watch = watch

    def __call__(self) -> None:
        self._shared.stop_watch(self._watch)

    @property
    def should_join(self) -> bool:
        return self._shared.should_join_thread


_shared_observers: dict[_SharedObserverKey, _SharedFlowRunSuspensionObserver] = {}
_shared_observers_lock = threading.Lock()


def _reset_shared_observers_after_fork() -> None:
    global _shared_observers_lock
    _shared_observers_lock = threading.Lock()
    _shared_observers.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_shared_observers_after_fork)


def _get_shared_observer_key(
    observer_cls: type[Any],
    polling_interval: float,
) -> _SharedObserverKey:
    settings = get_current_settings()
    retry_extra_codes = settings.client.retry_extra_codes
    if retry_extra_codes is None:
        normalized_retry_extra_codes: frozenset[int] = frozenset()
    elif isinstance(retry_extra_codes, int):
        normalized_retry_extra_codes = frozenset({retry_extra_codes})
    elif isinstance(retry_extra_codes, str):
        normalized_retry_extra_codes = frozenset(
            int(code.strip()) for code in retry_extra_codes.split(",") if code.strip()
        )
    else:
        normalized_retry_extra_codes = frozenset(
            int(code) for code in retry_extra_codes
        )
    return (
        observer_cls,
        settings.api.url,
        settings.api.key.get_secret_value() if settings.api.key is not None else None,
        (
            settings.api.auth_string.get_secret_value()
            if settings.api.auth_string is not None
            else None
        ),
        settings.api.tls_insecure_skip_verify,
        settings.api.ssl_cert_file,
        settings.api.enable_http2,
        settings.api.request_timeout,
        settings.cloud.api_url,
        tuple(sorted(settings.client.custom_headers.items())),
        settings.client.csrf_support_enabled,
        settings.client.max_retries,
        settings.client.retry_jitter_factor,
        normalized_retry_extra_codes,
        settings.client.server_version_check_enabled,
        polling_interval,
    )


def _start_flow_run_suspension_observer(
    flow_run_id: UUID,
    suspension_request: FlowRunSuspensionRequest,
    polling_interval: float = 10,
) -> tuple[threading.Thread, ObserverReadyEvent, Callable[[], None]]:
    """
    Watch a flow run for suspension on a shared observer thread for the current
    connection settings, starting the thread if none is running.

    Returns the thread, an event that is set once the observer has made its first
    check of the flow run or has exited, and a function that stops watching this
    flow run.
    """
    from prefect._internal.observers import FlowRunSuspendingObserver

    key = _get_shared_observer_key(FlowRunSuspendingObserver, polling_interval)
    watch = _SuspensionWatchEntry(
        flow_run_id=flow_run_id,
        suspension_request=suspension_request,
    )

    with _shared_observers_lock:
        shared = _shared_observers.get(key)
        if shared is None or not shared.accepts_watches_locked():
            shared = _SharedFlowRunSuspensionObserver(
                key=key,
                observer_cls=FlowRunSuspendingObserver,
                polling_interval=polling_interval,
                context=contextvars.copy_context(),
            )
            _shared_observers[key] = shared
            start_thread = True
        elif shared.has_watch_for_locked(flow_run_id):
            # An overlapping execution of the same flow run (e.g. resumed before
            # the prior execution exited) needs its own observer checkpoint and
            # notification lifetime so delayed events for the old execution do
            # not suspend the resumed one.
            shared = _SharedFlowRunSuspensionObserver(
                key=key,
                observer_cls=FlowRunSuspendingObserver,
                polling_interval=polling_interval,
                context=contextvars.copy_context(),
            )
            start_thread = True
        else:
            start_thread = False

        loop = shared.add_watch_locked(watch)

    if start_thread:
        try:
            shared.thread.start()
        except BaseException:
            shared.abort_startup()
            raise
    elif loop is not None:
        shared.notify_pending_watches(loop)

    return shared.thread, watch.ready_event, _StopWatch(shared, watch)


@contextmanager
def observe_flow_run_suspension(
    flow_run_id: UUID,
    suspension_request: FlowRunSuspensionRequest,
    polling_interval: float = 10,
) -> Generator[None, None, None]:
    thread, ready_event, stop = _start_flow_run_suspension_observer(
        flow_run_id, suspension_request, polling_interval
    )

    try:
        # A signal, such as SIGTERM, can interrupt this wait.
        ready_event.wait()
        yield
    finally:
        stop()
        if thread.ident is not None and (
            not isinstance(stop, _StopWatch) or stop.should_join
        ):
            thread.join(timeout=2)


@asynccontextmanager
async def observe_flow_run_suspension_async(
    flow_run_id: UUID,
    suspension_request: FlowRunSuspensionRequest,
    polling_interval: float = 10,
) -> AsyncGenerator[None, None]:
    """
    Async counterpart of `observe_flow_run_suspension`.

    Waits for the observer's first check without blocking the event loop, so other
    work on the loop, such as other flow runs, keeps running meanwhile. Leaving
    the context stops the observer without waiting for its thread to exit, so the
    thread can still be closing its connections after the context exits.
    """
    _, ready_event, stop = _start_flow_run_suspension_observer(
        flow_run_id, suspension_request, polling_interval
    )

    try:
        await ready_event.wait_async()
        yield
    finally:
        stop()


class PrestartedFlowRunSuspensionObserver(NamedTuple):
    suspension_request: FlowRunSuspensionRequest
    ready_event: ObserverReadyEvent


_prestarted_flow_run_suspension_observers: dict[
    UUID, PrestartedFlowRunSuspensionObserver
] = {}
_prestarted_flow_run_suspension_observers_lock = threading.Lock()


@contextmanager
def prestart_flow_run_suspension_observer(
    flow_run_id: UUID,
) -> Generator[Callable[[], None], None, None]:
    """
    Start a thread that watches a flow run for suspension, and yield a function
    that stops it.

    While the context is open and the observer is not stopped,
    `adopt_prestarted_flow_run_suspension_observer` returns this observer, and the
    flow run engine for `flow_run_id` uses it instead of starting its own. After
    the yielded function is called, the engine starts its own observer as if none
    was prestarted. Exiting the context stops the observer. If no API URL is
    configured, no observer is started and the yielded function does nothing.
    """
    if not get_current_settings().api.url:
        # Without an API URL, `get_client` starts an ephemeral server, and that
        # startup is not safe to run from the observer thread and the caller at
        # the same time.
        yield lambda: None
        return

    suspension_request = FlowRunSuspensionRequest()
    # The observer does not wait for its first check here, so it connects while
    # the caller loads the flow run and the flow.
    thread, ready_event, stop_observer = _start_flow_run_suspension_observer(
        flow_run_id, suspension_request
    )
    prestarted_observer = PrestartedFlowRunSuspensionObserver(
        suspension_request, ready_event
    )
    with _prestarted_flow_run_suspension_observers_lock:
        _prestarted_flow_run_suspension_observers[flow_run_id] = prestarted_observer
    stopped = threading.Event()

    def stop() -> None:
        with _prestarted_flow_run_suspension_observers_lock:
            if (
                _prestarted_flow_run_suspension_observers.get(flow_run_id)
                is prestarted_observer
            ):
                _prestarted_flow_run_suspension_observers.pop(flow_run_id, None)
        stopped.set()
        stop_observer()

    try:
        yield stop
    finally:
        stopped_early = stopped.is_set()
        was_ready = ready_event.is_set()
        stop()
        # A thread cancelled during its first check, or stopped early for a run
        # without a deployment, can take time to close its client. Joining it
        # would delay the caller, and no engine uses it.
        if (
            not stopped_early
            and was_ready
            and thread.ident is not None
            and (not isinstance(stop_observer, _StopWatch) or stop_observer.should_join)
        ):
            thread.join(timeout=2)


def adopt_prestarted_flow_run_suspension_observer(
    flow_run_id: UUID,
) -> PrestartedFlowRunSuspensionObserver | None:
    """
    Return the observer prestarted for `flow_run_id`, or None if there is none.

    The caller must use the observer's `suspension_request` as its own, and wait
    for its `ready_event` before it proposes a Running state.
    """
    with _prestarted_flow_run_suspension_observers_lock:
        return _prestarted_flow_run_suspension_observers.get(flow_run_id)
