import asyncio
import sys
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, List, Optional

import pytest

from prefect import flow, task
from prefect._internal.concurrency.cancellation import CancelledError
from prefect.client.orchestration import PrefectClient
from prefect.context import FlowRunContext
from prefect.exceptions import MissingResult, Pause
from prefect.flow_engine import run_flow_async, run_flow_sync
from prefect.futures import (
    PrefectConcurrentFuture,
    PrefectDistributedFuture,
    PrefectFlowRunFuture,
    PrefectFuture,
    PrefectFutureList,
    PrefectWrappedFuture,
    _WaitTimeoutError,
    as_completed,
    resolve_futures_to_results,
    resolve_futures_to_states,
    wait,
)
from prefect.server.events.pipeline import EventsPipeline
from prefect.states import Completed, Failed, Suspended
from prefect.task_engine import run_task_async, run_task_sync
from prefect.task_runners import ThreadPoolTaskRunner
from prefect.utilities.timeout import timeout as timeout_context


class MockFuture(PrefectWrappedFuture[Any, Future[Any]]):
    def __init__(self, data: Any = 42):
        super().__init__(uuid.uuid4(), Future())
        self._final_state = Completed(data=data)

    def wait(self, timeout: Optional[float] = None) -> None:
        pass

    def result(
        self,
        timeout: Optional[float] = None,
        raise_on_failure: bool = True,
    ) -> Any:
        return self._final_state.result()


def mark_flow_run_suspension_requested() -> None:
    flow_run_context = FlowRunContext.get()
    assert flow_run_context
    flow_run_context.flow_run_suspension_request.mark_requested(Suspended())


class TestUtilityFunctions:
    def test_wait(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        futures = wait(mock_futures)
        assert futures.not_done == set()

        for future in mock_futures:
            assert future.state.is_completed()

    def test_wait_with_negative_timeout_raises_value_error(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        with pytest.raises(ValueError, match="'timeout' must be a non-negative number"):
            wait(mock_futures, timeout=-1)

    def test_as_completed_with_negative_timeout_raises_value_error(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        with pytest.raises(ValueError, match="'timeout' must be a non-negative number"):
            list(as_completed(mock_futures, timeout=-1))

    @pytest.mark.timeout(method="thread")
    def test_wait_with_timeout(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        hanging_future = Future()
        mock_futures.append(PrefectConcurrentFuture(uuid.uuid4(), hanging_future))
        futures = wait(mock_futures, timeout=0.01)
        assert futures.not_done == {mock_futures[-1]}

    @pytest.mark.timeout(method="thread")
    def test_wait_with_timeout_checks_flow_run_suspension(self):
        @flow
        def suspendable_flow():
            hanging_future = Future()
            future = PrefectConcurrentFuture(uuid.uuid4(), hanging_future)
            mark_flow_run_suspension_requested()

            wait([future], timeout=0.01)

        with pytest.raises(Pause):
            suspendable_flow()

    def test_wait_monitors_all_futures_concurrently_with_timeout(self):
        """Test that wait() with timeout monitors all futures concurrently, not sequentially."""
        # Create a slow future first, then fast ones
        # If wait() is sequential, it will timeout on the slow one and miss the fast ones
        futures = []

        # Slow future that won't complete within timeout
        slow_future = Future()
        futures.append(PrefectConcurrentFuture(uuid.uuid4(), slow_future))

        # Fast futures that complete quickly
        for i in range(1, 4):
            future = Future()
            wrapped = PrefectConcurrentFuture(uuid.uuid4(), future)
            futures.append(wrapped)

            # Complete after short delay
            def complete_after(f, delay, result):
                time.sleep(delay * 0.01)
                f.set_result(Completed(data=result))

            thread = threading.Thread(target=complete_after, args=(future, i, i))
            thread.daemon = True
            thread.start()

        # Wait with timeout that allows fast futures to complete
        done, not_done = wait(futures, timeout=1.0)

        # Should have captured all 3 fast futures
        assert len(done) == 3
        assert len(not_done) == 1  # Just the slow future

        # Verify we got the right futures via the wrapped future to avoid
        # run_coro_as_sync deadlocks under xdist parallel execution
        done_results = sorted([f.wrapped_future.result().data for f in done])
        assert done_results == [1, 2, 3]

    def test_as_completed(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        for future in as_completed(mock_futures):
            assert future.state.is_completed()

    @pytest.mark.timeout(method="thread")
    def test_as_completed_with_timeout(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        hanging_future = Future()
        mock_futures.append(PrefectConcurrentFuture(uuid.uuid4(), hanging_future))

        with pytest.raises(TimeoutError) as exc_info:
            for future in as_completed(mock_futures, timeout=0.01):
                assert future.state.is_completed()

        assert (
            exc_info.value.args[0] == f"1 (of {len(mock_futures)}) futures unfinished"
        )

    @pytest.mark.timeout(method="thread")
    def test_as_completed_with_timeout_from_worker_thread(self):
        """
        Regression test: as_completed must respect `timeout` when consumed from a
        real worker thread (where Prefect's watcher-thread cancellation cannot
        interrupt a blocking `Event.wait()`).
        """
        hanging_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), hanging_future)

        caught: list[BaseException] = []

        def consume_as_completed():
            try:
                for _ in as_completed([future], timeout=0.05):
                    pass
            except BaseException as exc:
                caught.append(exc)

        # Daemonized so a thread blocked on the broken implementation cannot hold up
        # interpreter exit and take the whole test session down with it.
        worker = threading.Thread(target=consume_as_completed, daemon=True)
        worker.start()
        worker.join(timeout=30.0)

        if worker.is_alive():
            hanging_future.set_result(Completed(data=None))
            worker.join(timeout=30.0)
            assert not worker.is_alive(), "Worker thread did not exit"
            pytest.fail("as_completed did not time out in worker thread")

        assert len(caught) == 1
        assert isinstance(caught[0], TimeoutError)
        assert caught[0].args[0] == "1 (of 1) futures unfinished"

    @pytest.mark.timeout(method="thread")
    def test_as_completed_with_zero_timeout_yields_completed_future(self):
        """
        A zero timeout is a non-blocking poll: futures whose wrapped future has
        already completed (but whose `_final_state` has not yet been populated)
        must still be yielded before the timeout is enforced.
        """
        completed_future = Future()
        completed_future.set_result(Completed(data=42))
        future = PrefectConcurrentFuture(uuid.uuid4(), completed_future)

        results = [f.result() for f in as_completed([future], timeout=0)]
        assert results == [42]

    @pytest.mark.usefixtures("use_hosted_api_server")
    def test_as_completed_yields_correct_order(self):
        @task
        def my_test_task(seconds):
            time.sleep(seconds)
            return seconds

        with ThreadPoolTaskRunner() as runner:
            futures = []
            timings = [1, 5, 10]

            for i in reversed(timings):
                parameters = {"seconds": i}
                future = runner.submit(my_test_task, parameters)
                future.parameters = parameters
                futures.append(future)
            results = []

            for future in as_completed(futures):
                results.append(future.result())
            assert results == timings

    def test_as_completed_timeout(self):
        @task
        def my_test_task(seconds):
            time.sleep(seconds)
            return seconds

        with ThreadPoolTaskRunner() as runner:
            futures = []
            timings = [1, 5, 10]

            for i in reversed(timings):
                parameters = {"seconds": i}
                future = runner.submit(my_test_task, parameters)
                future.parameters = parameters
                futures.append(future)
            results = []
            with pytest.raises(TimeoutError) as exc_info:
                for future in as_completed(futures, timeout=5):
                    results.append(future.result())
            assert exc_info.value.args[0] == f"2 (of {len(timings)}) futures unfinished"

    @pytest.mark.timeout(method="thread")
    def test_wait_uses_private_completion_callback_for_prefect_concurrent_future(self):
        wrapped_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
        callback_errors: list[BaseException] = []

        def raising_callback(_future: PrefectFuture[Any]):
            raise KeyboardInterrupt("boom")

        future.add_done_callback(raising_callback)

        def resolve_future():
            try:
                wrapped_future.set_result(Completed(data=42))
            except BaseException as exc:
                callback_errors.append(exc)

        thread = threading.Thread(target=resolve_future)
        thread.start()
        done, not_done = wait([future], timeout=0.5)
        thread.join()

        assert done == {future}
        assert not not_done
        assert future.result() == 42
        assert len(callback_errors) == 1
        assert isinstance(callback_errors[0], KeyboardInterrupt)

    @pytest.mark.timeout(method="thread")
    def test_as_completed_uses_private_completion_callback_for_prefect_concurrent_future(
        self,
    ):
        wrapped_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
        callback_errors: list[BaseException] = []

        def raising_callback(_future: PrefectFuture[Any]):
            raise KeyboardInterrupt("boom")

        future.add_done_callback(raising_callback)

        def resolve_future():
            try:
                wrapped_future.set_result(Completed(data=42))
            except BaseException as exc:
                callback_errors.append(exc)

        thread = threading.Thread(target=resolve_future)
        thread.start()
        results = [
            done_future.result() for done_future in as_completed([future], timeout=0.5)
        ]
        thread.join()

        assert results == [42]
        assert len(callback_errors) == 1
        assert isinstance(callback_errors[0], KeyboardInterrupt)

    @pytest.mark.timeout(method="thread")
    def test_wait_with_timeout_records_final_state_of_done_futures(self):
        completed_future = Future()
        failed_future = Future()
        futures = [
            PrefectConcurrentFuture(uuid.uuid4(), completed_future),
            PrefectConcurrentFuture(uuid.uuid4(), failed_future),
        ]

        def resolve_futures():
            completed_future.set_result(Completed(data=1))
            failed_future.set_result(Failed(data=ValueError("oops")))

        thread = threading.Thread(target=resolve_futures)
        thread.start()
        done, not_done = wait(futures, timeout=5)
        thread.join()

        assert not not_done
        assert sorted(f.state.type.value for f in done) == ["COMPLETED", "FAILED"]

    @pytest.mark.timeout(method="thread")
    def test_as_completed_records_final_state_of_yielded_futures(self):
        completed_future = Future()
        failed_future = Future()
        futures = [
            PrefectConcurrentFuture(uuid.uuid4(), completed_future),
            PrefectConcurrentFuture(uuid.uuid4(), failed_future),
        ]

        def resolve_futures():
            completed_future.set_result(Completed(data=1))
            failed_future.set_result(Failed(data=ValueError("oops")))

        thread = threading.Thread(target=resolve_futures)
        thread.start()
        states = [f.state.type.value for f in as_completed(futures, timeout=5)]
        thread.join()

        assert sorted(states) == ["COMPLETED", "FAILED"]

    def test_wait_with_timeout_removes_callbacks_from_unfinished_futures(self):
        hanging_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), hanging_future)

        _, not_done = wait([future], timeout=0.01)

        assert not_done == {future}
        assert future._prefect_done_callbacks == []

    def test_wait_with_zero_timeout_returns_already_completed_futures(self):
        raw_done = Future()
        raw_done.set_result(Completed(data=1))
        done_future = PrefectConcurrentFuture(uuid.uuid4(), raw_done)
        assert done_future._final_state is None

        done, not_done = wait([done_future], timeout=0)
        assert done == {done_future}
        assert not_done == set()
        assert done_future.state.is_completed()
        assert done_future.result() == 1

        # Mixed pending and already-completed futures
        raw_pending = Future()
        raw_done_2 = Future()
        raw_done_2.set_result(Completed(data=2))
        pending_future = PrefectConcurrentFuture(uuid.uuid4(), raw_pending)
        done_future_2 = PrefectConcurrentFuture(uuid.uuid4(), raw_done_2)

        done, not_done = wait([pending_future, done_future_2], timeout=0)
        assert done == {done_future_2}
        assert not_done == {pending_future}
        assert pending_future._prefect_done_callbacks == []

        # Worker thread (where timeout_context(0) would arm WatcherThreadCancelScope(0))
        worker_result: dict[str, set[PrefectFuture[Any]]] = {}

        def run_on_worker() -> None:
            raw_worker_done = Future()
            raw_worker_done.set_result(Completed(data=3))
            worker_future = PrefectConcurrentFuture(uuid.uuid4(), raw_worker_done)
            worker_done, worker_not_done = wait([worker_future], timeout=0)
            worker_result["done"] = worker_done
            worker_result["not_done"] = worker_not_done
            worker_result["expected"] = {worker_future}

        thread = threading.Thread(target=run_on_worker)
        thread.start()
        thread.join()

        assert worker_result["done"] == worker_result["expected"]
        assert worker_result["not_done"] == set()

    def test_wait_with_zero_timeout_does_not_swallow_enclosing_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        cancel_sync_calls: list[Any] = []

        def spy_cancel_sync_after(*args: Any, **kwargs: Any) -> Any:
            cancel_sync_calls.append((args, kwargs))
            raise AssertionError("cancel_sync_after should not be called for timeout=0")

        monkeypatch.setattr(
            "prefect.utilities.timeout.cancel_sync_after", spy_cancel_sync_after
        )

        raw_pending = Future()
        pending_future = PrefectConcurrentFuture(uuid.uuid4(), raw_pending)
        done, not_done = wait([pending_future], timeout=0)
        assert done == set()
        assert not_done == {pending_future}
        assert cancel_sync_calls == []

        # An enclosing CancelledError during wait(..., timeout=0) must propagate
        # to the enclosing timeout_context rather than being caught by wait().
        class CancelledOnRegisterFuture(PrefectConcurrentFuture[Any]):
            def _add_prefect_done_callback(self, fn: Any) -> None:
                raise CancelledError()

        monkeypatch.undo()
        cancelled_future = CancelledOnRegisterFuture(uuid.uuid4(), Future())
        with (
            pytest.raises(TimeoutError, match="Scope timed out"),
            timeout_context(1.0),
        ):
            wait([cancelled_future], timeout=0)

    def test_wait_drains_queued_completions_on_timeout(self):
        class TimeoutAfterCallbackFuture(PrefectConcurrentFuture[Any]):
            def _add_prefect_done_callback(self, fn: Any) -> None:
                fn(self)
                raise _WaitTimeoutError("timed out")

        done_on_timeout = TimeoutAfterCallbackFuture(uuid.uuid4(), Future())
        pending = PrefectConcurrentFuture(uuid.uuid4(), Future())

        done, not_done = wait([done_on_timeout, pending], timeout=0.5)

        assert done == {done_on_timeout}
        assert not_done == {pending}
        assert pending._prefect_done_callbacks == []

    def test_wait_propagates_unrelated_timeout_error(self):
        class TimeoutRaisingFuture(PrefectConcurrentFuture[Any]):
            def _add_prefect_done_callback(self, fn: Any) -> None:
                raise TimeoutError("unrelated callback timeout")

        pending = PrefectConcurrentFuture(uuid.uuid4(), Future())
        failing = TimeoutRaisingFuture(uuid.uuid4(), Future())

        with pytest.raises(TimeoutError, match="unrelated callback timeout"):
            wait([pending, failing], timeout=1.0)

        assert pending._prefect_done_callbacks == []

    @pytest.mark.timeout(method="thread")
    def test_as_completed_with_timeout_removes_callbacks_from_unfinished_futures(
        self,
    ):
        hanging_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), hanging_future)

        with pytest.raises(TimeoutError):
            list(as_completed([future], timeout=0.01))

        assert future._prefect_done_callbacks == []

    async def test_as_completed_yields_correct_order_dist(self, events_pipeline):
        @task
        async def my_task(seconds):
            time.sleep(seconds)
            return seconds

        futures = []
        timings = [1, 5, 10]
        task_runs = []
        for i in reversed(timings):
            task_run = await my_task.create_run(parameters={"seconds": i})
            future = PrefectDistributedFuture(task_run_id=task_run.id)

            futures.append(future)
            task_run = asyncio.create_task(
                run_task_async(
                    task=my_task,
                    task_run_id=future.task_run_id,
                    task_run=task_run,
                    parameters={"seconds": i},
                    return_type="state",
                )
            )
            task_runs.append(task_run)
        await asyncio.gather(*task_runs)

        await events_pipeline.process_events()

        results = []
        with pytest.raises(MissingResult):
            for future in as_completed(futures):
                results.append(future.result())

            assert results == timings


class TestPrefectConcurrentFuture:
    def test_wait_with_timeout(self):
        wrapped_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
        future.wait(timeout=0.01)  # should not raise a TimeoutError

        assert (
            future.state.is_pending()
        )  # should return a Pending state when task run is not found

    def test_wait_without_timeout(self):
        wrapped_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
        wrapped_future.set_result(Completed())
        future.wait(timeout=0)

        assert future.state.is_completed()

    def test_result_with_final_state(self):
        final_state = Completed(data=42)
        wrapped_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
        wrapped_future.set_result(final_state)
        result = future.result()

        assert result == 42

    def test_result_without_final_state(self):
        wrapped_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
        wrapped_future.set_result(42)
        result = future.result()

        assert result == 42

    def test_result_with_final_state_and_raise_on_failure(self):
        final_state = Failed(data=ValueError("oops"))
        wrapped_future = Future()
        future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
        wrapped_future.set_result(final_state)

        with pytest.raises(ValueError, match="oops"):
            future.result(raise_on_failure=True)

    @pytest.mark.parametrize("method", ["wait", "result"])
    def test_timeout_checks_flow_run_suspension(self, method: str):
        @flow
        def suspendable_flow():
            wrapped_future = Future()
            future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
            mark_flow_run_suspension_requested()

            if method == "wait":
                future.wait(timeout=0.01)
            else:
                future.result(timeout=0.01)

        with pytest.raises(Pause):
            suspendable_flow()


class TestResolveFuturesToStates:
    async def test_resolve_futures_transforms_future(self):
        future = future = MockFuture()
        assert resolve_futures_to_states(future).is_completed()

    def test_resolve_futures_to_states_with_no_futures(self):
        expr = [1, 2, 3]
        result = resolve_futures_to_states(expr)
        assert result == [1, 2, 3]

    @pytest.mark.parametrize("_type", [list, tuple, set])
    def test_resolve_futures_transforms_future_in_listlike_type(self, _type):
        future = MockFuture(data="foo")
        result = resolve_futures_to_states(_type(["a", future, "b"]))
        assert result == _type(["a", future.state, "b"])

    @pytest.mark.parametrize("_type", [dict, OrderedDict])
    def test_resolve_futures_transforms_future_in_dictlike_type(self, _type):
        key_future = MockFuture(data="foo")
        value_future = MockFuture(data="bar")
        result = resolve_futures_to_states(
            _type([("a", 1), (key_future, value_future), ("b", 2)])
        )
        assert result == _type(
            [("a", 1), (key_future.state, value_future.state), ("b", 2)]
        )

    def test_resolve_futures_transforms_future_in_dataclass(self):
        @dataclass
        class Foo:
            a: int
            foo: str
            b: int = 2

        future = MockFuture(data="bar")
        assert resolve_futures_to_states(Foo(a=1, foo=future)) == Foo(
            a=1, foo=future.state, b=2
        )

    def test_resolves_futures_in_nested_collections(self):
        @dataclass
        class Foo:
            foo: str
            nested_list: list
            nested_dict: dict

        future = MockFuture(data="bar")
        assert resolve_futures_to_states(
            Foo(foo=future, nested_list=[[future]], nested_dict={"key": [future]})
        ) == Foo(
            foo=future.state,
            nested_list=[[future.state]],
            nested_dict={"key": [future.state]},
        )

    def test_resolve_futures_to_states_downcasts_prefect_future_list(self):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/21220

        resolve_futures_to_states should downcast PrefectFutureList to a plain
        list so that callers don't receive a PrefectFutureList whose methods
        (result, wait) assume the elements are PrefectFuture objects.
        """
        future = MockFuture(data="foo")
        future_list = PrefectFutureList([future, future])
        result = resolve_futures_to_states(future_list)
        assert isinstance(result, list)
        assert not isinstance(result, PrefectFutureList)
        assert result == [future.state, future.state]


class TestResolveFuturesToResults:
    def test_resolve_futures_to_results_with_no_futures(self):
        expr = [1, 2, 3]
        result = resolve_futures_to_results(expr)
        assert result == [1, 2, 3]

    @pytest.mark.parametrize("_type", [list, tuple, set])
    def test_resolve_futures_transforms_future_in_listlike_type(self, _type):
        future = MockFuture(data="foo")
        result = resolve_futures_to_results(_type(["a", future, "b"]))
        assert result == _type(["a", "foo", "b"])

    @pytest.mark.parametrize("_type", [dict, OrderedDict])
    def test_resolve_futures_transforms_future_in_dictlike_type(self, _type):
        key_future = MockFuture(data="foo")
        value_future = MockFuture(data="bar")
        result = resolve_futures_to_results(
            _type([("a", 1), (key_future, value_future), ("b", 2)])
        )
        assert result == _type([("a", 1), ("foo", "bar"), ("b", 2)])

    def test_resolve_futures_transforms_future_in_dataclass(self):
        @dataclass
        class Foo:
            a: int
            foo: str
            b: int = 2

        future = MockFuture(data="bar")
        assert resolve_futures_to_results(Foo(a=1, foo=future)) == Foo(
            a=1, foo="bar", b=2
        )

    def test_resolve_futures_transforms_future_in_dataclass_with_non_init_field(
        self,
    ):
        @dataclass
        class Foo:
            foo: str
            attempts: int = field(init=False, default=0)

        future = MockFuture(data="bar")
        value = Foo(foo=future)
        value.attempts = 3

        result = resolve_futures_to_results(value)

        assert result.foo == "bar"
        assert result.attempts == 3

    def test_resolves_futures_in_nested_collections(self):
        @dataclass
        class Foo:
            foo: str
            nested_list: list
            nested_dict: dict

        future = MockFuture(data="bar")
        assert resolve_futures_to_results(
            Foo(foo=future, nested_list=[[future]], nested_dict={"key": [future]})
        ) == Foo(
            foo="bar",
            nested_list=[["bar"]],
            nested_dict={"key": ["bar"]},
        )

    def test_resolve_futures_to_results_downcasts_prefect_future_list(self):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/21220

        resolve_futures_to_results should downcast PrefectFutureList to a plain
        list so that callers don't receive a PrefectFutureList whose methods
        (result, wait) assume the elements are PrefectFuture objects.
        """
        future = MockFuture(data="foo")
        future_list = PrefectFutureList([future, future])
        result = resolve_futures_to_results(future_list)
        assert isinstance(result, list)
        assert not isinstance(result, PrefectFutureList)
        assert result == ["foo", "foo"]


class TestPrefectDistributedFuture:
    async def test_wait_with_timeout(self, task_run):
        @task
        async def my_task():
            return 42

        task_run = await my_task.create_run()
        future = PrefectDistributedFuture(task_run_id=task_run.id)

        asyncio.create_task(
            run_task_async(
                task=my_task,
                task_run_id=future.task_run_id,
                task_run=task_run,
                parameters={},
                return_type="state",
            )
        )

        future = PrefectDistributedFuture(task_run_id=task_run.id)
        future.wait(timeout=0.25)
        assert future.state.is_pending()

    @pytest.mark.parametrize("method", ["wait", "result"])
    async def test_timeout_checks_flow_run_suspension(self, method: str):
        @task
        async def my_task():
            return 42

        task_run = await my_task.create_run()
        future = PrefectDistributedFuture(task_run_id=task_run.id)

        @flow
        def suspendable_flow():
            mark_flow_run_suspension_requested()

            if method == "wait":
                future.wait(timeout=0.01)
            else:
                future.result(timeout=0.01)

        with pytest.raises(Pause):
            suspendable_flow()

    async def test_wait_without_timeout(self, events_pipeline):
        @task
        def my_task():
            return 42

        task_run = await my_task.create_run()
        future = PrefectDistributedFuture(task_run_id=task_run.id)

        state = run_task_sync(
            task=my_task,
            task_run_id=future.task_run_id,
            task_run=task_run,
            parameters={},
            return_type="state",
        )
        assert state.is_completed()

        await events_pipeline.process_events()

        future.wait()
        assert future.state.is_completed()

    async def test_result_with_final_state(self, events_pipeline):
        @task(persist_result=True)
        def my_task():
            return 42

        task_run = await my_task.create_run()
        future = PrefectDistributedFuture(task_run_id=task_run.id)

        state = run_task_sync(
            task=my_task,
            task_run_id=future.task_run_id,
            task_run=task_run,
            parameters={},
            return_type="state",
        )
        assert state.is_completed()

        await events_pipeline.process_events()

        assert await state.result() == 42

        # When this test is run as a suite and the task uses default result
        # storage, this line fails because the result storage block no longer
        # exists.
        assert future.result() == 42

    async def test_final_state_without_result(self, events_pipeline):
        @task(persist_result=False)
        def my_task():
            return 42

        task_run = await my_task.create_run()
        future = PrefectDistributedFuture(task_run_id=task_run.id)

        state = run_task_sync(
            task=my_task,
            task_run_id=future.task_run_id,
            task_run=task_run,
            parameters={},
            return_type="state",
        )
        assert state.is_completed()

        await events_pipeline.process_events()

        with pytest.raises(MissingResult):
            future.result()

    async def test_result_with_final_state_and_raise_on_failure(self, events_pipeline):
        @task(persist_result=True)
        def my_task():
            raise ValueError("oops")

        task_run = await my_task.create_run()
        future = PrefectDistributedFuture(task_run_id=task_run.id)

        state = run_task_sync(
            task=my_task,
            task_run_id=future.task_run_id,
            task_run=task_run,
            parameters={},
            return_type="state",
        )
        assert state.is_failed()

        await events_pipeline.process_events()

        with pytest.raises(ValueError, match="oops"):
            future.result(raise_on_failure=True)

    async def test_result_async_without_explicit_wait(self, events_pipeline):
        """Test that result_async() works without calling wait_async() first.

        This tests the fix for issue #18278 where result_async() would timeout
        when called on a task submitted via delay(), even though the task
        completed successfully.
        """

        @task(persist_result=True)
        def delayed_task():
            return "delayed_result"

        task_run = await delayed_task.create_run()
        future = PrefectDistributedFuture(task_run_id=task_run.id)

        # Run the task (simulating what happens when using delay())
        state = run_task_sync(
            task=delayed_task,
            task_run_id=future.task_run_id,
            task_run=task_run,
            parameters={},
            return_type="state",
        )
        assert state.is_completed()

        # Process events so TaskRunWaiter knows the task is complete
        await events_pipeline.process_events()

        # Create a new future instance (simulating getting the future from delay())
        fresh_future = PrefectDistributedFuture(task_run_id=task_run.id)

        # result_async should work without calling wait_async explicitly
        result = await fresh_future.result_async(timeout=5)
        assert result == "delayed_result"

        # Verify that _final_state was properly set
        assert fresh_future._final_state is not None
        assert fresh_future._final_state.is_completed()


class TestPrefectFlowRunFuture:
    async def test_wait_with_timeout(self, prefect_client: PrefectClient):
        @flow
        async def my_flow():
            return 42

        flow_run = await prefect_client.create_flow_run(
            flow=my_flow,
            parameters={},
        )

        asyncio.create_task(
            run_flow_async(
                flow=my_flow,
                flow_run=flow_run,
                parameters={},
                return_type="state",
            )
        )

        future = PrefectFlowRunFuture(flow_run_id=flow_run.id)
        future.wait(timeout=0.25)
        assert future.state.is_pending()

    @pytest.mark.parametrize("method", ["wait", "result"])
    async def test_timeout_checks_flow_run_suspension(
        self,
        prefect_client: PrefectClient,
        method: str,
    ):
        @flow
        async def my_flow():
            return 42

        flow_run = await prefect_client.create_flow_run(
            flow=my_flow,
            parameters={},
        )
        future = PrefectFlowRunFuture(flow_run_id=flow_run.id)

        @flow
        def suspendable_flow():
            mark_flow_run_suspension_requested()

            if method == "wait":
                future.wait(timeout=0.01)
            else:
                future.result(timeout=0.01)

        with pytest.raises(Pause):
            suspendable_flow()

    async def test_wait_without_timeout(
        self, events_pipeline: EventsPipeline, prefect_client: PrefectClient
    ):
        @flow
        def my_flow():
            return 42

        flow_run = await prefect_client.create_flow_run(
            flow=my_flow,
            parameters={},
        )
        future = PrefectFlowRunFuture(flow_run_id=flow_run.id)

        state = run_flow_sync(
            flow=my_flow,
            flow_run=flow_run,
            parameters={},
            return_type="state",
        )
        assert state.is_completed()

        await events_pipeline.process_events()

        future.wait()
        assert future.state.is_completed()

    async def test_result_with_final_state(
        self, events_pipeline: EventsPipeline, prefect_client: PrefectClient
    ):
        @flow(persist_result=True)
        def my_flow():
            return 42

        flow_run = await prefect_client.create_flow_run(
            flow=my_flow,
            parameters={},
        )
        future = PrefectFlowRunFuture(flow_run_id=flow_run.id)

        state = run_flow_sync(
            flow=my_flow,
            flow_run=flow_run,
            parameters={},
            return_type="state",
        )
        assert state.is_completed()

        await events_pipeline.process_events()

        assert await state.result() == 42

        assert future.result() == 42

    async def test_final_state_without_result(
        self, events_pipeline: EventsPipeline, prefect_client: PrefectClient
    ):
        @flow(persist_result=False)
        def my_flow():
            return 42

        flow_run = await prefect_client.create_flow_run(
            flow=my_flow,
            parameters={},
        )
        future = PrefectFlowRunFuture(flow_run_id=flow_run.id)

        state = run_flow_sync(
            flow=my_flow,
            flow_run=flow_run,
            parameters={},
            return_type="state",
        )
        assert state.is_completed()

        await events_pipeline.process_events()

        with pytest.raises(MissingResult):
            future.result()

    async def test_result_with_final_state_and_raise_on_failure(
        self, events_pipeline: EventsPipeline, prefect_client: PrefectClient
    ):
        @flow(persist_result=True)
        def my_flow():
            raise ValueError("oops")

        flow_run = await prefect_client.create_flow_run(
            flow=my_flow,
            parameters={},
        )
        future = PrefectFlowRunFuture(flow_run_id=flow_run.id)

        state = run_flow_sync(
            flow=my_flow,
            flow_run=flow_run,
            parameters={},
            return_type="state",
        )
        assert state.is_failed()

        await events_pipeline.process_events()

        with pytest.raises(ValueError, match="oops"):
            future.result(raise_on_failure=True)


class TestPrefectFutureList:
    def test_wait(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        futures = PrefectFutureList(mock_futures)
        # should not raise a TimeoutError
        futures.wait()

        for future in futures:
            assert future.state.is_completed()

    def test_result_with_negative_timeout_raises_value_error(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        futures = PrefectFutureList(mock_futures)
        with pytest.raises(ValueError, match="'timeout' must be a non-negative number"):
            futures.result(timeout=-1)

    @pytest.mark.timeout(method="thread")  # alarm-based pytest-timeout will interfere
    def test_wait_with_timeout(self):
        mock_futures: List[PrefectFuture] = [MockFuture(data=i) for i in range(5)]
        hanging_future = Future()
        mock_futures.append(PrefectConcurrentFuture(uuid.uuid4(), hanging_future))
        futures = PrefectFutureList(mock_futures)
        # should not raise a TimeoutError or hang
        futures.wait(timeout=0.01)

    def test_results(self):
        mock_futures = [MockFuture(data=i) for i in range(5)]
        futures = PrefectFutureList(mock_futures)
        result = futures.result()

        for i, result in enumerate(result):
            assert result == i

    def test_results_with_failure(self):
        mock_futures: List[PrefectFuture] = [MockFuture(data=i) for i in range(5)]
        failing_future = Future()
        failing_future.set_exception(ValueError("oops"))
        mock_futures.append(PrefectConcurrentFuture(uuid.uuid4(), failing_future))
        futures = PrefectFutureList(mock_futures)

        with pytest.raises(ValueError, match="oops"):
            futures.result()

    def test_results_with_raise_on_failure_false(self):
        mock_futures: List[PrefectFuture] = [MockFuture(data=i) for i in range(5)]
        final_state = Failed(data=ValueError("oops"))
        wrapped_future = Future()
        wrapped_future.set_result(final_state)
        mock_futures.append(PrefectConcurrentFuture(uuid.uuid4(), wrapped_future))
        futures = PrefectFutureList(mock_futures)

        result = futures.result(raise_on_failure=False)

        for i, result in enumerate(result):
            if i == 5:
                assert isinstance(result, ValueError)
            else:
                assert result == i

    @pytest.mark.timeout(method="thread")  # alarm-based pytest-timeout will interfere
    def test_results_with_timeout(self):
        mock_futures: List[PrefectFuture] = [MockFuture(data=i) for i in range(5)]
        failing_future = Future()
        failing_future.set_exception(TimeoutError("oops"))
        mock_futures.append(PrefectConcurrentFuture(uuid.uuid4(), failing_future))
        futures = PrefectFutureList(mock_futures)

        # The `TimeoutError` comes from the failed future, not the timeout. A tiny
        # timeout arms a main-thread SIGALRM that can fire mid-teardown of the
        # `as_completed` generator on a loaded runner, so use one that won't expire.
        with pytest.raises(TimeoutError):
            futures.result(timeout=10)

    def test_result_does_not_obscure_other_timeouts(self):
        mock_futures: List[PrefectFuture] = [MockFuture(data=i) for i in range(5)]
        final_state = Failed(data=TimeoutError("oops"))
        wrapped_future = Future()
        wrapped_future.set_result(final_state)
        mock_futures.append(PrefectConcurrentFuture(uuid.uuid4(), wrapped_future))
        futures = PrefectFutureList(mock_futures)

        with pytest.raises(TimeoutError, match="oops"):
            futures.result()

    @pytest.mark.timeout(method="thread")
    def test_result_timeout_covers_slow_result_retrieval(self):
        """The timeout also bounds result retrieval, which runs while
        `as_completed` is suspended at its `yield`."""

        class SlowResultFuture(MockFuture):
            def result(
                self,
                timeout: Optional[float] = None,
                raise_on_failure: bool = True,
            ) -> Any:
                time.sleep(1)
                return 42

        futures = PrefectFutureList([SlowResultFuture()])

        with pytest.raises(
            TimeoutError,
            match="Timed out waiting for all futures to complete within 0.1 seconds",
        ):
            futures.result(timeout=0.1)

    def test_result_with_zero_timeout_returns_completed_results(self):
        futures = PrefectFutureList([MockFuture(data=i) for i in range(3)])

        assert futures.result(timeout=0) == [0, 1, 2]

    def test_result_with_zero_timeout_returns_uncached_completed_results(self):
        futures: PrefectFutureList[int] = PrefectFutureList()
        for i in range(3):
            wrapped_future: Future[Any] = Future()
            future = PrefectConcurrentFuture(uuid.uuid4(), wrapped_future)
            wrapped_future.set_result(Completed(data=i))
            futures.append(future)

        assert futures.result(timeout=0) == [0, 1, 2]

    def test_result_with_zero_timeout_raises_for_unfinished_future(self):
        completed_future: Future[Any] = Future()
        completed_future.set_result(Completed(data=42))
        unfinished_future: Future[Any] = Future()
        futures = PrefectFutureList(
            [
                PrefectConcurrentFuture(uuid.uuid4(), completed_future),
                PrefectConcurrentFuture(uuid.uuid4(), unfinished_future),
            ]
        )

        with pytest.raises(
            TimeoutError,
            match="Timed out waiting for all futures to complete within 0 seconds",
        ):
            futures.result(timeout=0)

    @pytest.mark.skipif(
        sys.platform == "win32", reason="sync cancellation is not supported on Windows"
    )
    @pytest.mark.timeout(method="thread")
    def test_result_with_zero_timeout_preserves_enclosing_timeout(self):
        """An enclosing timeout firing during retrieval is not claimed as this
        list's timeout when `timeout=0` arms no local scope."""

        class EnclosingTimeout(TimeoutError):
            pass

        class SlowResultFuture(MockFuture):
            def result(
                self,
                timeout: Optional[float] = None,
                raise_on_failure: bool = True,
            ) -> Any:
                time.sleep(1)
                return 42

        futures = PrefectFutureList([SlowResultFuture()])

        with (
            pytest.raises(EnclosingTimeout),
            timeout_context(0.1, timeout_exc_type=EnclosingTimeout),
        ):
            futures.result(timeout=0)

    @pytest.mark.timeout(method="thread")
    def test_result_timeout_raises_dedicated_message(self):
        futures = PrefectFutureList([PrefectConcurrentFuture(uuid.uuid4(), Future())])

        with pytest.raises(
            TimeoutError,
            match="Timed out waiting for all futures to complete within 0.5 seconds",
        ):
            futures.result(timeout=0.5)

    def test_result_fail_fast(self):
        """A fast failure should be raised even when a slow future precedes it."""
        slow_future = Future()
        fast_failing_future = Future()
        fast_failing_future.set_exception(ValueError("fast fail"))

        futures_list: List[PrefectFuture] = [
            PrefectConcurrentFuture(uuid.uuid4(), slow_future),
            PrefectConcurrentFuture(uuid.uuid4(), fast_failing_future),
        ]
        futures = PrefectFutureList(futures_list)

        # Resolve the slow future in the background so as_completed can finish
        def resolve_slow():
            time.sleep(0.1)
            slow_future.set_result(Completed(data=1))

        t = threading.Thread(target=resolve_slow)
        t.start()

        with pytest.raises(ValueError, match="fast fail"):
            futures.result()

        t.join()

    def test_result_preserves_order(self):
        """Results should be returned in the original list order, not completion order."""
        f1 = Future()
        f2 = Future()

        # f2 completes before f1
        f2.set_result(Completed(data="second"))

        futures_list: List[PrefectFuture] = [
            PrefectConcurrentFuture(uuid.uuid4(), f1),
            PrefectConcurrentFuture(uuid.uuid4(), f2),
        ]
        futures = PrefectFutureList(futures_list)

        def resolve_f1():
            time.sleep(0.05)
            f1.set_result(Completed(data="first"))

        t = threading.Thread(target=resolve_f1)
        t.start()

        result = futures.result()
        assert result == ["first", "second"]

        t.join()

    def test_result_with_duplicate_futures(self):
        """Duplicate future objects should produce the same result at each position."""
        mock_future = MockFuture(data=42)
        futures = PrefectFutureList([mock_future, MockFuture(data=1), mock_future])
        result = futures.result()
        assert result == [42, 1, 42]


class TestFlowReturningMappedFutures:
    """Regression tests for https://github.com/PrefectHQ/prefect/issues/21220

    When a @flow returns a PrefectFutureList (e.g. from task.map()), the flow
    engine resolves futures to states before returning. Previously, the
    PrefectFutureList container type was preserved even though its elements
    were no longer PrefectFuture objects, causing AttributeError when calling
    .result() or .wait() on the return value.
    """

    def test_flow_returning_mapped_task_result(self):
        @task
        def add_one(x: int) -> int:
            return x + 1

        @flow
        def my_flow():
            return add_one.map([1, 2, 3])

        result = my_flow()
        assert isinstance(result, list)
        assert not isinstance(result, PrefectFutureList)
