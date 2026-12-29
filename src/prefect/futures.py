from __future__ import annotations

import abc
import asyncio
import concurrent.futures
import threading
import time
import uuid
import warnings
from collections import deque
from collections.abc import Generator, Iterator
from functools import partial
from typing import TYPE_CHECKING, Any, Callable, Generic

from typing_extensions import NamedTuple, Self, TypeVar

from prefect._flow_run_suspension import raise_if_flow_run_suspension_requested
from prefect._internal.concurrency.cancellation import CancelledError
from prefect._internal.waiters import FlowRunWaiter
from prefect.client.orchestration import get_client
from prefect.exceptions import ObjectNotFound
from prefect.logging.loggers import get_logger
from prefect.states import Pending, State
from prefect.task_runs import TaskRunWaiter
from prefect.utilities.annotations import quote
from prefect.utilities.asyncutils import run_coro_as_sync
from prefect.utilities.collections import StopVisiting, visit_collection
from prefect.utilities.timeout import timeout as timeout_context

F = TypeVar("F")
R = TypeVar("R")

if TYPE_CHECKING:
    import logging

logger: "logging.Logger" = get_logger(__name__)


class _WaitTimeoutError(TimeoutError):
    """Raised when Prefect's own waiting on futures times out.

    Distinguishes a timeout produced by Prefect from a `TimeoutError` raised by
    user code inside a task, which must be surfaced unchanged.
    """


class PrefectFuture(abc.ABC, Generic[R]):
    """
    Abstract base class for Prefect futures. A Prefect future is a handle to the
    asynchronous execution of a run. It provides methods to wait for the
    to complete and to retrieve the result of the run.
    """

    def __init__(self, task_run_id: uuid.UUID):
        warnings.warn(
            "The __init__ method of PrefectFuture is deprecated and will be removed in a future release. "
            "If you are subclassing PrefectFuture, please implement the __init__ method in your subclass or "
            "subclass PrefectTaskRunFuture instead.",
            DeprecationWarning,
        )
        self._task_run_id = task_run_id
        self._final_state: State[R] | None = None

    @property
    def task_run_id(self) -> uuid.UUID:
        """The ID of the task run associated with this future"""
        warnings.warn(
            "The task_run_id property of PrefectFuture is deprecated and will be removed in a future release. "
            "If you are subclassing PrefectFuture, please implement the task_run_id property in your subclass or "
            "subclass PrefectTaskRunFuture instead.",
            DeprecationWarning,
        )

        return self._task_run_id

    @property
    def state(self) -> State:
        """The current state of the task run associated with this future"""
        warnings.warn(
            "The state property of PrefectFuture is deprecated and will be removed in a future release. "
            "If you are subclassing PrefectFuture, please implement the state property in your subclass or "
            "subclass PrefectTaskRunFuture instead.",
            DeprecationWarning,
        )

        if self._final_state:
            return self._final_state
        client = get_client(sync_client=True)
        try:
            task_run = client.read_task_run(task_run_id=self.task_run_id)
        except ObjectNotFound:
            # We'll be optimistic and assume this task will eventually start
            # TODO: Consider using task run events to wait for the task to start
            return Pending()
        return task_run.state or Pending()

    @abc.abstractmethod
    def wait(self, timeout: float | None = None) -> None:
        ...
        """
        Wait for the task run to complete.

        If the task run has already completed, this method will return immediately.

        Args:
            timeout: The maximum number of seconds to wait for the task run to complete.
              If the task run has not completed after the timeout has elapsed, this method will return.
        """

    @abc.abstractmethod
    def result(
        self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> R:
        ...
        """
        Get the result of the task run associated with this future.

        If the task run has not completed, this method will wait for the task run to complete.

        Args:
            timeout: The maximum number of seconds to wait for the task run to complete.
            If the task run has not completed after the timeout has elapsed, this method will return.
            raise_on_failure: If `True`, an exception will be raised if the task run fails.

        Returns:
            The result of the task run.
        """

    @abc.abstractmethod
    def add_done_callback(self, fn: Callable[["PrefectFuture[R]"], None]) -> None:
        """
        Add a callback to be run when the future completes or is cancelled.

        Args:
            fn: A callable that will be called with this future as its only argument when the future completes or is cancelled.
        """
        ...


class PrefectTaskRunFuture(PrefectFuture[R]):
    """
    A Prefect future that represents the eventual execution of a task run.
    """

    def __init__(self, task_run_id: uuid.UUID):
        self._task_run_id = task_run_id
        self._final_state: State[R] | None = None

    @property
    def task_run_id(self) -> uuid.UUID:
        """The ID of the task run associated with this future"""
        return self._task_run_id

    @property
    def state(self) -> State:
        """The current state of the task run associated with this future"""
        if self._final_state:
            return self._final_state
        client = get_client(sync_client=True)
        try:
            task_run = client.read_task_run(task_run_id=self.task_run_id)
        except ObjectNotFound:
            # We'll be optimistic and assume this task will eventually start
            # TODO: Consider using task run events to wait for the task to start
            return Pending()
        return task_run.state or Pending()


class PrefectWrappedFuture(PrefectTaskRunFuture[R], abc.ABC, Generic[R, F]):
    """
    A Prefect future that wraps another future object.

    Type Parameters:
        R: The return type of the future
        F: The type of the wrapped future
    """

    def __init__(self, task_run_id: uuid.UUID, wrapped_future: F):
        self._wrapped_future: F = wrapped_future
        super().__init__(task_run_id)

    @property
    def wrapped_future(self) -> F:
        """The underlying future object wrapped by this Prefect future"""
        return self._wrapped_future

    def add_done_callback(self, fn: Callable[[PrefectFuture[R]], None]) -> None:
        """Add a callback to be executed when the future completes."""
        if not self._final_state:

            def call_with_self(future: F):
                """Call the callback with self as the argument, this is necessary to ensure we remove the future from the pending set"""
                fn(self)

            self._wrapped_future.add_done_callback(call_with_self)
            return
        fn(self)


class PrefectConcurrentFuture(PrefectWrappedFuture[R, concurrent.futures.Future[R]]):
    """
    A Prefect future that wraps a concurrent.futures.Future. This future is used
    when the task run is submitted to a ThreadPoolExecutor.
    """

    def __init__(
        self,
        task_run_id: uuid.UUID,
        wrapped_future: concurrent.futures.Future[R],
    ):
        super().__init__(task_run_id, wrapped_future)
        self._prefect_done_callbacks: list[Callable[[PrefectFuture[R]], None]] = []
        self._prefect_done_callbacks_lock = threading.Lock()
        self._prefect_done_event = threading.Event()

        # Register Prefect's internal completion notifier before any user callbacks
        # so wait()/as_completed() do not depend on callback chain ordering.
        self._wrapped_future.add_done_callback(self._notify_prefect_done_callbacks)

    @property
    def state(self) -> State:
        """The current state of the task run associated with this future"""
        # Futures returned by `wait(timeout=...)` and `as_completed()` are
        # done without having been waited on, so read the final state from
        # the wrapped future instead of the API, which may lag behind.
        wrapped_future = self._wrapped_future
        if (
            not self._final_state
            and wrapped_future.done()
            and not wrapped_future.cancelled()
            and wrapped_future.exception() is None
        ):
            result = wrapped_future.result()
            if isinstance(result, State):
                self._final_state = result
        return super().state

    def _add_prefect_done_callback(
        self, fn: Callable[[PrefectFuture[R]], None]
    ) -> None:
        with self._prefect_done_callbacks_lock:
            if self._prefect_done_event.is_set():
                call_immediately = True
            else:
                self._prefect_done_callbacks.append(fn)
                call_immediately = False

        if call_immediately:
            fn(self)

    def _remove_prefect_done_callback(
        self, fn: Callable[[PrefectFuture[R]], None]
    ) -> None:
        with self._prefect_done_callbacks_lock:
            if fn in self._prefect_done_callbacks:
                self._prefect_done_callbacks.remove(fn)

    def _notify_prefect_done_callbacks(
        self, future: concurrent.futures.Future[R]
    ) -> None:
        with self._prefect_done_callbacks_lock:
            self._prefect_done_event.set()
            callbacks = self._prefect_done_callbacks[:]
            self._prefect_done_callbacks.clear()

        for callback in callbacks:
            callback(self)

    def wait(self, timeout: float | None = None) -> None:
        try:
            result = self._wrapped_future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            raise_if_flow_run_suspension_requested()
            return
        if isinstance(result, State):
            self._final_state = result
        raise_if_flow_run_suspension_requested()

    def result(
        self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> R:
        if not self._final_state:
            try:
                future_result = self._wrapped_future.result(timeout=timeout)
            except concurrent.futures.TimeoutError as exc:
                raise_if_flow_run_suspension_requested()
                raise TimeoutError(
                    f"Task run {self.task_run_id} did not complete within {timeout} seconds"
                ) from exc

            if isinstance(future_result, State):
                self._final_state = future_result

            else:
                raise_if_flow_run_suspension_requested()
                return future_result

        raise_if_flow_run_suspension_requested()
        _result = self._final_state.result(
            raise_on_failure=raise_on_failure, _sync=True
        )
        return _result


class PrefectDistributedFuture(PrefectTaskRunFuture[R]):
    """
    Represents the result of a computation happening anywhere.

    This class is typically used to interact with the result of a task run
    scheduled to run in a Prefect task worker but can be used to interact with
    any task run scheduled in Prefect's API.
    """

    done_callbacks: list[Callable[[PrefectFuture[R]], None]] = []
    waiter = None

    def wait(self, timeout: float | None = None) -> None:
        return run_coro_as_sync(self.wait_async(timeout=timeout))

    async def wait_async(self, timeout: float | None = None) -> None:
        if self._final_state:
            logger.debug(
                "Final state already set for %s. Returning...", self.task_run_id
            )
            raise_if_flow_run_suspension_requested()
            return

        # Ask for the instance of TaskRunWaiter _now_ so that it's already running and
        # can catch the completion event if it happens before we start listening for it.
        TaskRunWaiter.instance()

        # Read task run to see if it is still running
        async with get_client() as client:
            task_run = await client.read_task_run(task_run_id=self._task_run_id)
            if task_run.state is None:
                raise RuntimeError(
                    f"Task run {self.task_run_id} has no state which means it hasn't started yet."
                )
            if task_run.state.is_final():
                logger.debug(
                    "Task run %s already finished. Returning...",
                    self.task_run_id,
                )
                self._final_state = task_run.state
                raise_if_flow_run_suspension_requested()
                return

            # If still running, wait for a completed event from the server
            logger.debug(
                "Waiting for completed event for task run %s...",
                self.task_run_id,
            )
            state_from_event = await TaskRunWaiter.wait_for_task_run(
                self._task_run_id, timeout=timeout
            )

            if state_from_event:
                # We got the final state directly from the event
                self._final_state = state_from_event
                logger.debug(
                    "Task run %s completed with state from event: %s",
                    self.task_run_id,
                    state_from_event.type,
                )
            raise_if_flow_run_suspension_requested()
            return

    def result(
        self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> R:
        return run_coro_as_sync(
            self.result_async(timeout=timeout, raise_on_failure=raise_on_failure)
        )

    async def result_async(
        self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> R:
        if not self._final_state:
            await self.wait_async(timeout=timeout)
            if not self._final_state:
                # If still no final state after wait, try reading it once more.
                # This should rarely happen since wait_async() now gets state from events.
                async with get_client() as client:
                    task_run = await client.read_task_run(task_run_id=self._task_run_id)
                    if task_run.state and task_run.state.is_final():
                        self._final_state = task_run.state
                    else:
                        raise_if_flow_run_suspension_requested()
                        raise TimeoutError(
                            f"Task run {self.task_run_id} did not complete within {timeout} seconds"
                        )

        raise_if_flow_run_suspension_requested()
        return await self._final_state.aresult(raise_on_failure=raise_on_failure)

    def add_done_callback(self, fn: Callable[[PrefectFuture[R]], None]) -> None:
        if self._final_state:
            fn(self)
            return
        TaskRunWaiter.instance()
        with get_client(sync_client=True) as client:
            task_run = client.read_task_run(task_run_id=self._task_run_id)
            if task_run.state.is_final():
                self._final_state = task_run.state
                fn(self)
                return
            TaskRunWaiter.add_done_callback(self._task_run_id, partial(fn, self))

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, PrefectDistributedFuture):
            return False
        return self.task_run_id == other.task_run_id

    def __hash__(self) -> int:
        return hash(self.task_run_id)


class PrefectFlowRunFuture(PrefectFuture[R]):
    """
    A Prefect future that represents the eventual execution of a flow run.
    """

    def __init__(self, flow_run_id: uuid.UUID):
        self._flow_run_id = flow_run_id
        self._final_state: State[R] | None = None

    @property
    def flow_run_id(self) -> uuid.UUID:
        """The ID of the flow run associated with this future"""
        return self._flow_run_id

    @property
    def state(self) -> State:
        """The current state of the flow run associated with this future"""
        if self._final_state:
            return self._final_state
        client = get_client(sync_client=True)
        state = Pending()
        try:
            flow_run = client.read_flow_run(flow_run_id=self.flow_run_id)
            if flow_run.state:
                state = flow_run.state
        except ObjectNotFound:
            # We'll be optimistic and assume this flow run will eventually start
            pass
        return state

    def wait(self, timeout: float | None = None) -> None:
        return run_coro_as_sync(self.wait_async(timeout=timeout))

    async def wait_async(self, timeout: float | None = None) -> None:
        if self._final_state:
            logger.debug(
                "Final state already set for %s. Returning...", self.flow_run_id
            )
            raise_if_flow_run_suspension_requested()
            return

        # Ask for the instance of FlowRunWaiter _now_ so that it's already running and
        # can catch the completion event if it happens before we start listening for it.
        FlowRunWaiter.instance()

        # Read task run to see if it is still running
        async with get_client() as client:
            flow_run = await client.read_flow_run(flow_run_id=self._flow_run_id)
            if flow_run.state is None:
                raise RuntimeError(
                    f"Flow run {self.flow_run_id} has no state which means it hasn't started yet."
                )
            if flow_run.state and flow_run.state.is_final():
                logger.debug(
                    "Flow run %s already finished. Returning...",
                    self.flow_run_id,
                )
                self._final_state = flow_run.state
                raise_if_flow_run_suspension_requested()
                return

            # If still running, wait for a completed event from the server
            logger.debug(
                "Waiting for completed event for flow run %s...",
                self.flow_run_id,
            )
            start_time = time.monotonic()
            await FlowRunWaiter.wait_for_flow_run(self._flow_run_id, timeout=timeout)

            # Poll for the final state in case the event was missed due to race
            # conditions or connection issues with the event subscriber
            while True:
                flow_run = await client.read_flow_run(flow_run_id=self._flow_run_id)
                if flow_run.state and flow_run.state.is_final():
                    self._final_state = flow_run.state
                    raise_if_flow_run_suspension_requested()
                    return
                # Check if timeout has been exceeded
                if timeout is not None:
                    elapsed = time.monotonic() - start_time
                    if elapsed >= timeout:
                        raise_if_flow_run_suspension_requested()
                        return
                # Brief sleep before polling again to avoid hammering the API
                await asyncio.sleep(0.1)

    def result(
        self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> R:
        return run_coro_as_sync(
            self.aresult(timeout=timeout, raise_on_failure=raise_on_failure)
        )

    async def aresult(
        self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> R:
        if not self._final_state:
            await self.wait_async(timeout=timeout)
            if not self._final_state:
                raise_if_flow_run_suspension_requested()
                raise TimeoutError(
                    f"Flow run {self.flow_run_id} did not complete within {timeout} seconds"
                )

        raise_if_flow_run_suspension_requested()
        return await self._final_state.aresult(raise_on_failure=raise_on_failure)

    def add_done_callback(self, fn: Callable[[PrefectFuture[R]], None]) -> None:
        if self._final_state:
            fn(self)
            return
        FlowRunWaiter.instance()
        with get_client(sync_client=True) as client:
            flow_run = client.read_flow_run(flow_run_id=self._flow_run_id)
            if flow_run.state and flow_run.state.is_final():
                self._final_state = flow_run.state
                fn(self)
                return
            FlowRunWaiter.add_done_callback(self._flow_run_id, partial(fn, self))

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, PrefectFlowRunFuture):
            return False
        return self.flow_run_id == other.flow_run_id

    def __hash__(self) -> int:
        return hash(self.flow_run_id)


class PrefectFutureList(list[PrefectFuture[R]], Iterator[PrefectFuture[R]]):
    """
    A list of Prefect futures.

    This class provides methods to wait for all futures
    in the list to complete and to retrieve the results of all task runs.
    """

    def wait(self, timeout: float | None = None) -> None:
        """
        Wait for all futures in the list to complete.

        Args:
            timeout: The maximum number of seconds to wait for all futures to
                complete. This method will not raise if the timeout is reached.
        """
        wait(self, timeout=timeout)

    def result(
        self: Self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> list[R]:
        """
        Get the results of all task runs associated with the futures in the list.

        Uses `as_completed` internally so that failures are raised as soon as
        they occur rather than waiting for earlier, still-running futures to
        finish first.

        Args:
            timeout: The maximum number of seconds to wait for all futures to
                complete.
            raise_on_failure: If `True`, an exception will be raised if any task run fails.

        Returns:
            A list of results of the task runs, in the same order as the
            futures in the list.

        Raises:
            TimeoutError: If the timeout is reached before all futures complete.
        """
        # Build a mapping from each unique future to every index it occupies
        # so that we can handle duplicates and preserve ordering.
        if timeout is not None and timeout < 0:
            raise ValueError(f"'timeout' must be a non-negative number, got {timeout}")
        future_to_indices: dict[PrefectFuture[R], list[int]] = {}
        for idx, future in enumerate(self):
            future_to_indices.setdefault(future, []).append(idx)

        results: list[R] = [None] * len(self)  # type: ignore[list-item]
        timeout_message = (
            f"Timed out waiting for all futures to complete within {timeout} seconds"
        )
        deadline = time.monotonic() + timeout if timeout else None

        try:
            # `as_completed` de-duplicates internally; each unique future is
            # yielded exactly once, in completion order. Its timeout scope stays
            # entered while the loop body runs, so slow result retrieval (e.g.
            # large data deserialization) is bounded by the caller's timeout too.
            for future in as_completed(list(self), timeout=timeout):
                result = future.result(raise_on_failure=raise_on_failure)
                for i in future_to_indices[future]:
                    results[i] = result
                # Retrieval can overrun the deadline without cancellation
                # arriving, e.g. on Windows where no sync cancel scope arms.
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError(timeout_message)
        # A `TimeoutError` from inside a task is not a `_WaitTimeoutError` and
        # propagates unchanged.
        except _WaitTimeoutError as exc:
            raise TimeoutError(timeout_message) from exc
        except CancelledError as exc:
            # Cancel scopes deliver cancellation to the frame the supervised
            # thread is currently in. While `as_completed` is suspended at its
            # `yield`, that frame is this one, so its `timeout_context` never
            # sees the error and cannot convert it. Only claim the cancellation
            # if our own deadline has passed; otherwise it belongs to an
            # enclosing scope, such as a flow run timeout.
            if deadline is None or time.monotonic() < deadline:
                raise
            raise TimeoutError(timeout_message) from exc

        return results


def _register_prefect_done_callback(
    future: PrefectFuture[R], callback: Callable[[PrefectFuture[R]], None]
) -> None:
    add_prefect_done_callback = getattr(future, "_add_prefect_done_callback", None)
    if add_prefect_done_callback is not None:
        add_prefect_done_callback(callback)
        return

    future.add_done_callback(callback)


def _unregister_prefect_done_callback(
    future: PrefectFuture[R], callback: Callable[[PrefectFuture[R]], None]
) -> None:
    remove_prefect_done_callback = getattr(
        future, "_remove_prefect_done_callback", None
    )
    if remove_prefect_done_callback is not None:
        remove_prefect_done_callback(callback)


def as_completed(
    futures: list[PrefectFuture[R]], timeout: float | None = None
) -> Generator[PrefectFuture[R], None]:
    if timeout is not None and timeout < 0:
        raise ValueError(f"'timeout' must be a non-negative number, got {timeout}")
    unique_futures: set[PrefectFuture[R]] = set(futures)
    total_futures = len(unique_futures)
    pending = unique_futures
    deadline: float | None = None
    registered_callback: Callable[[PrefectFuture[R]], None] | None = None
    try:
        with timeout_context(timeout or None, timeout_exc_type=_WaitTimeoutError):
            done = {f for f in unique_futures if f._final_state}  # type: ignore[privateUsage]
            pending = unique_futures - done
            yield from done

            finished_event = threading.Event()
            finished_lock = threading.Lock()
            finished_futures: list[PrefectFuture[R]] = []

            def add_to_done(future: PrefectFuture[R]):
                with finished_lock:
                    finished_futures.append(future)
                    finished_event.set()

            registered_callback = add_to_done
            for future in pending:
                _register_prefect_done_callback(future, add_to_done)

            deadline = time.monotonic() + timeout if timeout is not None else None

            while pending:
                if timeout is None:
                    finished_event.wait()
                else:
                    assert deadline is not None
                    remaining = deadline - time.monotonic()
                    if not finished_event.wait(timeout=max(remaining, 0.0)):
                        raise _WaitTimeoutError

                with finished_lock:
                    done = finished_futures
                    finished_futures = []
                    finished_event.clear()

                for future in done:
                    pending.remove(future)
                    yield future

    except _WaitTimeoutError:
        raise _WaitTimeoutError(
            "%d (of %d) futures unfinished" % (len(pending), total_futures)
        )
    finally:
        if registered_callback is not None:
            for future in pending:
                _unregister_prefect_done_callback(future, registered_callback)


class DoneAndNotDoneFutures(NamedTuple, Generic[R]):
    """A named 2-tuple of sets.

    multiple inheritance supported in 3.11+, use typing_extensions.NamedTuple
    """

    done: set[PrefectFuture[R]]
    not_done: set[PrefectFuture[R]]


def wait(
    futures: list[PrefectFuture[R]], timeout: float | None = None
) -> DoneAndNotDoneFutures[R]:
    """
    Wait for the futures in the given sequence to complete.

    Args:
        futures: The sequence of Futures to wait upon.
        timeout: The maximum number of seconds to wait. If None, then there
            is no limit on the wait time.

    Returns:
        A named 2-tuple of sets. The first set, named 'done', contains the
        futures that completed (is finished or cancelled) before the wait
        completed. The second set, named 'not_done', contains uncompleted
        futures. Duplicate futures given to *futures* are removed and will be
        returned only once.

    Examples:
        ```python
        @task
        def sleep_task(seconds):
            sleep(seconds)
            return 42

        @flow
        def flow():
            futures = random_task.map(range(10))
            done, not_done = wait(futures, timeout=5)
            print(f"Done: {len(done)}")
            print(f"Not Done: {len(not_done)}")
        ```
    """
    if timeout is not None and timeout < 0:
        raise ValueError(f"'timeout' must be a non-negative number, got {timeout}")
    _futures = set(futures)
    done = {f for f in _futures if f._final_state}
    not_done = _futures - done
    if len(done) == len(_futures):
        raise_if_flow_run_suspension_requested()
        return DoneAndNotDoneFutures(done, not_done)

    # If no timeout, wait for all futures sequentially
    if timeout is None:
        for future in not_done.copy():
            future.wait()
            done.add(future)
            not_done.remove(future)
        raise_if_flow_run_suspension_requested()
        return DoneAndNotDoneFutures(done, not_done)

    # With timeout, monitor all futures concurrently
    registered_callback: Callable[[PrefectFuture[R]], None] | None = None
    finished_event = threading.Event()
    finished_lock = threading.Lock()
    finished_futures: deque[PrefectFuture[R]] = deque()

    def mark_done(future: PrefectFuture[R]) -> None:
        with finished_lock:
            finished_futures.append(future)
            finished_event.set()

    def drain_finished() -> None:
        while True:
            with finished_lock:
                if not finished_futures:
                    finished_event.clear()
                    return
                future = finished_futures[0]

            if future in not_done:
                done.add(future)
                not_done.discard(future)

            with finished_lock:
                finished_futures.popleft()

    try:
        with timeout_context(timeout or None, timeout_exc_type=_WaitTimeoutError):
            deadline = time.monotonic() + timeout

            # Add callbacks to all pending futures
            registered_callback = mark_done
            for future in not_done:
                _register_prefect_done_callback(future, mark_done)

            drain_finished()

            # Wait for futures to complete within timeout
            while not_done:
                # Calculate remaining time until deadline
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break

                # Wait for at least one future to complete, with timeout to respect deadline
                # The timeout parameter ensures we don't block indefinitely even if
                # WatcherThreadCancelScope is used (which can't interrupt blocking calls)
                finished_event.wait(timeout=remaining)
                drain_finished()
    except _WaitTimeoutError:
        logger.debug("Timed out waiting for all futures to complete.")
    finally:
        if registered_callback is not None:
            for future in not_done:
                _unregister_prefect_done_callback(future, registered_callback)

    drain_finished()
    raise_if_flow_run_suspension_requested()
    return DoneAndNotDoneFutures(done, not_done)


def resolve_futures_to_states(
    expr: PrefectFuture[R] | Any,
) -> PrefectFuture[R] | Any:
    """
    Given a Python built-in collection, recursively find `PrefectFutures` and build a
    new collection with the same structure with futures resolved to their final states.
    Resolving futures to their final states may wait for execution to complete.

    Unsupported object types will be returned without modification.
    """

    def _resolve_state(future: PrefectFuture[R]):
        future.wait()
        return future.state

    return _resolve_futures(
        expr,
        resolve_fn=_resolve_state,
    )


def resolve_futures_to_results(
    expr: PrefectFuture[R] | Any,
) -> Any:
    """
    Given a Python built-in collection, recursively find `PrefectFutures` and build a
    new collection with the same structure with futures resolved to their final results.
    Resolving futures to their final result may wait for execution to complete.

    Unsupported object types will be returned without modification.
    """

    def _resolve_result(future: PrefectFuture[R]) -> Any:
        future.wait()
        if future.state.is_completed():
            return future.result()
        else:
            raise Exception("At least one result did not complete successfully")

    return _resolve_futures(expr, resolve_fn=_resolve_result)


def _resolve_futures(
    expr: PrefectFuture[R] | Any,
    resolve_fn: Callable[[PrefectFuture[R]], Any],
) -> Any:
    """Helper function to resolve PrefectFutures in a collection."""
    futures: set[PrefectFuture[R]] = set()

    visit_collection(
        expr,
        visit_fn=partial(_collect_futures, futures),
        return_data=False,
        context={},
    )

    # If no futures were found, return the original expression
    if not futures:
        return expr

    # Resolve each future using the provided resolve function
    resolved_values = {future: resolve_fn(future) for future in futures}

    def replace_futures(expr: Any, context: Any) -> Any:
        # Expressions inside quotes should not be modified
        if isinstance(context.get("annotation"), quote):
            raise StopVisiting()

        if isinstance(expr, PrefectFuture):
            return resolved_values[expr]
        else:
            return expr

    result = visit_collection(
        expr,
        visit_fn=replace_futures,
        return_data=True,
        context={},
    )

    # visit_collection preserves collection subclass types, so a
    # PrefectFutureList will still be a PrefectFutureList after its
    # PrefectFuture elements are replaced with resolved values.  Downcast
    # to a plain list so callers don't receive a PrefectFutureList whose
    # methods (result, wait) assume the elements are PrefectFuture objects.
    if isinstance(result, PrefectFutureList):
        result = list(result)

    return result


def _collect_futures(
    futures: set[PrefectFuture[R]], expr: Any | PrefectFuture[R], context: Any
) -> Any | PrefectFuture[R]:
    # Expressions inside quotes should not be traversed
    if isinstance(context.get("annotation"), quote):
        raise StopVisiting()

    if isinstance(expr, PrefectFuture):
        futures.add(expr)

    return expr
