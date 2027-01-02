"""
Interface and implementations of the Dask Task Runner.
[Task Runners](https://www.prefect.io/docs/v3/concepts/task-runners)
in Prefect are responsible for managing the execution of Prefect task runs.
Generally speaking, users are not expected to interact with
task runners outside of configuring and initializing them for a flow.

Example:
    ```python
    import time

    from prefect import flow, task

    @task
    def shout(number):
        time.sleep(0.5)
        print(f"#{number}")

    @flow
    def count_to(highest_number):
        for number in range(highest_number):
            shout.submit(number)

    if __name__ == "__main__":
        count_to(10)

    # outputs
    #0
    #1
    #2
    #3
    #4
    #5
    #6
    #7
    #8
    #9
    ```

    Switching to a `DaskTaskRunner`:
    ```python
    import time

    from prefect import flow, task
    from prefect_dask import DaskTaskRunner

    @task
    def shout(number):
        time.sleep(0.5)
        print(f"#{number}")

    @flow(task_runner=DaskTaskRunner)
    def count_to(highest_number):
        for number in range(highest_number):
            shout.submit(number)

    if __name__ == "__main__":
        count_to(10)

    # outputs
    #3
    #7
    #2
    #6
    #4
    #0
    #1
    #5
    #8
    #9
    ```
"""

from __future__ import annotations

import asyncio
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
from typing import (
    Any,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Optional,
    Set,
    TypeVar,
    Union,
    overload,
)
from uuid import UUID

import distributed
import distributed.deploy
import distributed.deploy.cluster
from typing_extensions import ParamSpec

from prefect.client.orchestration import SyncPrefectClient, get_client
from prefect.client.schemas.objects import RunInput, State, StateDetails
from prefect.client.schemas.responses import SetStateStatus, StateWaitDetails
from prefect.context import FlowRunContext, SettingsContext, SyncClientContext
from prefect.exceptions import ObjectNotFound
from prefect.futures import PrefectFuture, PrefectFutureList, PrefectWrappedFuture
from prefect.logging.loggers import get_logger, task_run_logger
from prefect.states import exception_to_crashed_state
from prefect.task_runners import TaskRunner
from prefect.tasks import Task
from prefect.utilities.asyncutils import run_coro_as_sync
from prefect.utilities.collections import visit_collection
from prefect.utilities.engine import emit_task_run_state_change_event
from prefect.utilities.importtools import from_qualified_name, to_qualified_name
from prefect_dask.client import PrefectDaskClient

logger = get_logger(__name__)

P = ParamSpec("P")
T = TypeVar("T")
F = TypeVar("F", bound=PrefectFuture[Any])
R = TypeVar("R")


def _extract_error_for_reconciliation(
    dask_future: distributed.Future,
    timeout: float | None = None,
) -> BaseException | None:
    """Return the exception to reconcile if a completed Dask future errored."""
    if dask_future.cancelled() or dask_future.status != "error":
        return None
    if timeout is not None and timeout <= 0:
        state = getattr(dask_future, "_state", None)
        exc = getattr(state, "exception", None)
    else:
        try:
            exc = (
                dask_future.exception(timeout=timeout)
                if timeout is not None
                else dask_future.exception()
            )
        except Exception:
            state = getattr(dask_future, "_state", None)
            exc = getattr(state, "exception", None)
    if exc is None or isinstance(exc, distributed.CancelledError):
        return None
    return exc


def _synthesize_crashed_state(
    exc: BaseException,
    task_run_id: UUID,
    flow_run_id: UUID | None = None,
) -> State[Any]:
    """
    Build a Crashed state tied to a task run for safe flow-level aggregation.
    """
    # Avoid RunSyncEventLoopThread, which may be blocked on _done_event
    # or executor shutdown when an async flow waits synchronously.
    crashed_state = run_coro_as_sync(
        exception_to_crashed_state(exc), force_new_thread=True
    )
    state_details = (
        crashed_state.state_details.model_copy()
        if crashed_state.state_details is not None
        else StateDetails()
    )
    state_details.task_run_id = task_run_id
    if flow_run_id is not None and state_details.flow_run_id is None:
        state_details.flow_run_id = flow_run_id
    crashed_state.state_details = state_details
    return crashed_state


@contextmanager
def _reconciliation_sync_client() -> Iterator[SyncPrefectClient]:
    """Yield an active sync client, avoiding closing an outer caller's client."""
    client_ctx = SyncClientContext.get()
    if (
        client_ctx is not None
        and client_ctx.client is not None
        and not getattr(client_ctx.client, "_closed", False)
    ):
        yield client_ctx.client
        return
    with get_client(sync_client=True) as client:
        yield client


class _CrashReconciler:
    """
    Coordinates one-shot crash reconciliation for a submitted Dask future.
    """

    _OBJECT_NOT_FOUND_RETRY_DELAYS = (0.1, 0.2, 0.4, 0.8, 1.0, 1.5, 1.5, 1.5)
    _FINAL_STATE_SETTLE_DELAYS = (0.1, 0.2, 0.4)

    def __init__(
        self,
        task_run_id: UUID,
        dask_future: distributed.Future,
        future_ref: weakref.ref[PrefectDaskFuture[Any]],
        pending_reconcilers: dict[UUID, _CrashReconciler],
        task: Task[Any, Any],
        settings_context: SettingsContext | None,
        flow_run_context: FlowRunContext | None,
        runner_logger: Any,
        runner_ref: weakref.ref[DaskTaskRunner] | None = None,
        upstream_futures: tuple[distributed.Future, ...] = (),
    ) -> None:
        self.task_run_id = task_run_id
        self.flow_run_id: UUID | None = (
            flow_run_context.flow_run.id
            if flow_run_context is not None and flow_run_context.flow_run is not None
            else None
        )
        self.dask_future: distributed.Future | None = dask_future
        self.future_ref = future_ref
        self._pending_reconcilers = pending_reconcilers
        self.task: Task[Any, Any] | None = task
        self.settings_context = settings_context
        self.flow_run_context: FlowRunContext | None = (
            flow_run_context.model_copy(update={"parameters": None, "run_results": {}})
            if flow_run_context is not None
            else None
        )
        self.runner_logger = runner_logger
        self._runner_ref = runner_ref
        self._upstream_futures = upstream_futures
        self._lock = threading.Lock()
        self._claimed = False
        self._attempted = False
        self._pending_event_retry = False
        self._settled = False
        self._last_error: BaseException | None = None
        self._cancel_event = threading.Event()
        self._done_event = threading.Event()

    def _release_references(self) -> None:
        """Drop captured contexts and Dask handles once settled."""
        self.dask_future = None
        self.task = None
        self.settings_context = None
        self.flow_run_context = None
        self.runner_logger = None
        self._runner_ref = None
        self._upstream_futures = ()
        self._last_error = None

    def has_errored_upstream(self) -> bool:
        """Return True when any upstream Dask dependency failed or was cancelled."""
        return any(
            upstream.cancelled() or upstream.status == "error"
            for upstream in self._upstream_futures
        )

    def _release_unsubmitted_claim(self) -> None:
        """Reset an ownership claim if background submission fails."""
        with self._lock:
            if not self._cancel_event.is_set():
                self._claimed = False

    def cancel(self) -> None:
        """Mark reconciliation skipped when the task or runner is cancelled."""
        with self._lock:
            self._cancel_event.set()
            already_claimed = self._claimed
            self._claimed = True
            self._settled = True
        self._pending_reconcilers.pop(self.task_run_id, None)
        if not already_claimed:
            self._release_references()
        self._done_event.set()

    def claim(self) -> bool:
        """Claim ownership of reporting this crash; returns True once."""
        with self._lock:
            if self._claimed or self._settled or self._cancel_event.is_set():
                return False
            self._claimed = True
            self._done_event.clear()
            return True

    def retry_if_pending(self, grace_timeout: float = 0.0) -> bool:
        """Retry reconciliation once if deferred for retry and not yet settled."""
        with self._lock:
            if (
                not self._pending_event_retry
                or self._last_error is None
                or self._claimed
                or self._settled
                or self._cancel_event.is_set()
            ):
                return False
            self._claimed = True
            self._done_event.clear()
            exc = self._last_error
        self.reconcile(exc, grace_timeout=grace_timeout)
        return True

    def resolve(self, exc: BaseException, timeout: float | None = None) -> None:
        """
        Reconcile inline when unbounded, or queue off-thread within `timeout`.
        """
        if self._cancel_event.is_set() or self.has_errored_upstream():
            self.cancel()
            return

        if timeout is None:
            if self.claim():
                self.reconcile(exc)
            else:
                self._done_event.wait()
            return

        runner = self._runner_ref() if self._runner_ref is not None else None
        submitted = (
            runner._submit_reconciler(self, exc, allow_inline=False)
            if runner is not None
            else False
        )
        if submitted and timeout > 0:
            self._done_event.wait(timeout=timeout)

    def _read_task_run_with_grace(
        self,
        client: SyncPrefectClient,
        grace_timeout: float | None = None,
    ) -> Any:
        """
        Read a task run, briefly retrying 404s while initial events are ingested.
        """
        deadline = (
            time.monotonic() + grace_timeout if grace_timeout is not None else None
        )
        for delay in self._OBJECT_NOT_FOUND_RETRY_DELAYS:
            try:
                return client.read_task_run(task_run_id=self.task_run_id)
            except ObjectNotFound:
                wait_time = delay
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    wait_time = min(delay, remaining)
                if self._cancel_event.wait(wait_time):
                    return None
        try:
            return client.read_task_run(task_run_id=self.task_run_id)
        except ObjectNotFound:
            return None

    def _await_settled_task_run(
        self,
        client: SyncPrefectClient,
        delays: tuple[float, ...],
        deadline: float | None,
        task_run: Any,
    ) -> tuple[Any, bool]:
        """Re-read a non-final task run across `delays`, returning `(run, cancelled)`."""
        for delay in delays:
            wait_time = delay
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait_time = min(delay, remaining)
            if self._cancel_event.wait(wait_time):
                return None, True
            try:
                task_run = client.read_task_run(task_run_id=self.task_run_id)
            except ObjectNotFound:
                return None, False
            if task_run.state and task_run.state.is_final():
                return task_run, False
        return task_run, False

    def _find_terminal_task_run_event(
        self,
        client: SyncPrefectClient,
        since: Any = None,
    ) -> dict[str, Any] | None:
        """Best-effort lookup for a terminal task-run event still settling to DB."""
        raw_client = getattr(client, "_client", None)
        if raw_client is None:
            return None
        event_filter: dict[str, Any] = {
            "resource": {"id": [f"prefect.task-run.{self.task_run_id}"]},
        }
        if since is not None:
            event_filter["occurred"] = {"since": since.isoformat()}
        try:
            response = raw_client.post(
                "/events/filter",
                json={"filter": event_filter, "limit": 20},
            )
            if response.status_code >= 400:
                return None
            events = [
                event
                for event in response.json().get("events", [])
                if event.get("resource", {}).get("prefect.state-type")
                in {"COMPLETED", "FAILED", "CANCELLED", "CRASHED"}
            ]
            if not events:
                return None
            return max(events, key=lambda event: event.get("occurred") or "")
        except Exception:
            return None

    def _state_from_terminal_event(
        self,
        event: dict[str, Any],
    ) -> State[Any] | None:
        """Reconstruct a terminal State from a recorded task-run event payload."""
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return None
        validated_state = payload.get("validated_state")
        if not isinstance(validated_state, dict):
            return None
        state_data = dict(validated_state)
        if "id" in event:
            state_data["id"] = event["id"]
        if "occurred" in event:
            state_data["timestamp"] = event["occurred"]
        try:
            state = State.model_validate(state_data)
        except Exception:
            return None
        if not state.is_final():
            return None
        state.state_details.task_run_id = self.task_run_id
        if self.flow_run_id is not None and state.state_details.flow_run_id is None:
            state.state_details.flow_run_id = self.flow_run_id
        return state

    def _defer_for_retry(self) -> None:
        """Leave reconciliation retryable unless cancelled."""
        if not self._cancel_event.is_set():
            self._pending_event_retry = True

    def _propose_crashed_state(
        self,
        client: SyncPrefectClient,
        crashed_state: State[Any],
        exc: BaseException,
        grace_timeout: float | None = None,
    ) -> State[Any] | None:
        """
        Read the task run and propose Crashed unless a final state settles.
        """
        self._pending_event_retry = False
        task_run = self._read_task_run_with_grace(
            client=client, grace_timeout=grace_timeout
        )
        if task_run is None:
            self._defer_for_retry()
            return None

        if task_run.state and task_run.state.is_final():
            return task_run.state

        deadline = (
            time.monotonic() + grace_timeout if grace_timeout is not None else None
        )
        # Wait briefly and re-read so queued terminal events from a worker that
        # completed before dying flush before we write a newer Crashed timestamp.
        task_run, cancelled = self._await_settled_task_run(
            client=client,
            delays=self._FINAL_STATE_SETTLE_DELAYS,
            deadline=deadline,
            task_run=task_run,
        )
        if cancelled:
            return None
        if task_run is None:
            self._defer_for_retry()
            return None
        if task_run.state and task_run.state.is_final():
            return task_run.state

        since = task_run.state.timestamp if task_run.state else None
        if terminal_event := self._find_terminal_task_run_event(client, since=since):
            task_run, cancelled = self._await_settled_task_run(
                client=client,
                delays=self._OBJECT_NOT_FOUND_RETRY_DELAYS,
                deadline=deadline,
                task_run=task_run,
            )
            if cancelled:
                return None
            if task_run is None:
                self._defer_for_retry()
                return None
            if task_run.state and task_run.state.is_final():
                return task_run.state
            event_state = self._state_from_terminal_event(terminal_event)
            if event_state is not None:
                return event_state
            self._defer_for_retry()
            return None

        initial_state = task_run.state
        try:
            response = client.set_task_run_state(
                task_run_id=self.task_run_id,
                state=crashed_state,
                force=False,
            )
            while (
                not self._cancel_event.is_set()
                and response.status == SetStateStatus.WAIT
                and isinstance(response.details, StateWaitDetails)
            ):
                if self._cancel_event.wait(response.details.delay_seconds):
                    return None
                response = client.set_task_run_state(
                    task_run_id=self.task_run_id,
                    state=crashed_state,
                    force=False,
                )
        except ObjectNotFound:
            self._defer_for_retry()
            return None

        if response.status == SetStateStatus.ACCEPT:
            if response.state is not None:
                crashed_state.id = response.state.id
                crashed_state.timestamp = response.state.timestamp
                if response.state.state_details:
                    crashed_state.state_details = response.state.state_details

            task_run.state = crashed_state
            task_run.state_id = crashed_state.id
            task_run.state_type = crashed_state.type
            task_run.state_name = crashed_state.name
            if task_run.start_time and not task_run.end_time:
                task_run.end_time = crashed_state.timestamp

            emit_task_run_state_change_event(
                task_run=task_run,
                initial_state=initial_state,
                validated_state=crashed_state,
            )

            flow_run = self.flow_run_context.flow_run if self.flow_run_context else None
            flow = self.flow_run_context.flow if self.flow_run_context else None
            run_logger = task_run_logger(
                task_run=task_run,
                task=self.task,
                flow_run=flow_run,
                flow=flow,
            )
            run_logger.error(f"Crash detected! {crashed_state.message}")
            run_logger.debug("Crash details:", exc_info=exc)
            return crashed_state

        if response.state is not None:
            return response.state

        try:
            return client.read_task_run(task_run_id=self.task_run_id).state
        except ObjectNotFound:
            self._defer_for_retry()
            return None

    def reconcile(
        self,
        exc: BaseException,
        grace_timeout: float | None = None,
    ) -> None:
        """
        Record a Crashed state and event unless the task run is already final.
        """
        self._pending_event_retry = False
        self._attempted = True
        self._last_error = exc
        try:
            if self._cancel_event.is_set():
                return

            settings_cm = (
                self.settings_context.model_copy()
                if self.settings_context is not None
                else nullcontext()
            )
            flow_run_cm = (
                self.flow_run_context.model_copy()
                if self.flow_run_context is not None
                else nullcontext()
            )
            with settings_cm, flow_run_cm:
                crashed_state = _synthesize_crashed_state(
                    exc,
                    task_run_id=self.task_run_id,
                    flow_run_id=self.flow_run_id,
                )
                with _reconciliation_sync_client() as client:
                    resolved_state = self._propose_crashed_state(
                        client=client,
                        crashed_state=crashed_state,
                        exc=exc,
                        grace_timeout=grace_timeout,
                    )

                if (
                    resolved_state is not None
                    and (fut := self.future_ref()) is not None
                ):
                    with self._lock:
                        if fut._final_state is None or fut._final_state_is_provisional:
                            fut._final_state = resolved_state
                            fut._final_state_is_provisional = False
        except ObjectNotFound:
            self._defer_for_retry()
        except Exception:
            if self.runner_logger is not None:
                self.runner_logger.debug(
                    "Failed to report crash for task run %s",
                    self.task_run_id,
                    exc_info=True,
                )
        finally:
            with self._lock:
                retry_pending = (
                    self._pending_event_retry and not self._cancel_event.is_set()
                )
                if retry_pending:
                    self._claimed = False
                else:
                    self._settled = True
            if not retry_pending:
                self._pending_reconcilers.pop(self.task_run_id, None)
                self._release_references()
            self._done_event.set()


class PrefectDaskFuture(PrefectWrappedFuture[R, distributed.Future]):
    """
    A Prefect future that wraps a distributed.Future. This future is used
    when the task run is submitted to a DaskTaskRunner.
    """

    def __init__(
        self,
        task_run_id: UUID,
        wrapped_future: distributed.Future,
        _reconciler: _CrashReconciler | None = None,
        _flow_run_id: UUID | None = None,
    ) -> None:
        super().__init__(task_run_id=task_run_id, wrapped_future=wrapped_future)
        self._final_state: State[R] | None = None
        self._final_state_is_provisional = False
        self._reconciler = _reconciler
        self._flow_run_id = _flow_run_id

    def __getstate__(self) -> dict[str, Any]:
        """Drop the non-picklable crash reconciler when serializing."""
        state = self.__dict__.copy()
        state.pop("_reconciler", None)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore future state without a local crash reconciler."""
        self.__dict__.update(state)
        self._reconciler = None

    def _has_settled_final_state(self) -> bool:
        """Return True when `_final_state` is authoritative or reconciliation ended."""
        if self._final_state is None:
            return False
        if not self._final_state_is_provisional:
            return True
        return self._reconciler is None or self._reconciler._settled

    def _resolve_exception_state(
        self,
        exc: BaseException,
        timeout: float | None = None,
    ) -> None:
        """Reconcile crash state cleanly without deadlocking Dask callbacks."""
        reconciler = self._reconciler
        if reconciler is not None:
            reconciler.resolve(exc, timeout=timeout)
        if self._wrapped_future.cancelled() is True:
            return
        lock_cm = reconciler._lock if reconciler is not None else nullcontext()
        with lock_cm:
            if self._final_state is None:
                self._final_state = _synthesize_crashed_state(
                    exc,
                    task_run_id=self.task_run_id,
                    flow_run_id=self._flow_run_id,
                )
                self._final_state_is_provisional = True

    def _is_wrapped_future_errored(self) -> bool:
        """Return True when Dask marked the wrapped future as errored."""
        return (
            self._wrapped_future.done() is True
            and self._wrapped_future.cancelled() is not True
            and self._wrapped_future.status == "error"
        )

    @property
    def state(self) -> State:
        """The current state of the task run associated with this future."""
        if not self._has_settled_final_state() and self._is_wrapped_future_errored():
            exc = _extract_error_for_reconciliation(self._wrapped_future)
            if exc is not None:
                self._resolve_exception_state(exc)
        return super().state

    def wait(self, timeout: float | None = None) -> None:
        """Wait for the task run to complete."""
        if self._has_settled_final_state():
            return
        deadline = time.monotonic() + timeout if timeout is not None else None
        try:
            result = self._wrapped_future.result(timeout=timeout)
        except distributed.TimeoutError:
            if self._is_wrapped_future_errored():
                remaining = (
                    max(0.0, deadline - time.monotonic())
                    if deadline is not None
                    else None
                )
                exc = _extract_error_for_reconciliation(
                    self._wrapped_future, timeout=remaining
                )
                if exc is not None:
                    self._resolve_exception_state(
                        exc,
                        timeout=(
                            max(0.0, deadline - time.monotonic())
                            if deadline is not None
                            else None
                        ),
                    )
            return
        except distributed.CancelledError:
            return
        except Exception as exc:
            if self._is_wrapped_future_errored():
                remaining = (
                    max(0.0, deadline - time.monotonic())
                    if deadline is not None
                    else None
                )
                self._resolve_exception_state(exc, timeout=remaining)
            return
        if self._reconciler is not None:
            self._reconciler.cancel()
        if isinstance(result, State):
            self._final_state = result
            self._final_state_is_provisional = False

    def result(
        self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> R:
        """Get the result of the task run associated with this future."""
        if not self._has_settled_final_state():
            deadline = time.monotonic() + timeout if timeout is not None else None
            try:
                future_result = self._wrapped_future.result(timeout=timeout)
            except distributed.TimeoutError as exc:
                raise TimeoutError(
                    f"Task run {self.task_run_id} did not complete within {timeout} seconds"
                ) from exc
            except distributed.CancelledError:
                raise
            except Exception as exc:
                if not self._is_wrapped_future_errored():
                    raise
                remaining = (
                    max(0.0, deadline - time.monotonic())
                    if deadline is not None
                    else None
                )
                self._resolve_exception_state(exc, timeout=remaining)
                if self._final_state is None:
                    raise
                return self._final_state.result(
                    raise_on_failure=raise_on_failure, _sync=True
                )

            if self._reconciler is not None:
                self._reconciler.cancel()
            if isinstance(future_result, State):
                self._final_state = future_result
                self._final_state_is_provisional = False
            else:
                return future_result

        final_state = self._final_state
        if final_state is None:
            raise RuntimeError(
                f"Task run {self.task_run_id} finished without a resolved state"
            )
        return final_state.result(raise_on_failure=raise_on_failure, _sync=True)


class DaskTaskRunner(TaskRunner):
    """
    A parallel task_runner that submits tasks to the `dask.distributed` scheduler.
    By default a temporary `distributed.LocalCluster` is created (and
    subsequently torn down) within the `start()` contextmanager. To use a
    different cluster class (e.g.
    [`dask_kubernetes.KubeCluster`](https://kubernetes.dask.org/)), you can
    specify `cluster_class`/`cluster_kwargs`.

    Alternatively, if you already have a dask cluster running, you can provide
    the cluster object via the `cluster` kwarg or the address of the scheduler
    via the `address` kwarg.
    !!! warning "Multiprocessing safety"
        Note that, because the `DaskTaskRunner` uses multiprocessing, calls to flows
        in scripts must be guarded with `if __name__ == "__main__":` or warnings will
        be displayed.

    Args:
        cluster (distributed.deploy.Cluster, optional): Currently running dask cluster;
            if one is not provider (or specified via `address` kwarg), a temporary
            cluster will be created in `DaskTaskRunner.start()`. Defaults to `None`.
        address (string, optional): Address of a currently running dask
            scheduler. Defaults to `None`.
        cluster_class (string or callable, optional): The cluster class to use
            when creating a temporary dask cluster. Can be either the full
            class name (e.g. `"distributed.LocalCluster"`), or the class itself.
        cluster_kwargs (dict, optional): Additional kwargs to pass to the
            `cluster_class` when creating a temporary dask cluster.
        adapt_kwargs (dict, optional): Additional kwargs to pass to `cluster.adapt`
            when creating a temporary dask cluster. Note that adaptive scaling
            is only enabled if `adapt_kwargs` are provided.
        client_kwargs (dict, optional): Additional kwargs to use when creating a
            [`dask.distributed.Client`](https://distributed.dask.org/en/latest/api.html#client).
        performance_report_path (str, optional): Path where the Dask performance report
            will be saved. If not provided, no performance report will be generated.

    Examples:
        Using a temporary local dask cluster:
        ```python
        from prefect import flow
        from prefect_dask.task_runners import DaskTaskRunner

        @flow(task_runner=DaskTaskRunner)
        def my_flow():
            ...
        ```

        Using a temporary cluster running elsewhere. Any Dask cluster class should
        work, here we use [dask-cloudprovider](https://cloudprovider.dask.org):
        ```python
        DaskTaskRunner(
            cluster_class="dask_cloudprovider.FargateCluster",
            cluster_kwargs={
                "image": "prefecthq/prefect:latest",
                "n_workers": 5,
            },
        )
        ```

        Connecting to an existing dask cluster:
        ```python
        DaskTaskRunner(address="192.0.2.255:8786")
        ```
    """

    def __init__(
        self,
        cluster: Optional[distributed.deploy.cluster.Cluster] = None,
        address: Optional[str] = None,
        cluster_class: Union[
            str, Callable[[], distributed.deploy.cluster.Cluster], None
        ] = None,
        cluster_kwargs: Optional[dict[str, Any]] = None,
        adapt_kwargs: Optional[dict[str, Any]] = None,
        client_kwargs: Optional[dict[str, Any]] = None,
        performance_report_path: Optional[str] = None,
    ):
        # Validate settings and infer defaults
        resolved_cluster_class: distributed.deploy.cluster.Cluster | None = None
        if address:
            if cluster or cluster_class or cluster_kwargs or adapt_kwargs:
                raise ValueError(
                    "Cannot specify `address` and "
                    "`cluster`/`cluster_class`/`cluster_kwargs`/`adapt_kwargs`"
                )
        elif cluster:
            if cluster_class or cluster_kwargs:
                raise ValueError(
                    "Cannot specify `cluster` and `cluster_class`/`cluster_kwargs`"
                )
        else:
            if isinstance(cluster_class, str):
                resolved_cluster_class = from_qualified_name(cluster_class)
            elif isinstance(cluster_class, Callable):
                # Store the callable itself, don't instantiate here
                resolved_cluster_class = cluster_class
            else:
                resolved_cluster_class = cluster_class

        # Create a copies of incoming kwargs since we may mutate them
        cluster_kwargs = cluster_kwargs.copy() if cluster_kwargs else {}
        adapt_kwargs = adapt_kwargs.copy() if adapt_kwargs else {}
        client_kwargs = client_kwargs.copy() if client_kwargs else {}

        # Update kwargs defaults
        client_kwargs.setdefault("set_as_default", False)

        # The user cannot specify async/sync themselves
        if "asynchronous" in client_kwargs:
            raise ValueError(
                "`client_kwargs` cannot set `asynchronous`. "
                "This option is managed by Prefect."
            )
        if "asynchronous" in cluster_kwargs:
            raise ValueError(
                "`cluster_kwargs` cannot set `asynchronous`. "
                "This option is managed by Prefect."
            )

        # Store settings
        self.address: str | None = address
        self.cluster_class: (
            str | Callable[[], distributed.deploy.cluster.Cluster] | None
        ) = cluster_class

        self.resolved_cluster_class: distributed.deploy.cluster.Cluster | None = (
            resolved_cluster_class
        )
        self.cluster_kwargs: dict[str, Any] = cluster_kwargs
        self.adapt_kwargs: dict[str, Any] = adapt_kwargs
        self.client_kwargs: dict[str, Any] = client_kwargs
        self.performance_report_path: str | None = performance_report_path

        # Runtime attributes
        self._client: PrefectDaskClient | None = None
        self._cluster: distributed.deploy.cluster.Cluster | None = cluster
        self._cancel_all_called = False
        self._crash_executor: ThreadPoolExecutor | None = None
        self._pending_reconcilers: dict[UUID, _CrashReconciler] = {}

        self._exit_stack = ExitStack()

        super().__init__()

    def __eq__(self, other: object) -> bool:
        """
        Check if an instance has the same settings as this task runner.
        """
        if isinstance(other, DaskTaskRunner):
            return (
                self.address == other.address
                and self.cluster_class == other.cluster_class
                and self.cluster_kwargs == other.cluster_kwargs
                and self.adapt_kwargs == other.adapt_kwargs
                and self.client_kwargs == other.client_kwargs
            )
        else:
            return False

    @property
    def client(self) -> PrefectDaskClient:
        """
        Get the Dask client for the task runner.

        The client is created on first access. If a remote cluster is not
        provided, the client will attempt to create/connect to a local cluster.
        """
        if not self._client:
            in_dask = False
            try:
                client = distributed.get_client()
                if client.cluster is not None:
                    self._cluster = client.cluster
                elif client.scheduler is not None:
                    self.address = client.scheduler.address
                else:
                    raise RuntimeError("No global client found and no address provided")
                in_dask = True
            except ValueError:
                pass

            if self._cluster:
                self.logger.info(f"Connecting to existing Dask cluster {self._cluster}")
                self._connect_to = self._cluster
                if self.adapt_kwargs:
                    self._cluster.adapt(**self.adapt_kwargs)
            elif self.address:
                self.logger.info(
                    f"Connecting to an existing Dask cluster at {self.address}"
                )
                self._connect_to = self.address
            else:
                # Determine the cluster class to use
                if self.resolved_cluster_class:
                    # Use the resolved class if a string was provided
                    class_to_instantiate = self.resolved_cluster_class
                elif callable(self.cluster_class):
                    # Use the provided class object if it's callable
                    class_to_instantiate = self.cluster_class
                else:
                    # Default to LocalCluster only if no specific class was provided or resolved
                    class_to_instantiate = distributed.LocalCluster

                cluster_name = to_qualified_name(class_to_instantiate)
                self.logger.info(f"Creating a new Dask cluster with `{cluster_name}`")

                try:
                    self._connect_to = self._cluster = self._exit_stack.enter_context(
                        class_to_instantiate(**self.cluster_kwargs)
                    )
                except Exception:
                    self.logger.error(
                        f"Failed to create {cluster_name} cluster: ", exc_info=True
                    )
                    raise

                if self.adapt_kwargs:
                    # self._cluster should be non-None here after instantiation
                    if self._cluster:
                        maybe_coro = self._cluster.adapt(**self.adapt_kwargs)
                        if asyncio.iscoroutine(maybe_coro):
                            run_coro_as_sync(maybe_coro)
                    else:
                        # This case should ideally not happen if instantiation succeeded
                        self.logger.warning(
                            "Cluster object not found after instantiation, cannot apply adapt_kwargs."
                        )

            self._client = self._exit_stack.enter_context(
                PrefectDaskClient(self._connect_to, **self.client_kwargs)
            )

            if self.performance_report_path:
                # Register our client as current so that it's found by distributed.get_client()
                self._exit_stack.enter_context(
                    distributed.Client.as_current(self._client)
                )
                self._exit_stack.enter_context(
                    distributed.performance_report(self.performance_report_path)
                )

            if self._client.dashboard_link and not in_dask:
                self.logger.info(
                    f"The Dask dashboard is available at {self._client.dashboard_link}",
                )

        return self._client

    def duplicate(self):
        """
        Create a new instance of the task runner with the same settings.
        """
        return type(self)(
            address=self.address,
            cluster_class=self.cluster_class,
            cluster_kwargs=self.cluster_kwargs,
            adapt_kwargs=self.adapt_kwargs,
            client_kwargs=self.client_kwargs,
            performance_report_path=self.performance_report_path,
        )

    @overload
    def submit(
        self,
        task: "Task[P, Coroutine[Any, Any, R]]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectDaskFuture[R]] | None = None,
        dependencies: dict[str, Set[RunInput]] | None = None,
    ) -> PrefectDaskFuture[R]: ...

    @overload
    def submit(
        self,
        task: "Task[Any, R]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectDaskFuture[R]] | None = None,
        dependencies: dict[str, Set[RunInput]] | None = None,
    ) -> PrefectDaskFuture[R]: ...

    def submit(
        self,
        task: "Union[Task[P, R], Task[P, Coroutine[Any, Any, R]]]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectDaskFuture[R]] | None = None,
        dependencies: dict[str, Set[RunInput]] | None = None,
    ) -> PrefectDaskFuture[R]:
        if not self._started:
            raise RuntimeError(
                "The task runner must be started before submitting work."
            )

        # Convert both parameters and wait_for futures to Dask futures
        parameters = self._optimize_futures(parameters)
        wait_for = self._optimize_futures(wait_for) if wait_for else None
        upstream_futures = tuple(distributed.futures_of((parameters, wait_for)))

        future = self.client.submit(
            task,
            parameters=parameters,
            wait_for=wait_for,
            dependencies=dependencies,
            return_type="state",
        )
        flow_run_ctx = FlowRunContext.get()
        flow_run_id = (
            flow_run_ctx.flow_run.id
            if flow_run_ctx is not None and flow_run_ctx.flow_run is not None
            else None
        )
        prefect_future = PrefectDaskFuture[R](
            wrapped_future=future,
            task_run_id=future.task_run_id,
            _flow_run_id=flow_run_id,
        )
        reconciler = _CrashReconciler(
            task_run_id=future.task_run_id,
            dask_future=future,
            future_ref=weakref.ref(prefect_future),
            pending_reconcilers=self._pending_reconcilers,
            task=task,
            settings_context=SettingsContext.get(),
            flow_run_context=flow_run_ctx,
            runner_logger=self.logger,
            runner_ref=weakref.ref(self),
            upstream_futures=upstream_futures,
        )
        prefect_future._reconciler = reconciler
        self._pending_reconcilers[future.task_run_id] = reconciler

        future.add_done_callback(
            partial(self._on_dask_future_done, reconciler=reconciler)
        )
        return prefect_future

    @overload
    def map(
        self,
        task: "Task[P, Coroutine[Any, Any, R]]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
    ) -> PrefectFutureList[PrefectDaskFuture[R]]: ...

    @overload
    def map(
        self,
        task: "Task[P, R]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
    ) -> PrefectFutureList[PrefectDaskFuture[R]]: ...

    def map(
        self,
        task: "Task[P, R]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
    ):
        return super().map(task, parameters, wait_for)

    def _optimize_futures(self, expr: PrefectDaskFuture[Any] | Any) -> Any:
        def visit_fn(expr: Any) -> Any:
            if isinstance(expr, PrefectDaskFuture):
                return expr.wrapped_future
            # Fallback to return the expression unaltered
            return expr

        return visit_collection(expr, visit_fn=visit_fn, return_data=True)

    def _submit_reconciler(
        self,
        reconciler: _CrashReconciler,
        exc: BaseException,
        allow_inline: bool = True,
    ) -> bool:
        """Schedule crash reconciliation off Dask's callback thread when active."""
        executor = self._crash_executor
        if executor is not None:
            if not reconciler.claim():
                return True
            try:
                executor.submit(reconciler.reconcile, exc)
                return True
            except RuntimeError:
                if not allow_inline:
                    reconciler._release_unsubmitted_claim()
                    return False
                reconciler.reconcile(exc)
                return True
        if not allow_inline:
            return False
        if not reconciler.claim():
            return True
        reconciler.reconcile(exc)
        return True

    def _on_dask_future_done(
        self,
        dask_future: distributed.Future,
        reconciler: _CrashReconciler,
    ) -> None:
        """
        Offload failed Dask futures so Dask's callback thread never blocks on API calls.
        """
        if self._cancel_all_called:
            reconciler.cancel()
            return

        exc = _extract_error_for_reconciliation(dask_future)
        if exc is None or reconciler.has_errored_upstream():
            reconciler.cancel()
            return

        self._submit_reconciler(reconciler, exc)

    def _reconcile_pending_errors(self) -> None:
        """
        Submit crash reports for completed errored futures whose callbacks lag teardown.
        """
        if self._cancel_all_called:
            return
        for reconciler in list(self._pending_reconcilers.values()):
            with reconciler._lock:
                if (
                    reconciler._claimed
                    or reconciler._attempted
                    or reconciler._settled
                    or reconciler._cancel_event.is_set()
                ):
                    continue
            dask_future = reconciler.dask_future
            if dask_future is None or not dask_future.done():
                continue
            exc = _extract_error_for_reconciliation(dask_future)
            if exc is None or reconciler.has_errored_upstream():
                reconciler.cancel()
                continue
            self._submit_reconciler(reconciler, exc)

    def _shutdown_crash_executor(self) -> None:
        """Drain pending crash reports after Dask client and cluster teardown."""
        self._reconcile_pending_errors()
        executor = self._crash_executor
        if executor is not None:
            executor.shutdown(wait=True)
            # Catch any error queued on Dask's callback thread as shutdown started
            self._reconcile_pending_errors()
        self._crash_executor = None
        if not self._cancel_all_called:
            for reconciler in list(self._pending_reconcilers.values()):
                reconciler.retry_if_pending(grace_timeout=0.0)
        for reconciler in list(self._pending_reconcilers.values()):
            reconciler.cancel()
        self._pending_reconcilers.clear()

    def cancel_all(self) -> None:
        """Cancel Prefect tasks and close a cluster created by this runner."""
        if self._client is None or self._cancel_all_called:
            return
        self._cancel_all_called = True
        for reconciler in list(self._pending_reconcilers.values()):
            reconciler.cancel()

        self._client.cancel_all()
        try:
            self._exit_stack.pop_all().close()
        except Exception:
            self.logger.warning(
                "Failed to cleanly close Dask task runner during cancellation",
                exc_info=True,
            )

    def __enter__(self):
        """
        Start the task runner and create an exit stack to manage shutdown.
        """
        super().__enter__()
        self._exit_stack.__enter__()
        self._crash_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="prefect-dask-crash-reporter",
        )
        self._exit_stack.callback(self._shutdown_crash_executor)

        return self

    def __exit__(self, *args: Any) -> None:
        self._reconcile_pending_errors()
        self._exit_stack.__exit__(*args)
        super().__exit__(*args)

    def __getstate__(self) -> dict[str, Any]:
        """Drop unpicklable runtime crash tracking state when serializing."""
        state = self.__dict__.copy()
        state.pop("_crash_executor", None)
        state.pop("_pending_reconcilers", None)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore runner state with fresh runtime crash tracking attributes."""
        self.__dict__.update(state)
        self._crash_executor = None
        self._pending_reconcilers = {}
