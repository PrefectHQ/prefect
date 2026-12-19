import threading
import time
import uuid
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from uuid import UUID

import pytest
from pydantic import Field

from prefect.client.orchestration import PrefectClient, get_client
from prefect.context import SyncClientContext, TagsContext, tags
from prefect.events import emit_event
from prefect.events.schemas.events import Event
from prefect.filesystems import LocalFileSystem
from prefect.flows import flow
from prefect.futures import PrefectFuture, PrefectWrappedFuture
from prefect.logging.handlers import APILogHandler
from prefect.results import _default_storages
from prefect.settings import (
    PREFECT_DEFAULT_RESULT_STORAGE_BLOCK,
    PREFECT_TASK_DEFAULT_RETRIES,
    PREFECT_TASK_RUNNER_THREAD_POOL_MAX_WORKERS,
    PREFECT_TASK_SCHEDULING_DEFAULT_STORAGE_BLOCK,
    PREFECT_TASKS_RUNNER_PROCESS_POOL_MAX_WORKERS,
    get_current_settings,
    temporary_settings,
)
from prefect.states import Completed, Running
from prefect.task_runners import (
    PrefectTaskRunner,
    ProcessPoolTaskRunner,
    ThreadPoolTaskRunner,
)
from prefect.task_worker import TaskWorker
from prefect.tasks import task
from prefect.utilities.annotations import unmapped
from prefect.utilities.collections import visit_collection


@task(task_run_name=f"my_test_task_{uuid.uuid4()}")
def my_test_task(param1: Any, param2: Any) -> tuple[Any, Any]:
    return param1, param2


@task(task_run_name=f"my_test_async_task_{uuid.uuid4()}")
async def my_test_async_task(param1: Any, param2: Any) -> tuple[Any, Any]:
    return param1, param2


@task(task_run_name=f"context_matters_{uuid.uuid4()}")
def context_matters(param1: Any = None, param2: Any = None) -> set[str]:
    return TagsContext.get().current_tags


@task(task_run_name=f"context_matters_async_{uuid.uuid4()}")
async def context_matters_async(param1: Any = None, param2: Any = None) -> set[str]:
    return TagsContext.get().current_tags


@task(task_run_name=f"read_default_retries_setting_{uuid.uuid4()}")
def read_default_retries_setting() -> int:
    return get_current_settings().tasks.default_retries


@task(task_run_name=f"task_that_raises_exception_{uuid.uuid4()}")
def task_that_raises_exception() -> None:
    raise ValueError("Test exception from subprocess")


@task(task_run_name=f"async_task_that_raises_exception_{uuid.uuid4()}")
async def async_task_that_raises_exception() -> None:
    raise RuntimeError("Test async exception from subprocess")


@task(task_run_name=f"task_with_large_data_{uuid.uuid4()}")
def task_with_large_data(data: list[int]) -> tuple[int, int]:
    # Process large data structure
    return len(data), sum(data)


@task(task_run_name=f"task_with_unpicklable_param_{uuid.uuid4()}")
def task_with_unpicklable_param(func: Callable[[int], Any]) -> Any:
    # This will fail because lambdas can't be pickled normally
    return func(42)


@task(task_run_name=f"slow_task_{uuid.uuid4()}")
def slow_task(duration: float = 0.1) -> str:
    import time

    time.sleep(duration)
    return "completed"


def _append_sys_path_initializer(entry: str) -> None:
    """Module-level initializer so it is picklable under the 'spawn' start method."""
    import sys

    sys.path.append(entry)


@task(task_run_name=f"sys_path_contains_{uuid.uuid4()}")
def sys_path_contains(entry: str) -> bool:
    import sys

    return entry in sys.path


@task(task_run_name=f"event_emitting_task_{uuid.uuid4()}")
def event_emitting_task() -> str:
    emit_event(
        event="prefect.process-pool.test-event",
        resource={"prefect.resource.id": "prefect.test.process-pool-event"},
    )
    return "emitted"


class MockFuture(PrefectWrappedFuture[Any, Future[Any]]):
    def __init__(self, data: Any = 42):
        super().__init__(uuid.uuid4(), Future[Any]())
        self._data = data
        self._state = Running()

    def wait(self, timeout: Optional[float] = None) -> None:
        self._state = Completed(data=self._data)

    def result(
        self,
        timeout: Optional[float] = None,
        raise_on_failure: bool = True,
    ) -> Any:
        self.wait()
        return self._state.result()

    @property
    def state(self) -> Any:
        return self._state


class TestThreadPoolTaskRunner:
    @pytest.fixture(autouse=True)
    def default_storage_setting(self, tmp_path):
        name = str(uuid.uuid4())
        LocalFileSystem(basepath=tmp_path).save(name)
        with temporary_settings(
            {
                PREFECT_DEFAULT_RESULT_STORAGE_BLOCK: f"local-file-system/{name}",
                PREFECT_TASK_SCHEDULING_DEFAULT_STORAGE_BLOCK: f"local-file-system/{name}",
            }
        ):
            yield

    def test_duplicate(self):
        runner = ThreadPoolTaskRunner(max_workers=100)
        duplicate_runner = runner.duplicate()
        assert isinstance(duplicate_runner, ThreadPoolTaskRunner)
        assert duplicate_runner is not runner
        assert duplicate_runner == runner

    def test_runner_must_be_started(self):
        runner = ThreadPoolTaskRunner()
        with pytest.raises(RuntimeError, match="Task runner is not started"):
            runner.submit(my_test_task, {})

    def test_set_max_workers(self):
        with ThreadPoolTaskRunner(max_workers=2) as runner:
            assert runner._executor._max_workers == 2

    def test_set_max_workers_through_settings(self):
        with temporary_settings({PREFECT_TASK_RUNNER_THREAD_POOL_MAX_WORKERS: 5}):
            with ThreadPoolTaskRunner() as runner:
                assert runner._executor._max_workers == 5

    def test_submit_sync_task(self):
        with ThreadPoolTaskRunner() as runner:
            parameters = {"param1": 1, "param2": 2}
            future = runner.submit(my_test_task, parameters)
            assert isinstance(future, PrefectFuture)
            assert isinstance(future.task_run_id, UUID)
            assert isinstance(future.wrapped_future, Future)

            assert future.result() == (1, 2)

    def test_submit_async_task(self):
        with ThreadPoolTaskRunner() as runner:
            parameters = {"param1": 1, "param2": 2}
            future = runner.submit(my_test_async_task, parameters)
            assert isinstance(future, PrefectFuture)
            assert isinstance(future.task_run_id, UUID)
            assert isinstance(future.wrapped_future, Future)

            assert future.result() == (1, 2)

    def test_submit_sync_task_receives_context(self):
        with tags("tag1", "tag2"):
            with ThreadPoolTaskRunner() as runner:
                future = runner.submit(context_matters, {})
                assert isinstance(future, PrefectFuture)
                assert isinstance(future.task_run_id, UUID)
                assert isinstance(future.wrapped_future, Future)

                assert future.result() == {"tag1", "tag2"}

    def test_submit_async_task_receives_context(self):
        with tags("tag1", "tag2"):
            with ThreadPoolTaskRunner() as runner:
                future = runner.submit(context_matters_async, {})
                assert isinstance(future, PrefectFuture)
                assert isinstance(future.task_run_id, UUID)
                assert isinstance(future.wrapped_future, Future)

                assert future.result() == {"tag1", "tag2"}

    def test_map_sync_task(self):
        with ThreadPoolTaskRunner() as runner:
            parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
            futures = runner.map(my_test_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)
            assert all(isinstance(future.wrapped_future, Future) for future in futures)

            results = [future.result() for future in futures]
            assert results == [(1, 4), (2, 5), (3, 6)]

    def test_map_async_task(self):
        with ThreadPoolTaskRunner() as runner:
            parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
            futures = runner.map(my_test_async_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)
            assert all(isinstance(future.wrapped_future, Future) for future in futures)

            results = [future.result() for future in futures]
            assert results == [(1, 4), (2, 5), (3, 6)]

    def test_map_sync_task_with_context(self):
        with tags("tag1", "tag2"):
            with ThreadPoolTaskRunner() as runner:
                parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
                futures = runner.map(context_matters, parameters)
                assert isinstance(futures, Iterable)
                assert all(isinstance(future, PrefectFuture) for future in futures)
                assert all(isinstance(future.task_run_id, UUID) for future in futures)
                assert all(
                    isinstance(future.wrapped_future, Future) for future in futures
                )

                results = [future.result() for future in futures]
                assert results == [{"tag1", "tag2"}] * 3

    def test_map_async_task_with_context(self):
        with tags("tag1", "tag2"):
            with ThreadPoolTaskRunner() as runner:
                parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
                futures = runner.map(context_matters_async, parameters)
                assert isinstance(futures, Iterable)
                assert all(isinstance(future, PrefectFuture) for future in futures)
                assert all(isinstance(future.task_run_id, UUID) for future in futures)
                assert all(
                    isinstance(future.wrapped_future, Future) for future in futures
                )

                results = [future.result() for future in futures]
                assert results == [{"tag1", "tag2"}] * 3

    def test_map_with_future_resolved_to_list(self):
        with ThreadPoolTaskRunner() as runner:
            future = MockFuture(data=[1, 2, 3])
            parameters = {"param1": future, "param2": future}
            futures = runner.map(my_test_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)
            assert all(isinstance(future.wrapped_future, Future) for future in futures)

            results = [future.result() for future in futures]
            assert results == [(1, 1), (2, 2), (3, 3)]

    def test_map_does_not_call_default_factory_for_supplied_values(self):
        def fail() -> list[str]:
            raise AssertionError("factory should not be called")

        @task
        def tagged(a: int, tags: list[str] = Field(default_factory=fail)):
            return a, tags

        with ThreadPoolTaskRunner() as runner:
            mapped = runner.map(tagged, {"a": [1, 2], "tags": [["x"], ["y"]]})
            assert [f.result() for f in mapped] == [(1, ["x"]), (2, ["y"])]

            unmapped_tags = runner.map(tagged, {"a": [1, 2], "tags": unmapped(["z"])})
            assert [f.result() for f in unmapped_tags] == [(1, ["z"]), (2, ["z"])]

    def test_map_default_factory_gives_each_call_its_own_value(self):
        @task
        def collect(a: int, tags: list[int] = Field(default_factory=list)):
            tags.append(a)
            return tags

        with ThreadPoolTaskRunner() as runner:
            futures = runner.map(collect, {"a": [1, 2, 3]})
            assert [f.result() for f in futures] == [[1], [2], [3]]

    def test_handles_recursively_submitted_tasks(self):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/14194.

        This test ensures that the ThreadPoolTaskRunner doesn't place an upper limit on the
        number of submitted tasks active at once. The highest default max workers on a
        ThreadPoolExecutor is 32, so this test submits 33 tasks recursively, which will
        deadlock without the ThreadPoolTaskRunner setting the max_workers to sys.maxsize.
        """

        @task
        def recursive_task(n):
            if n == 0:
                return n
            time.sleep(0.1)
            future = recursive_task.submit(n - 1)
            return future.result()

        @flow
        def test_flow():
            return recursive_task.submit(33)

        assert test_flow().result() == 0

    def test_submitted_task_keeps_submitting_context_sync_client_open(self):
        release = threading.Event()

        @task
        def uses_client() -> int:
            assert release.wait(timeout=10)
            return get_client(sync_client=True).hello().status_code

        with ThreadPoolTaskRunner() as runner:
            with SyncClientContext() as client_ctx:
                future = runner.submit(uses_client, {})
            release.set()
            assert future.result() == 200

        assert client_ctx.client._closed

    async def test_tasks_submitted_from_sync_task_in_async_flow_outlive_parent(
        self,
    ):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/23748.

        A sync task in an async flow runs with its own sync client, which is
        closed when the task returns. Tasks it submitted must still be able to
        use that client after the parent has returned.
        """
        parent_returned = threading.Event()

        @task
        def upstream() -> int:
            assert parent_returned.wait(timeout=10)
            return 2

        @task
        def downstream(x: int) -> int:
            return x + 2

        @task
        def parent() -> PrefectFuture[int]:
            return downstream.submit(x=upstream.submit())

        @flow(task_runner=ThreadPoolTaskRunner(max_workers=1))
        async def test_flow() -> int:
            future = parent()
            parent_returned.set()
            return future.result()

        assert await test_flow() == 4

    def test_warns_on_nested_submit_when_pool_is_saturated(
        self, caplog: pytest.LogCaptureFixture
    ):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/17060.

        When a parent task running on a bounded `ThreadPoolTaskRunner`
        submits a child task while every worker thread is already occupied,
        synchronously waiting on the child's result deadlocks the flow. The
        runner should emit a clear warning naming `max_workers` so the user
        can diagnose the situation.
        """

        @task
        def some_task() -> int:
            return 1

        runner = ThreadPoolTaskRunner(max_workers=2)
        with runner:
            assert runner._executor is not None
            # Simulate the saturated state: pretend the calling thread is one
            # of the runner's worker threads and the pool is fully occupied.
            runner._worker_thread_ids.add(threading.get_ident())
            runner._active_submission_count = 2

            with caplog.at_level("WARNING", logger="prefect.task_runner.threadpool"):
                runner._warn_if_nested_submit_would_deadlock(some_task)

        deadlock_warnings = [
            record
            for record in caplog.records
            if "max_workers" in record.getMessage()
            and "deadlock" in record.getMessage()
        ]
        assert deadlock_warnings, (
            "expected a deadlock warning naming `max_workers` when a saturated "
            "ThreadPoolTaskRunner sees a nested submit"
        )

        caplog.clear()
        with runner:
            runner._worker_thread_ids.add(threading.get_ident())
            runner._active_submission_count = 2
            runner._warn_if_nested_submit_would_deadlock(some_task)
            runner._warn_if_nested_submit_would_deadlock(some_task)
        repeat_warnings = [
            record
            for record in caplog.records
            if "max_workers" in record.getMessage()
            and "deadlock" in record.getMessage()
        ]
        assert len(repeat_warnings) <= 1, (
            "warning should be emitted at most once per runner instance"
        )

    def test_does_not_warn_on_nested_submit_with_default_max_workers(
        self, caplog: pytest.LogCaptureFixture
    ):
        """With `max_workers` defaulting to `sys.maxsize` the runner cannot
        deadlock from nested submissions and must not emit the #17060 warning.
        """

        @task
        def some_task() -> int:
            return 1

        runner = ThreadPoolTaskRunner()
        with runner:
            runner._worker_thread_ids.add(threading.get_ident())
            runner._active_submission_count = 64
            with caplog.at_level("WARNING", logger="prefect.task_runner.threadpool"):
                runner._warn_if_nested_submit_would_deadlock(some_task)

        assert not [
            record for record in caplog.records if "deadlock" in record.getMessage()
        ]


class TestProcessPoolTaskRunner:
    @pytest.fixture(autouse=True)
    def default_storage_setting(self, tmp_path: Path):
        name = str(uuid.uuid4())
        LocalFileSystem(basepath=tmp_path).save(name)
        with temporary_settings(
            {
                PREFECT_DEFAULT_RESULT_STORAGE_BLOCK: f"local-file-system/{name}",
                PREFECT_TASK_SCHEDULING_DEFAULT_STORAGE_BLOCK: f"local-file-system/{name}",
            }
        ):
            yield

    def test_duplicate(self):
        runner = ProcessPoolTaskRunner(max_workers=4)
        duplicate_runner = runner.duplicate()
        assert isinstance(duplicate_runner, ProcessPoolTaskRunner)
        assert duplicate_runner is not runner
        assert duplicate_runner == runner

    def test_duplicate_preserves_subprocess_message_processors(self):
        def _processor_factory():
            def _processor(message_type, message_payload):
                return message_type, message_payload

            return _processor

        runner = ProcessPoolTaskRunner(
            max_workers=4,
            subprocess_message_processor_factories=[_processor_factory],
        )
        duplicate_runner = runner.duplicate()

        assert duplicate_runner.subprocess_message_processor_factories == (
            _processor_factory,
        )

    def test_duplicate_preserves_subprocess_message_processors_for_compat_subclass(
        self,
    ):
        class _CompatProcessPoolRunner(ProcessPoolTaskRunner):
            def __init__(self, max_workers=None):
                super().__init__(max_workers=max_workers)

        def _processor_factory():
            def _processor(message_type, message_payload):
                return message_type, message_payload

            return _processor

        runner = _CompatProcessPoolRunner(max_workers=4)
        runner.subprocess_message_processor_factories = [_processor_factory]

        duplicate_runner = runner.duplicate()

        assert isinstance(duplicate_runner, _CompatProcessPoolRunner)
        assert duplicate_runner.subprocess_message_processor_factories == (
            _processor_factory,
        )

    def test_duplicate_handles_missing_subprocess_message_processor_factories(self):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/21401

        When a ProcessPoolTaskRunner is deserialized in a subprocess, the
        _subprocess_message_processor_factories attribute may be absent.
        duplicate() should handle this gracefully instead of raising
        AttributeError.
        """
        runner = ProcessPoolTaskRunner(max_workers=4)
        # Simulate a deserialized instance missing the attribute
        del runner._subprocess_message_processor_factories

        duplicate_runner = runner.duplicate()

        assert isinstance(duplicate_runner, ProcessPoolTaskRunner)
        assert duplicate_runner.subprocess_message_processor_factories == ()

    def test_subprocess_message_processors_property_updates_factories(self):
        def _processor_factory():
            def _processor(message_type, message_payload):
                return message_type, message_payload

            return _processor

        runner = ProcessPoolTaskRunner(max_workers=4)
        runner.subprocess_message_processor_factories = [_processor_factory]

        assert runner.subprocess_message_processor_factories == (_processor_factory,)

    def test_subprocess_message_processors_property_rejects_started_runner(self):
        runner = ProcessPoolTaskRunner(max_workers=1)
        runner._started = True

        with pytest.raises(
            RuntimeError,
            match="Cannot configure subprocess message processor factories while task runner is started",
        ):
            runner.subprocess_message_processor_factories = []

    def test_set_subprocess_message_processors_method_still_supported(self):
        def _processor_factory():
            def _processor(message_type, message_payload):
                return message_type, message_payload

            return _processor

        runner = ProcessPoolTaskRunner(max_workers=4)
        runner.set_subprocess_message_processor_factories([_processor_factory])

        assert runner.subprocess_message_processor_factories == (_processor_factory,)

    def test_duplicate_preserves_initializer(self):
        initargs = ("/tmp/prefect-init",)
        runner = ProcessPoolTaskRunner(
            max_workers=4,
            initializer=_append_sys_path_initializer,
            initargs=initargs,
        )
        duplicate_runner = runner.duplicate()

        assert duplicate_runner._initializer is _append_sys_path_initializer
        assert duplicate_runner._initargs == initargs

    def test_initializer_runs_in_worker_subprocess(self):
        """A user-supplied initializer runs in each worker before task code."""
        entry = f"/tmp/prefect-init-{uuid.uuid4()}"
        with ProcessPoolTaskRunner(
            max_workers=1,
            initializer=_append_sys_path_initializer,
            initargs=(entry,),
        ) as runner:
            future = runner.submit(sys_path_contains, {"entry": entry})
            assert future.result() is True

    def test_runner_must_be_started(self):
        runner = ProcessPoolTaskRunner()
        with pytest.raises(RuntimeError, match="Task runner is not started"):
            runner.submit(my_test_task, {})

    def test_set_max_workers(self):
        with ProcessPoolTaskRunner(max_workers=2) as runner:
            assert runner._executor._max_workers == 2

    def test_set_max_workers_through_settings(self):
        with temporary_settings({PREFECT_TASKS_RUNNER_PROCESS_POOL_MAX_WORKERS: 3}):
            with ProcessPoolTaskRunner() as runner:
                assert runner._executor._max_workers == 3

    def test_default_max_workers_uses_cpu_count(self):
        import multiprocessing

        with ProcessPoolTaskRunner() as runner:
            # Should default to cpu_count when setting is None
            assert runner._max_workers == multiprocessing.cpu_count()

    def test_submit_sync_task(self):
        with ProcessPoolTaskRunner() as runner:
            parameters = {"param1": 1, "param2": 2}
            future = runner.submit(my_test_task, parameters)
            assert isinstance(future, PrefectFuture)
            assert isinstance(future.task_run_id, UUID)

            result = future.result()
            assert result == (1, 2)

    def test_submit_async_task(self):
        with ProcessPoolTaskRunner() as runner:
            parameters = {"param1": 3, "param2": 4}
            future = runner.submit(my_test_async_task, parameters)
            assert isinstance(future, PrefectFuture)
            assert isinstance(future.task_run_id, UUID)

            result = future.result()
            assert result == (3, 4)

    def test_submit_sync_task_receives_context(self):
        with tags("tag1", "tag2"):
            with ProcessPoolTaskRunner() as runner:
                future = runner.submit(context_matters, {})
                assert isinstance(future, PrefectFuture)
                assert isinstance(future.task_run_id, UUID)

                result = future.result()
                assert result == {"tag1", "tag2"}

    def test_submit_async_task_receives_context(self):
        with tags("tag1", "tag2"):
            with ProcessPoolTaskRunner() as runner:
                future = runner.submit(context_matters_async, {})
                assert isinstance(future, PrefectFuture)
                assert isinstance(future.task_run_id, UUID)

                result = future.result()
                assert result == {"tag1", "tag2"}

    def test_map_sync_task(self):
        with ProcessPoolTaskRunner() as runner:
            parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
            futures = runner.map(my_test_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)

            results = [future.result() for future in futures]
            assert results == [(1, 4), (2, 5), (3, 6)]

    def test_map_async_task(self):
        with ProcessPoolTaskRunner() as runner:
            parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
            futures = runner.map(my_test_async_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)

            results = [future.result() for future in futures]
            assert results == [(1, 4), (2, 5), (3, 6)]

    def test_map_sync_task_with_context(self):
        with tags("tag1", "tag2"):
            with ProcessPoolTaskRunner() as runner:
                parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
                futures = runner.map(context_matters, parameters)
                assert isinstance(futures, Iterable)
                assert all(isinstance(future, PrefectFuture) for future in futures)
                assert all(isinstance(future.task_run_id, UUID) for future in futures)

                results = [future.result() for future in futures]
                assert results == [{"tag1", "tag2"}] * 3

    def test_map_async_task_with_context(self):
        with tags("tag1", "tag2"):
            with ProcessPoolTaskRunner() as runner:
                parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
                futures = runner.map(context_matters_async, parameters)
                assert isinstance(futures, Iterable)
                assert all(isinstance(future, PrefectFuture) for future in futures)
                assert all(isinstance(future.task_run_id, UUID) for future in futures)

                results = [future.result() for future in futures]
                assert results == [{"tag1", "tag2"}] * 3

    def test_map_with_future_resolved_to_list(self):
        with ProcessPoolTaskRunner() as runner:
            future = MockFuture(data=[1, 2, 3])
            parameters = {"param1": future, "param2": future}
            futures = runner.map(my_test_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)

            results = [future.result() for future in futures]
            assert results == [(1, 1), (2, 2), (3, 3)]

    def test_task_raises_exception(self):
        with ProcessPoolTaskRunner() as runner:
            future = runner.submit(task_that_raises_exception, {})

            with pytest.raises(ValueError, match="Test exception from subprocess"):
                future.result()

    def test_async_task_raises_exception(self):
        with ProcessPoolTaskRunner() as runner:
            future = runner.submit(async_task_that_raises_exception, {})

            with pytest.raises(
                RuntimeError, match="Test async exception from subprocess"
            ):
                future.result()

    def test_submit_task_with_large_parameters(self):
        large_data = list(range(10000))
        with ProcessPoolTaskRunner() as runner:
            future = runner.submit(task_with_large_data, {"data": large_data})
            result = future.result()
            assert result == (10000, sum(range(10000)))

    def test_cancel_all(self):
        with ProcessPoolTaskRunner(max_workers=1) as runner:
            # Submit a slow task
            runner.submit(slow_task, {"duration": 1.0})

            # Cancel all tasks
            runner.cancel_all()

            # The executor should be shut down
            assert runner._executor is None

    def test_executor_shutdown_on_exit(self):
        runner = ProcessPoolTaskRunner()
        with runner:
            assert runner._executor is not None

        # After exiting context, executor should be shut down
        assert runner._executor is None

    def test_cached_env_initialized_to_none(self):
        runner = ProcessPoolTaskRunner()
        assert runner._cached_env is None
        assert runner._cached_env_settings is None

    def test_cached_env_populated_after_submit(self):
        with ProcessPoolTaskRunner(max_workers=1) as runner:
            assert runner._cached_env is None

            future = runner.submit(my_test_task, {"param1": 1, "param2": 2})
            future.result()

            assert runner._cached_env is not None
            assert runner._cached_env_settings is not None

    def test_cached_env_reused_across_submits_with_same_settings(self):
        with ProcessPoolTaskRunner(max_workers=1) as runner:
            future1 = runner.submit(my_test_task, {"param1": 1, "param2": 2})
            future1.result()

            env_after_first = runner._cached_env

            future2 = runner.submit(my_test_task, {"param1": 3, "param2": 4})
            future2.result()

            assert runner._cached_env is env_after_first

    def test_cached_env_recomputed_when_settings_change(self):
        with ProcessPoolTaskRunner(max_workers=1) as runner:
            future1 = runner.submit(my_test_task, {"param1": 1, "param2": 2})
            future1.result()

            env_after_first = runner._cached_env

            with temporary_settings({PREFECT_TASK_DEFAULT_RETRIES: 7}):
                future2 = runner.submit(my_test_task, {"param1": 3, "param2": 4})
                future2.result()

            assert runner._cached_env is not env_after_first
            assert runner._cached_env["PREFECT_TASKS_DEFAULT_RETRIES"] == "7"

    def test_cached_env_cleared_on_cancel_all(self):
        with ProcessPoolTaskRunner(max_workers=1) as runner:
            future = runner.submit(my_test_task, {"param1": 1, "param2": 2})
            future.result()

            assert runner._cached_env is not None

            runner.cancel_all()

            assert runner._cached_env is None
            assert runner._cached_env_settings is None

    def test_cached_env_cleared_on_exit(self):
        runner = ProcessPoolTaskRunner(max_workers=1)
        with runner:
            future = runner.submit(my_test_task, {"param1": 1, "param2": 2})
            future.result()

            assert runner._cached_env is not None

        assert runner._cached_env is None
        assert runner._cached_env_settings is None

    def test_tags_applied_to_later_submits(self):
        with ProcessPoolTaskRunner(max_workers=1) as runner:
            first = runner.submit(context_matters, {}).result()
            with tags("late"):
                second = runner.submit(context_matters, {}).result()

        assert first == set()
        assert second == {"late"}

    def test_tags_from_earlier_submits_do_not_leak(self):
        with ProcessPoolTaskRunner(max_workers=1) as runner:
            with tags("early"):
                first = runner.submit(context_matters, {}).result()
            second = runner.submit(context_matters, {}).result()

        assert first == {"early"}
        assert second == set()

    def test_temporary_settings_scoped_to_submits_inside_block(self):
        with ProcessPoolTaskRunner(max_workers=1) as runner:
            first = runner.submit(read_default_retries_setting, {}).result()
            with temporary_settings({PREFECT_TASK_DEFAULT_RETRIES: 7}):
                second = runner.submit(read_default_retries_setting, {}).result()

            third = runner.submit(read_default_retries_setting, {}).result()

        assert first == 0
        assert second == 7
        assert third == 0

    def test_equality(self):
        runner1 = ProcessPoolTaskRunner(max_workers=4)
        runner2 = ProcessPoolTaskRunner(max_workers=4)
        runner3 = ProcessPoolTaskRunner(max_workers=2)

        assert runner1 == runner2
        assert runner1 != runner3
        assert runner1 != "not a runner"

    def test_handles_recursively_submitted_tasks(self):
        """
        Test similar to ThreadPoolTaskRunner but adapted for ProcessPool.
        This ensures ProcessPoolTaskRunner can handle recursive task submission.
        """

        @task
        def recursive_task(n):
            if n == 0:
                return n
            time.sleep(0.1)
            future = recursive_task.submit(n - 1)
            return future.result()

        @flow(task_runner=ProcessPoolTaskRunner())
        def test_flow():
            return recursive_task.submit(5)  # Using smaller number for process pool

        assert test_flow().result() == 0

    def test_submit_with_wait_for(self):
        """
        Test for issue #19113: ProcessPoolTaskRunner should handle wait_for without pickle errors.
        This ensures futures can be passed via wait_for and are resolved before subprocess execution.
        """

        @task
        def add_one(x: int) -> int:
            return x + 1

        @flow(task_runner=ProcessPoolTaskRunner(max_workers=2))
        def test_flow():
            future_a = add_one.submit(1)
            future_b = add_one.submit(2, wait_for=[future_a])
            future_c = add_one.submit(3, wait_for=[future_b])
            return future_a.result(), future_b.result(), future_c.result()

        result = test_flow()
        assert result == (2, 3, 4)

    def test_submit_with_wait_for_upstream_failure(self):
        """
        Test for issue #21117: downstream task with wait_for should get
        NotReady state when upstream task fails, matching ThreadPoolTaskRunner.
        """

        @task
        def failing_task():
            raise RuntimeError("I failed!")

        @task
        def downstream_task():
            return "downstream completed"

        @flow(task_runner=ProcessPoolTaskRunner(max_workers=2))
        def test_flow():
            upstream = failing_task.submit()
            downstream = downstream_task.submit(wait_for=[upstream])
            upstream.wait()
            downstream.wait()
            return upstream.state, downstream.state

        upstream_state, downstream_state = test_flow()
        assert upstream_state.is_failed()
        assert downstream_state.is_pending()
        assert downstream_state.name == "NotReady"

    def test_submit_with_future_as_parameter(self):
        """
        Test for issue #19113: ProcessPoolTaskRunner should handle futures as parameters.
        This ensures futures can be passed as task parameters and are resolved before subprocess execution.
        """

        @task
        def multiply_by_two(x: int) -> int:
            return x * 2

        @flow(task_runner=ProcessPoolTaskRunner(max_workers=2))
        def test_flow():
            future_a = multiply_by_two.submit(5)
            future_b = multiply_by_two.submit(future_a)  # Pass future as parameter
            return future_a.result(), future_b.result()

        result = test_flow()
        assert result == (10, 20)

    def test_submit_with_multiple_futures_as_parameters(self):
        """
        Test futures as parameters with multiple dependencies.
        Ensures complex future resolution works correctly.
        """

        @task
        def add(x: int, y: int) -> int:
            return x + y

        @flow(task_runner=ProcessPoolTaskRunner(max_workers=2))
        def test_flow():
            future_a = add.submit(1, 2)
            future_b = add.submit(3, 4)
            future_c = add.submit(future_a, future_b)  # Both params are futures
            return future_a.result(), future_b.result(), future_c.result()

        result = test_flow()
        assert result == (3, 7, 10)

    def test_submit_remains_non_blocking(self, tmp_path: Path):
        """
        Test that submit() returns immediately even when waiting for futures.
        This ensures the fix maintains non-blocking behavior.
        """
        # The task can't finish until the flow creates `release`, which only
        # happens after both submit() calls return. If submit() blocked on
        # `wait_for`, the flow would deadlock instead of relying on a
        # load-sensitive wall-clock threshold.
        release = tmp_path / "release"

        @task
        def gated_add(x: int, y: int, release: str) -> int:
            while not Path(release).exists():
                time.sleep(0.05)
            return x + y

        @flow(task_runner=ProcessPoolTaskRunner(max_workers=2))
        def test_flow():
            future_a = gated_add.submit(1, 2, str(release))
            future_b = gated_add.submit(3, 4, str(release), wait_for=[future_a])

            release.touch()
            return future_a.result(), future_b.result()

        result = test_flow()
        assert result == (3, 7)

    @pytest.mark.usefixtures("reset_worker_events")
    def test_subprocess_events_are_forwarded_with_related_resources(
        self, asserting_events_worker
    ):
        @flow(task_runner=ProcessPoolTaskRunner(max_workers=1))
        def test_flow():
            return event_emitting_task.submit().result()

        assert test_flow() == "emitted"

        asserting_events_worker.drain()
        matching_events = [
            event
            for event in asserting_events_worker._client.events
            if event.event == "prefect.process-pool.test-event"
        ]
        assert len(matching_events) == 1

        related_ids = {resource.id for resource in matching_events[0].related}
        assert any(
            resource_id.startswith("prefect.task-run.") for resource_id in related_ids
        )
        assert any(
            resource_id.startswith("prefect.flow-run.") for resource_id in related_ids
        )

    def test_subprocess_logs_are_forwarded_to_parent_log_worker(self, monkeypatch):
        from queue import Queue
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        runner = ProcessPoolTaskRunner(max_workers=1)
        runner._subprocess_message_queue = Queue()

        forwarded_log_worker = MagicMock()
        monkeypatch.setattr("prefect.task_runners.APILogWorker", forwarded_log_worker)

        forwarder_thread = threading.Thread(
            target=runner._forward_subprocess_messages, daemon=True
        )
        forwarder_thread.start()

        payload = {"message": "subprocess-log-forwarding"}
        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG, payload)
        )
        runner._subprocess_message_queue.put(
            task_runners_module._PROCESS_POOL_MESSAGE_QUEUE_SHUTDOWN
        )
        forwarder_thread.join(timeout=3)

        assert not forwarder_thread.is_alive()
        forwarded_log_worker.instance().send.assert_called_once_with(payload)

    def test_subprocess_message_processor_can_drop_duplicate_logs(self, monkeypatch):
        from queue import Queue
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        def _global_dedupe_processor_factory():
            seen_messages: set[tuple[str, int, str]] = set()

            def _processor(message_type, message_payload):
                if (
                    message_type != task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG
                    or not isinstance(message_payload, dict)
                ):
                    return message_type, message_payload

                if message_payload.get("dedupe_scope") != "global":
                    return message_type, message_payload

                flow_run_id = message_payload.get("flow_run_id")
                level = message_payload.get("level")
                message = message_payload.get("message")
                if (
                    not isinstance(flow_run_id, str)
                    or not isinstance(level, int)
                    or not isinstance(message, str)
                ):
                    return message_type, message_payload

                dedupe_key = (flow_run_id, level, message)
                if dedupe_key in seen_messages:
                    return None
                seen_messages.add(dedupe_key)
                return message_type, message_payload

            return _processor

        runner = ProcessPoolTaskRunner(
            max_workers=1,
            subprocess_message_processor_factories=[_global_dedupe_processor_factory],
        )
        runner._subprocess_message_queue = Queue()

        forwarded_log_worker = MagicMock()
        monkeypatch.setattr("prefect.task_runners.APILogWorker", forwarded_log_worker)

        forwarder_thread = threading.Thread(
            target=runner._forward_subprocess_messages, daemon=True
        )
        forwarder_thread.start()

        tagged_payload_1 = {
            "flow_run_id": "flow-1",
            "task_run_id": "task-1",
            "name": "prefect.task_runs.custom_global",
            "level": 20,
            "timestamp": "2026-02-26T00:00:00+00:00",
            "dedupe_scope": "global",
            "message": "Running with dbt=1.x",
        }
        tagged_payload_2 = {
            **tagged_payload_1,
            "task_run_id": "task-2",
        }
        regular_payload = {
            "flow_run_id": "flow-1",
            "task_run_id": "task-3",
            "name": "prefect.task_runs",
            "level": 20,
            "timestamp": "2026-02-26T00:00:01+00:00",
            "message": "not deduped",
        }

        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG, tagged_payload_1)
        )
        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG, tagged_payload_2)
        )
        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG, regular_payload)
        )
        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG, regular_payload)
        )
        runner._subprocess_message_queue.put(
            task_runners_module._PROCESS_POOL_MESSAGE_QUEUE_SHUTDOWN
        )
        forwarder_thread.join(timeout=3)

        assert not forwarder_thread.is_alive()
        sent_payloads = [
            call.args[0] for call in forwarded_log_worker.instance().send.call_args_list
        ]
        assert sent_payloads.count(tagged_payload_1) == 1
        assert sent_payloads.count(regular_payload) == 2

    def test_subprocess_message_processor_can_transform_log_payload(self, monkeypatch):
        from queue import Queue
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        def _transform_processor_factory():
            def _processor(message_type, message_payload):
                if (
                    message_type != task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG
                    or not isinstance(message_payload, dict)
                ):
                    return message_type, message_payload
                transformed_payload = visit_collection(
                    message_payload,
                    visit_fn=lambda value: (
                        f"transformed::{value}"
                        if value == "subprocess-log-forwarding"
                        else value
                    ),
                    return_data=True,
                )
                return message_type, transformed_payload

            return _processor

        runner = ProcessPoolTaskRunner(
            max_workers=1,
            subprocess_message_processor_factories=[_transform_processor_factory],
        )
        runner._subprocess_message_queue = Queue()

        forwarded_log_worker = MagicMock()
        monkeypatch.setattr("prefect.task_runners.APILogWorker", forwarded_log_worker)

        payload = APILogHandler()._serialize_log(
            {"message": "subprocess-log-forwarding"}
        )
        forwarder_thread = threading.Thread(
            target=runner._forward_subprocess_messages, daemon=True
        )
        forwarder_thread.start()

        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG, payload)
        )
        runner._subprocess_message_queue.put(
            task_runners_module._PROCESS_POOL_MESSAGE_QUEUE_SHUTDOWN
        )
        forwarder_thread.join(timeout=3)

        assert not forwarder_thread.is_alive()
        forwarded_log_worker.instance().send.assert_called_once()
        forwarded_payload = forwarded_log_worker.instance().send.call_args.args[0]
        assert isinstance(forwarded_payload, dict)
        assert forwarded_payload["message"] == "transformed::subprocess-log-forwarding"

    def test_subprocess_event_forwarding_disables_after_runtime_error(
        self, monkeypatch
    ):
        from queue import Queue
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        runner = ProcessPoolTaskRunner(max_workers=1)
        runner._subprocess_message_queue = Queue()

        forwarded_events_worker = MagicMock()
        forwarded_events_worker.instance.return_value.send.side_effect = RuntimeError(
            "worker stopped"
        )
        monkeypatch.setattr(
            "prefect.task_runners.EventsWorker", forwarded_events_worker
        )

        forwarder_thread = threading.Thread(
            target=runner._forward_subprocess_messages, daemon=True
        )
        forwarder_thread.start()

        event_payload = Event(
            event="prefect.process-pool.test-event",
            resource={"prefect.resource.id": "prefect.test.process-pool-event"},
        )

        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_EVENT, event_payload)
        )
        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_EVENT, event_payload)
        )
        runner._subprocess_message_queue.put(
            task_runners_module._PROCESS_POOL_MESSAGE_QUEUE_SHUTDOWN
        )
        forwarder_thread.join(timeout=3)

        assert not forwarder_thread.is_alive()
        forwarded_events_worker.instance.assert_called_once()
        forwarded_events_worker.instance.return_value.send.assert_called_once_with(
            event_payload
        )

    def test_subprocess_log_forwarding_disables_after_runtime_error(self, monkeypatch):
        from queue import Queue
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        runner = ProcessPoolTaskRunner(max_workers=1)
        runner._subprocess_message_queue = Queue()

        forwarded_log_worker = MagicMock()
        forwarded_log_worker.instance.return_value.send.side_effect = RuntimeError(
            "worker stopped"
        )
        monkeypatch.setattr("prefect.task_runners.APILogWorker", forwarded_log_worker)

        forwarder_thread = threading.Thread(
            target=runner._forward_subprocess_messages, daemon=True
        )
        forwarder_thread.start()

        payload = {"message": "subprocess-log-forwarding"}
        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG, payload)
        )
        runner._subprocess_message_queue.put(
            (task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG, payload)
        )
        runner._subprocess_message_queue.put(
            task_runners_module._PROCESS_POOL_MESSAGE_QUEUE_SHUTDOWN
        )
        forwarder_thread.join(timeout=3)

        assert not forwarder_thread.is_alive()
        forwarded_log_worker.instance.assert_called_once()
        forwarded_log_worker.instance.return_value.send.assert_called_once_with(payload)

    def test_initialize_process_pool_worker_without_queue_resets_forwarding(
        self, monkeypatch
    ):
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        set_client_override = MagicMock()
        set_log_sink = MagicMock()
        monkeypatch.setattr(
            "prefect.task_runners.EventsWorker.set_client_override", set_client_override
        )
        monkeypatch.setattr("prefect.task_runners.set_api_log_sink", set_log_sink)

        task_runners_module._initialize_process_pool_worker(None)

        set_client_override.assert_called_once_with(None)
        set_log_sink.assert_called_once_with(None)

    def test_initialize_process_pool_worker_with_queue_sets_forwarding(
        self, monkeypatch
    ):
        from queue import Queue
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        message_queue = Queue()
        set_client_override = MagicMock()
        set_log_sink = MagicMock()
        monkeypatch.setattr(
            "prefect.task_runners.EventsWorker.set_client_override", set_client_override
        )
        monkeypatch.setattr("prefect.task_runners.set_api_log_sink", set_log_sink)

        task_runners_module._initialize_process_pool_worker(message_queue)

        set_client_override.assert_called_once_with(
            task_runners_module.ProcessPoolForwardingEventsClient,
            event_queue=message_queue,
            item_type=task_runners_module._PROCESS_POOL_MESSAGE_TYPE_EVENT,
        )

        set_log_sink.assert_called_once()
        log_sink = set_log_sink.call_args.args[0]
        payload = {"message": "forward-me"}
        log_sink(payload)

        assert message_queue.get_nowait() == (
            task_runners_module._PROCESS_POOL_MESSAGE_TYPE_LOG,
            payload,
        )

    def test_stop_message_forwarding_keeps_state_if_thread_is_still_alive(self):
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        runner = ProcessPoolTaskRunner(max_workers=1)
        message_queue = MagicMock()
        forwarding_thread = MagicMock()
        forwarding_thread.is_alive.return_value = True

        runner._subprocess_message_queue = message_queue
        runner._message_forwarding_thread = forwarding_thread

        runner._stop_message_forwarding()

        message_queue.put_nowait.assert_called_once_with(
            task_runners_module._PROCESS_POOL_MESSAGE_QUEUE_SHUTDOWN
        )
        forwarding_thread.join.assert_called_once_with(timeout=5)
        message_queue.close.assert_not_called()
        message_queue.join_thread.assert_not_called()
        assert runner._subprocess_message_queue is message_queue
        assert runner._message_forwarding_thread is forwarding_thread

    def test_stop_message_forwarding_cleans_up_when_thread_stops(self):
        from unittest.mock import MagicMock

        from prefect import task_runners as task_runners_module

        runner = ProcessPoolTaskRunner(max_workers=1)
        message_queue = MagicMock()
        forwarding_thread = MagicMock()
        forwarding_thread.is_alive.return_value = False

        runner._subprocess_message_queue = message_queue
        runner._message_forwarding_thread = forwarding_thread

        runner._stop_message_forwarding()

        message_queue.put_nowait.assert_called_once_with(
            task_runners_module._PROCESS_POOL_MESSAGE_QUEUE_SHUTDOWN
        )
        forwarding_thread.join.assert_called_once_with(timeout=5)
        message_queue.close.assert_called_once()
        message_queue.join_thread.assert_called_once()
        assert runner._subprocess_message_queue is None
        assert runner._message_forwarding_thread is None


class TestUnpicklingFuture:
    def test_add_done_callback_propagates_deserialization_error(self):
        """
        Regression test: when cloudpickle.loads() fails inside
        _UnpicklingFuture.add_done_callback, the callback must still fire
        and the error must be observable via .exception(). Before the fix,
        the exception was swallowed by concurrent.futures internals and the
        callback never ran, causing the flow run to hang as a zombie.
        """
        import threading

        from prefect.task_runners import _UnpicklingFuture

        inner = Future()
        unpickling = _UnpicklingFuture(inner)

        callback_called = threading.Event()
        callback_arg = []

        def on_done(future):
            callback_arg.append(future)
            callback_called.set()

        unpickling.add_done_callback(on_done)

        # Resolve inner future with bytes that are NOT valid cloudpickle
        inner.set_result(b"this is not valid cloudpickle data")

        assert callback_called.wait(timeout=5), "callback was never invoked"
        assert len(callback_arg) == 1
        assert callback_arg[0] is unpickling
        assert unpickling.exception() is not None

    def test_add_done_callback_passes_result_on_success(self):
        import cloudpickle

        from prefect.task_runners import _UnpicklingFuture

        inner = Future()
        unpickling = _UnpicklingFuture(inner)

        callback_called = []

        def on_done(future):
            callback_called.append(future)

        unpickling.add_done_callback(on_done)
        inner.set_result(cloudpickle.dumps({"key": "value"}))

        assert len(callback_called) == 1
        assert callback_called[0] is unpickling
        assert unpickling.result() == {"key": "value"}


class TestPrefectTaskRunner:
    @pytest.fixture(autouse=True)
    def clear_cache(self):
        _default_storages.clear()

    @pytest.fixture
    async def task_worker(self, use_hosted_api_server):
        return TaskWorker(
            my_test_task,
            my_test_async_task,
            context_matters,
            context_matters_async,
        )

    def test_duplicate(self):
        runner = PrefectTaskRunner()
        duplicate_runner = runner.duplicate()
        assert isinstance(duplicate_runner, PrefectTaskRunner)
        assert duplicate_runner is not runner

    def test_runner_must_be_started(self):
        runner = PrefectTaskRunner()
        with pytest.raises(RuntimeError, match="Task runner is not started"):
            runner.submit(my_test_task, {})

    async def test_submit_sync_task(
        self, events_pipeline, task_worker: TaskWorker, prefect_client: PrefectClient
    ):
        with PrefectTaskRunner() as runner:
            parameters = {"param1": 1, "param2": 2}
            future = runner.submit(my_test_task, parameters)
            assert isinstance(future, PrefectFuture)
            assert isinstance(future.task_run_id, UUID)

            task_run = await prefect_client.read_task_run(future.task_run_id)
            await task_worker.execute_task_run(task_run)
            await events_pipeline.process_events()
            updated_task_run = await prefect_client.read_task_run(future.task_run_id)
            assert updated_task_run.state.is_completed()

            assert future.result(timeout=10) == (1, 2)

    async def test_submit_async_task(
        self, events_pipeline, task_worker: TaskWorker, prefect_client: PrefectClient
    ):
        with PrefectTaskRunner() as runner:
            parameters = {"param1": 1, "param2": 2}
            future = runner.submit(my_test_async_task, parameters)
            assert isinstance(future, PrefectFuture)
            assert isinstance(future.task_run_id, UUID)

            task_run = await prefect_client.read_task_run(future.task_run_id)
            await task_worker.execute_task_run(task_run)
            await events_pipeline.process_events()
            updated_task_run = await prefect_client.read_task_run(future.task_run_id)
            assert updated_task_run.state.is_completed()

            assert future.result(timeout=10) == (1, 2)

    async def test_submit_sync_task_receives_context(
        self, events_pipeline, task_worker: TaskWorker, prefect_client: PrefectClient
    ):
        with tags("tag1", "tag2"):
            with PrefectTaskRunner() as runner:
                future = runner.submit(context_matters, {})
                assert isinstance(future, PrefectFuture)
                assert isinstance(future.task_run_id, UUID)

                task_run = await prefect_client.read_task_run(future.task_run_id)
                await task_worker.execute_task_run(task_run)
                await events_pipeline.process_events()
                updated_task_run = await prefect_client.read_task_run(
                    future.task_run_id
                )
                assert updated_task_run.state.is_completed()

                assert future.result(timeout=10) == {"tag1", "tag2"}

    async def test_submit_async_task_receives_context(
        self, events_pipeline, task_worker: TaskWorker, prefect_client: PrefectClient
    ):
        with tags("tag1", "tag2"):
            with PrefectTaskRunner() as runner:
                future = runner.submit(context_matters_async, {})
                assert isinstance(future, PrefectFuture)
                assert isinstance(future.task_run_id, UUID)

                task_run = await prefect_client.read_task_run(future.task_run_id)
                await task_worker.execute_task_run(task_run)
                await events_pipeline.process_events()
                updated_task_run = await prefect_client.read_task_run(
                    future.task_run_id
                )
                assert updated_task_run.state.is_completed()

                assert future.result(timeout=10) == {"tag1", "tag2"}

    async def test_map_sync_task(self, events_pipeline, prefect_client: PrefectClient):
        with PrefectTaskRunner() as runner:
            parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
            futures = runner.map(my_test_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)

            for future in futures:
                task_run = await prefect_client.read_task_run(future.task_run_id)
                await TaskWorker(my_test_task).execute_task_run(task_run)

            await events_pipeline.process_events()

            for future in futures:
                updated_task_run = await prefect_client.read_task_run(
                    future.task_run_id
                )
                assert updated_task_run.state.is_completed()

            results = [future.result(timeout=10) for future in futures]
            assert results == [(1, 4), (2, 5), (3, 6)]

    async def test_map_async_task(
        self, events_pipeline, task_worker: TaskWorker, prefect_client: PrefectClient
    ):
        with PrefectTaskRunner() as runner:
            parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
            futures = runner.map(my_test_async_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)

            for future in futures:
                task_run = await prefect_client.read_task_run(future.task_run_id)
                await task_worker.execute_task_run(task_run)

            await events_pipeline.process_events()

            for future in futures:
                updated_task_run = await prefect_client.read_task_run(
                    future.task_run_id
                )
                assert updated_task_run.state.is_completed()

            results = [future.result(timeout=10) for future in futures]
            assert results == [(1, 4), (2, 5), (3, 6)]

    async def test_map_sync_task_with_context(
        self, events_pipeline, prefect_client: PrefectClient
    ):
        with tags("tag1", "tag2"):
            with PrefectTaskRunner() as runner:
                parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
                futures = runner.map(context_matters, parameters)
                assert isinstance(futures, Iterable)
                assert all(isinstance(future, PrefectFuture) for future in futures)
                assert all(isinstance(future.task_run_id, UUID) for future in futures)

            for future in futures:
                task_run = await prefect_client.read_task_run(future.task_run_id)
                await TaskWorker(context_matters).execute_task_run(task_run)

            await events_pipeline.process_events()

            for future in futures:
                updated_task_run = await prefect_client.read_task_run(
                    future.task_run_id
                )
                assert updated_task_run.state.is_completed()

                results = [future.result(timeout=10) for future in futures]
                assert results == [{"tag1", "tag2"}] * 3

    async def test_map_async_task_with_context(
        self, events_pipeline, task_worker: TaskWorker, prefect_client: PrefectClient
    ):
        with tags("tag1", "tag2"):
            with PrefectTaskRunner() as runner:
                parameters = {"param1": [1, 2, 3], "param2": [4, 5, 6]}
                futures = runner.map(context_matters_async, parameters)
                assert isinstance(futures, Iterable)
                assert all(isinstance(future, PrefectFuture) for future in futures)
                assert all(isinstance(future.task_run_id, UUID) for future in futures)

                for future in futures:
                    task_run = await prefect_client.read_task_run(future.task_run_id)
                    await task_worker.execute_task_run(task_run)

                await events_pipeline.process_events()

                for future in futures:
                    updated_task_run = await prefect_client.read_task_run(
                        future.task_run_id
                    )
                    assert updated_task_run.state.is_completed()

                results = [future.result(timeout=10) for future in futures]
                assert results == [{"tag1", "tag2"}] * 3

    async def test_map_with_future_resolved_to_list(
        self, events_pipeline, prefect_client: PrefectClient
    ):
        with PrefectTaskRunner() as runner:
            future = MockFuture(data=[1, 2, 3])
            parameters = {"param1": future, "param2": future}
            futures = runner.map(my_test_task, parameters)
            assert isinstance(futures, Iterable)
            assert all(isinstance(future, PrefectFuture) for future in futures)
            assert all(isinstance(future.task_run_id, UUID) for future in futures)

            for future in futures:
                task_run = await prefect_client.read_task_run(future.task_run_id)
                await TaskWorker(my_test_task).execute_task_run(task_run)

            await events_pipeline.process_events()

            for future in futures:
                updated_task_run = await prefect_client.read_task_run(
                    future.task_run_id
                )
                assert updated_task_run.state.is_completed()

            results = [future.result(timeout=10) for future in futures]
            assert results == [(1, 1), (2, 2), (3, 3)]
