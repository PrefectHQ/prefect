import asyncio
import gc
import os
import threading
import time
import weakref
from pathlib import Path
from typing import Generator, List
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import cloudpickle
import dask
import dask.dataframe as dd
import distributed
import pandas as pd
import pytest
from distributed import LocalCluster
from distributed.deploy.cluster import Status
from distributed.scheduler import KilledWorker
from prefect_dask import DaskTaskRunner
from prefect_dask.client import PrefectDaskClient
from prefect_dask.task_runners import PrefectDaskFuture, _CrashReconciler

from prefect import flow, task
from prefect.assets import Asset, materialize
from prefect.client.orchestration import SyncPrefectClient, get_client
from prefect.client.schemas.objects import StateDetails
from prefect.context import (
    FlowRunContext,
    SettingsContext,
    TaskRunContext,
    get_run_context,
)
from prefect.exceptions import ObjectNotFound
from prefect.futures import as_completed
from prefect.results import ResultStore
from prefect.server.schemas.states import StateType
from prefect.states import Completed, Running, State, get_state_exception
from prefect.utilities.asyncutils import run_coro_as_sync


@pytest.fixture(scope="module")
def cluster() -> Generator[distributed.LocalCluster, None, None]:
    with distributed.LocalCluster(dashboard_address=None) as cluster:
        yield cluster


@pytest.fixture
def dask_task_runner_with_existing_cluster(cluster: distributed.LocalCluster):  # noqa
    """
    Generate a dask task runner that's connected to a local cluster
    """
    yield DaskTaskRunner(cluster=cluster)


@pytest.fixture
def dask_task_runner_with_existing_cluster_address(cluster: distributed.LocalCluster):  # noqa
    """
    Generate a dask task runner that's connected to a local cluster
    """
    with distributed.Client(cluster) as client:
        address = client.scheduler.address
        yield DaskTaskRunner(address=address)


@pytest.fixture
def dask_task_runner_with_process_pool():  # noqa
    yield DaskTaskRunner(cluster_kwargs={"processes": True, "dashboard_address": None})


@pytest.fixture
def dask_task_runner_with_thread_pool():  # noqa
    yield DaskTaskRunner(cluster_kwargs={"processes": False, "dashboard_address": None})


@pytest.fixture
def default_dask_task_runner():  # noqa
    yield DaskTaskRunner(
        cluster_kwargs={
            "dashboard_address": None,  # Prevent port conflicts
        }
    )


class TestDaskTaskRunner:
    @pytest.fixture(
        params=[
            default_dask_task_runner,
            # Existing cluster works outside of tests, but fails with serialization errors in tests
            # dask_task_runner_with_existing_cluster, :TODO Fix serialization errors in these tests
            dask_task_runner_with_existing_cluster_address,
            dask_task_runner_with_process_pool,
            dask_task_runner_with_thread_pool,
        ]
    )
    def task_runner(
        self, request: pytest.FixtureRequest
    ) -> Generator[DaskTaskRunner, None, None]:
        fixture_name = request.param._fixture_function.__name__
        yield request.getfixturevalue(fixture_name)

    async def test_duplicate(self, task_runner: DaskTaskRunner):
        new = task_runner.duplicate()
        assert new == task_runner
        assert new is not task_runner

    def test_cancel_all_cancels_prefect_futures(self):
        client = object.__new__(distributed.Client)
        future = MagicMock()
        client._prefect_futures = weakref.WeakSet([future])
        client._prefect_futures_lock = threading.Lock()
        client.cancel = MagicMock()

        PrefectDaskClient.cancel_all(client)

        client.cancel.assert_called_once_with([future], force=True)

    def test_prefect_futures_are_weakly_tracked(self):
        @task
        def add_one(x: int) -> int:
            return x + 1

        with (
            distributed.LocalCluster(
                processes=False, dashboard_address=None, n_workers=0
            ) as cluster,
            PrefectDaskClient(cluster) as client,
        ):
            future = client.submit(add_one, 1)
            assert future in client._prefect_futures

            future_ref = weakref.ref(future)
            del future
            gc.collect()

            assert future_ref() is None
            assert len(client._prefect_futures) == 0

    def test_cancel_all_unwinds_runner_exit_stack(self):
        task_runner = DaskTaskRunner()
        task_runner._client = MagicMock()
        task_runner._exit_stack = MagicMock()

        task_runner.cancel_all()

        task_runner._client.cancel_all.assert_called_once_with()
        task_runner._exit_stack.pop_all.assert_called_once_with()
        task_runner._exit_stack.pop_all.return_value.close.assert_called_once_with()

    def test_cancel_all_closes_ephemeral_cluster(self):
        task_runner = DaskTaskRunner(
            cluster_kwargs={
                "processes": False,
                "dashboard_address": None,
                "n_workers": 0,
            }
        )

        with task_runner:
            assert task_runner.client is not None
            cluster = task_runner._cluster
            task_runner.cancel_all()

        assert cluster is not None
        assert cluster.status == Status.closed

    def test_cancel_all_preserves_external_cluster(self):
        with LocalCluster(
            processes=False, dashboard_address=None, n_workers=0
        ) as cluster:
            task_runner = DaskTaskRunner(cluster=cluster)

            with task_runner:
                assert task_runner.client is not None
                task_runner.cancel_all()

            assert cluster.status == Status.running

    def test_cancel_all_generates_performance_report(self, tmp_path):
        report_path = tmp_path / "dask-report.html"
        task_runner = DaskTaskRunner(
            cluster_kwargs={
                "processes": False,
                "dashboard_address": None,
                "n_workers": 0,
            },
            performance_report_path=str(report_path),
        )

        @task
        def add_one(x: int) -> int:
            return x + 1

        with task_runner:
            task_runner.submit(add_one, parameters={"x": 1})
            task_runner.cancel_all()

        assert report_path.exists()
        assert "Dask Performance Report" in report_path.read_text()

    async def test_successful_flow_run(self, task_runner: DaskTaskRunner):
        @task
        def task_a():
            return "a"

        @task
        def task_b():
            return "b"

        @task
        def task_c(b: str):
            return b + "c"

        @flow(version="test", task_runner=task_runner)
        def test_flow():
            a = task_a.submit()
            b = task_b.submit()
            c = task_c.submit(b)
            return a, b, c

        a, b, c = test_flow()
        assert await a.result() == "a"
        assert await b.result() == "b"
        assert await c.result() == "bc"

    async def test_failing_flow_run(self, task_runner: DaskTaskRunner):
        @task
        def task_a():
            raise RuntimeError("This task fails!")

        @task
        def task_b():
            raise ValueError("This task fails and passes data downstream!")

        @task
        def task_c(b: str):
            # This task attempts to use the upstream data and should fail too
            return b + "c"

        @flow(version="test", task_runner=task_runner)
        def test_flow():
            a = task_a.submit()
            b = task_b.submit()
            c = task_c.submit(b)
            d = task_c.submit(c)

            return a, b, c, d

        state = test_flow(return_state=True)

        assert state.is_failed()
        result = await state.result(raise_on_failure=False)
        a, b, c, d = result
        with pytest.raises(RuntimeError, match="This task fails!"):
            await a.result()
        with pytest.raises(
            ValueError, match="This task fails and passes data downstream"
        ):
            await b.result()

        assert c.is_pending()
        assert c.name == "NotReady"
        assert (
            f"Upstream task run '{b.state_details.task_run_id}' did not reach a"
            " 'COMPLETED' state" in c.message
        )

        assert d.is_pending()
        assert d.name == "NotReady"
        assert (
            f"Upstream task run '{c.state_details.task_run_id}' did not reach a"
            " 'COMPLETED' state" in d.message
        )

    async def test_async_tasks(self, task_runner):
        @task
        async def task_a():
            return "a"

        @task
        async def task_b():
            return "b"

        @task
        async def task_c(b):
            return b + "c"

        @flow(version="test", task_runner=task_runner)
        async def test_flow():
            a = task_a.submit()
            b = task_b.submit()
            c = task_c.submit(b)
            return a, b, c

        a, b, c = await test_flow()
        assert await a.result() == "a"
        assert await b.result() == "b"
        assert await c.result() == "bc"

    async def test_submit_and_wait(self, task_runner):
        @task
        async def task_a():
            return "a"

        async def fake_orchestrate_task_run(example_kwarg):
            return State(
                type=StateType.COMPLETED,
                data=example_kwarg,
            )

        with task_runner:
            future = task_runner.submit(task_a, parameters={}, wait_for=[])
            future.wait()
            state = future.state
            assert await state.result() == "a"

    async def test_async_task_timeout(self, task_runner: DaskTaskRunner):
        @task(timeout_seconds=0.1)
        async def my_timeout_task():
            await asyncio.sleep(2)
            return 42

        @task
        async def my_dependent_task(task_res):
            return 1764

        @task
        async def my_independent_task():
            return 74088

        @flow(version="test", task_runner=task_runner)
        async def test_flow():
            a = my_timeout_task.submit()
            b = my_dependent_task.submit(a)
            c = my_independent_task.submit()

            return a, b, c

        state = await test_flow(return_state=True)

        assert state.is_failed()
        ax, bx, cx = await state.result(raise_on_failure=False)
        assert ax.type == StateType.FAILED
        assert bx.type == StateType.PENDING
        assert cx.type == StateType.COMPLETED

    async def test_sync_task_timeout(self, task_runner):
        @task(timeout_seconds=1)
        def my_timeout_task():
            time.sleep(2)
            return 42

        @task
        def my_dependent_task(task_res):
            return 1764

        @task
        def my_independent_task():
            return 74088

        @flow(version="test", task_runner=task_runner)
        def test_flow():
            a = my_timeout_task.submit()
            b = my_dependent_task.submit(a)
            c = my_independent_task.submit()

            return a, b, c

        state = test_flow(return_state=True)

        assert state.is_failed()
        ax, bx, cx = await state.result(raise_on_failure=False)
        assert ax.type == StateType.FAILED
        assert bx.type == StateType.PENDING
        assert cx.type == StateType.COMPLETED

    def test_as_completed_yields_correct_order(self, task_runner):
        @task
        def sleep_task(seconds):
            time.sleep(seconds)
            return seconds

        timings = [1, 5, 10]
        with task_runner:
            done_futures = []
            futures = [
                task_runner.submit(
                    sleep_task, parameters={"seconds": seconds}, wait_for=[]
                )
                for seconds in reversed(timings)
            ]
            for future in as_completed(futures=futures):
                done_futures.append(future.result())
            assert done_futures == timings

    async def test_wait_captures_exceptions_as_crashed_state(self, task_runner):
        """
        Dask wraps the exception, interrupts will result in "Cancelled" tasks
        or "Killed" workers while normal errors will result in the raw error with Dask.
        We care more about the crash detection and
        lack of re-raise here than the equality of the exception.
        """
        if "processes" in task_runner.cluster_kwargs:
            pytest.skip("This will abort the run for a Dask cluster using processes.")

        @task
        def task_a():
            raise KeyboardInterrupt()

        with task_runner:
            future = task_runner.submit(
                task=task_a,
                parameters={},
                wait_for=[],
            )

            future.wait()
            assert future.state.type == StateType.CRASHED

    def test_dask_task_key_has_prefect_task_name(self):
        task_runner = DaskTaskRunner()

        @task
        def my_task():
            return 1

        futures: list[PrefectDaskFuture[int]] = []

        @flow(task_runner=task_runner)
        def my_flow():
            futures.append(my_task.submit())
            futures.append(my_task.submit())
            futures.append(my_task.submit())

        my_flow()
        # ensure task run name is in key
        assert all(
            future.wrapped_future.key.startswith("my_task-") for future in futures
        )

    async def test_dask_cluster_adapt_is_properly_called(self):
        # mock of cluster instances with synchronous adapt method like
        # dask_kubernetes.classic.kubecluster.KubeCluster
        class MockDaskCluster(LocalCluster):
            def __init__(self, asynchronous: bool = False):
                self._adapt_called = False
                super().__init__(asynchronous=asynchronous)

            def adapt(self, **kwargs):
                self._adapt_called = True

        # mock of cluster instances with asynchronous adapt method like
        # dask_kubernetes.operator.kubecluster.KubeCluster
        class AsyncMockDaskCluster(MockDaskCluster):
            async def adapt(self, **kwargs):
                self._adapt_called = True

        for task_runner_class in [MockDaskCluster, AsyncMockDaskCluster]:
            # the adapt_kwargs argument triggers the calls to the adapt method
            task_runner = DaskTaskRunner(
                cluster_class=task_runner_class,
                adapt_kwargs={"minimum": 1, "maximum": 1},
            )
            with task_runner:
                task_runner.client  # trigger client creation
                assert task_runner._cluster._adapt_called

    def test_string_cluster_class_is_properly_instantiated(self):
        task_runner = DaskTaskRunner(cluster_class="distributed.LocalCluster")

        @task
        def test_task():
            return 42

        @flow(task_runner=task_runner)
        def test_flow():
            return test_task.submit()

        assert test_flow().result() == 42

    async def test_successful_dataframe_flow_run(self, task_runner: DaskTaskRunner):
        @task
        def task_a():
            return dd.DataFrame.from_dict(
                {"x": [1, 1, 1], "y": [2, 2, 2]}, npartitions=1
            )

        @task
        def task_b(ddf: dd.DataFrame):
            return ddf.sum()

        @task
        def task_c(ddf):
            return ddf.compute()

        @flow(version="test", task_runner=task_runner)
        def test_flow():
            a = task_a.submit()
            b = task_b.submit(a)
            c = task_c.submit(b)

            return c.result()

        result = test_flow()

        assert result.equals(pd.Series([3, 6], index=["x", "y"]))

    class TestInputArguments:
        async def test_dataclasses_can_be_passed_to_task_runners(
            self, task_runner: DaskTaskRunner
        ):
            """
            this is a regression test for https://github.com/PrefectHQ/prefect/issues/6905
            """
            from dataclasses import dataclass

            @dataclass
            class Foo:
                value: int

            @task
            def get_dataclass_values(n: int):
                return [Foo(value=i) for i in range(n)]

            @task
            def print_foo(x: Foo) -> Foo:
                print(x)
                return x

            @flow(task_runner=task_runner)
            def test_dask_flow(n: int = 3) -> List[Foo]:
                foos = get_dataclass_values(n)
                future = print_foo.submit(foos[0])
                futures = print_foo.map(foos)

                return [fut.result() for fut in futures + [future]]

            results = test_dask_flow()

            assert results == [Foo(value=i) for i in range(3)] + [Foo(value=0)]

    def test_nested_task_submission(self, task_runner):
        @task
        def nested_task():
            return "nested task"

        @task
        def parent_task():
            nested_task_future = nested_task.submit()
            assert isinstance(nested_task_future, PrefectDaskFuture)
            return nested_task_future.result()

        @flow(task_runner=task_runner)
        def umbrella_flow():
            future = parent_task.submit()
            assert isinstance(future, PrefectDaskFuture)
            return future.result()

        assert umbrella_flow() == "nested task"

    def test_state_dependencies_via_wait_for(self, task_runner):
        @task
        def task_a():
            return time.time()

        @task
        def task_b():
            return time.time()

        @flow(task_runner=task_runner)
        def test_flow() -> tuple[float, float]:
            a = task_a.submit()
            b = task_b.submit(wait_for=[a])
            return a.result(), b.result()

        a_time, b_time = test_flow()

        assert b_time > a_time, "task_b timestamp should be after task_a timestamp"

    def test_state_dependencies_via_wait_for_disparate_upstream_tasks(
        self, task_runner
    ):
        @task
        def task_a():
            return time.time()

        @task
        def task_b():
            return time.time()

        @task
        def task_c():
            return time.time()

        @flow(task_runner=task_runner)
        def test_flow() -> tuple[float, float, float]:
            a = task_a.submit()
            b = task_b.submit()
            c = task_c.submit(wait_for=[a, b])

            return a.result(), b.result(), c.result()

        a_time, b_time, c_time = test_flow()

        assert c_time > a_time and c_time > b_time

    async def test_performance_report_generation(self, tmp_path):
        report_path = tmp_path / "dask-report.html"
        task_runner_with_performance_report_path = DaskTaskRunner(
            performance_report_path=str(report_path)
        )

        @task
        def task_a():
            return "a"

        @task
        def task_b():
            return "b"

        @task
        def task_c(b):
            return b + "c"

        @flow(version="test", task_runner=task_runner_with_performance_report_path)
        def test_flow():
            a = task_a.submit()
            b = task_b.submit()
            c = task_c.submit(b)
            return a, b, c

        test_flow()

        assert report_path.exists()
        report_content = report_path.read_text()
        assert "Dask Performance Report" in report_content

    async def test_assets_with_task_runner(self, task_runner):
        upstream = Asset(key="s3://data/dask_raw")
        downstream = Asset(key="s3://data/dask_processed")

        @materialize(upstream)
        async def extract():
            return {"rows": 50}

        @materialize(downstream)
        async def load(d):
            return {"rows": d["rows"] * 2}

        @flow(version="test", task_runner=task_runner)
        async def pipeline():
            run_context = get_run_context()
            raw_data = extract.submit()
            processed = load.submit(raw_data)
            processed.wait()
            return run_context.flow_run.id

        flow_run_id = await pipeline()

        async with get_client() as client:
            for i in range(5):
                response = await client._client.post(
                    "/events/filter",
                    json={
                        "filter": {
                            "event": {"prefix": ["prefect.asset."]},
                            "related": {"id": [f"prefect.flow-run.{flow_run_id}"]},
                        },
                    },
                )
                response.raise_for_status()
                data = response.json()
                asset_events = data.get("events", [])
                if len(asset_events) >= 3:
                    break
                # give a little more time for
                # server to process events
                await asyncio.sleep(2)
            else:
                raise RuntimeError("Unable to get any events from server!")

        assert len(asset_events) == 3

        upstream_events = [
            e
            for e in asset_events
            if e.get("resource", {}).get("prefect.resource.id") == upstream.key
        ]
        downstream_events = [
            e
            for e in asset_events
            if e.get("resource", {}).get("prefect.resource.id") == downstream.key
        ]

        # Should have 2 events for upstream (1 materialization, 1 reference)
        assert len(upstream_events) == 2
        assert len(downstream_events) == 1

        # Separate upstream events by type
        upstream_mat_events = [
            e
            for e in upstream_events
            if e["event"] == "prefect.asset.materialization.succeeded"
        ]
        upstream_ref_events = [
            e for e in upstream_events if e["event"] == "prefect.asset.referenced"
        ]

        assert len(upstream_mat_events) == 1
        assert len(upstream_ref_events) == 1

        upstream_mat_event = upstream_mat_events[0]
        upstream_ref_event = upstream_ref_events[0]
        downstream_event = downstream_events[0]

        # confirm upstream materialization event
        assert upstream_mat_event["event"] == "prefect.asset.materialization.succeeded"
        assert upstream_mat_event["resource"]["prefect.resource.id"] == upstream.key

        # confirm upstream reference event
        assert upstream_ref_event["event"] == "prefect.asset.referenced"
        assert upstream_ref_event["resource"]["prefect.resource.id"] == upstream.key

        # confirm downstream events
        assert downstream_event["event"] == "prefect.asset.materialization.succeeded"
        assert downstream_event["resource"]["prefect.resource.id"] == downstream.key
        related_assets = [
            r
            for r in downstream_event["related"]
            if r.get("prefect.resource.role") == "asset"
        ]
        assert len(related_assets) == 1
        assert related_assets[0]["prefect.resource.id"] == upstream.key


def _wait_for_task_run_running(task_run_id: UUID, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    with get_client(sync_client=True) as client:
        while time.monotonic() < deadline:
            try:
                task_run = client.read_task_run(task_run_id=task_run_id)
                if task_run.state and task_run.state.type == StateType.RUNNING:
                    return
            except ObjectNotFound:
                pass
            time.sleep(0.05)
    raise TimeoutError(
        f"Task run {task_run_id} did not reach RUNNING within {timeout}s"
    )


@task
def _kill_worker_after_running() -> str:
    ctx = TaskRunContext.get()
    assert ctx is not None and ctx.task_run is not None
    _wait_for_task_run_running(ctx.task_run.id)
    os._exit(1)


class TestDaskWorkerCrashHandling:
    async def test_unconsumed_future_marks_task_run_crashed_when_worker_dies(self):
        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def test_flow() -> UUID:
                future = _kill_worker_after_running.submit()
                deadline = time.monotonic() + 15.0
                while not future.wrapped_future.done() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert future.wrapped_future.status == "error"
                # Intentionally return without calling wait(), result(), or state.
                return future.task_run_id

            task_run_id = test_flow()

        async with get_client() as client:
            task_run = await client.read_task_run(task_run_id=task_run_id)
            crashed_events: list[dict[str, object]] = []
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                response = await client._client.post(
                    "/events/filter",
                    json={
                        "filter": {
                            "event": {"name": ["prefect.task-run.Crashed"]},
                            "resource": {
                                "id": [f"prefect.task-run.{task_run_id}"],
                            },
                        }
                    },
                )
                response.raise_for_status()
                crashed_events = response.json().get("events", [])
                if crashed_events:
                    break
                await asyncio.sleep(0.1)

        assert task_run.state is not None
        assert task_run.state.type == StateType.CRASHED
        assert task_run.state.message is not None
        assert "KilledWorker" in task_run.state.message
        assert len(crashed_events) == 1
        assert crashed_events[0]["event"] == "prefect.task-run.Crashed"

    def test_wait_and_state_surface_killed_worker_exception(self):
        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def test_flow() -> tuple[State, object]:
                future = _kill_worker_after_running.submit()
                future.wait()
                state = future.state
                result_exc = future.result(raise_on_failure=False)
                return state, result_exc

            state, result_exc = test_flow()

        assert state.type == StateType.CRASHED
        assert isinstance(get_state_exception(state, _sync=True), KilledWorker)
        assert isinstance(result_exc, KilledWorker)

    def test_completed_task_is_not_overwritten_on_subsequent_crash_report(self):
        @task
        def succeed() -> str:
            return "ok"

        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def test_flow() -> UUID:
                future = succeed.submit()
                assert future.result() == "ok"
                return future.task_run_id

            completed_id = test_flow()

        with DaskTaskRunner() as runner:
            reconciler = _CrashReconciler(
                task_run_id=completed_id,
                dask_future=MagicMock(),
                future_ref=weakref.ref(
                    PrefectDaskFuture(
                        task_run_id=completed_id,
                        wrapped_future=MagicMock(),
                    )
                ),
                pending_reconcilers=runner._pending_reconcilers,
                task=succeed,
                settings_context=SettingsContext.get(),
                flow_run_context=None,
                runner_logger=runner.logger,
            )
            reconciler.reconcile(RuntimeError("late worker loss"))
            assert reconciler._done_event.is_set()

        with get_client(sync_client=True) as client:
            task_run = client.read_task_run(task_run_id=completed_id)

        assert task_run.state is not None
        assert task_run.state.type == StateType.COMPLETED

    def test_standalone_future_wait_and_result_handle_dask_exceptions(self):
        wrapped_timeout = MagicMock(spec=distributed.Future)
        wrapped_timeout.result.side_effect = distributed.TimeoutError("timed out")
        timeout_future: PrefectDaskFuture[None] = PrefectDaskFuture(
            task_run_id=uuid4(),
            wrapped_future=wrapped_timeout,
        )
        timeout_future.wait(timeout=0.01)
        assert timeout_future._final_state is None
        with pytest.raises(TimeoutError, match="did not complete within"):
            timeout_future.result(timeout=0.01)

        wrapped_cancelled = MagicMock(spec=distributed.Future)
        wrapped_cancelled.cancelled.return_value = True
        wrapped_cancelled.result.side_effect = distributed.CancelledError("cancelled")
        cancelled_future: PrefectDaskFuture[None] = PrefectDaskFuture(
            task_run_id=uuid4(),
            wrapped_future=wrapped_cancelled,
        )
        cancelled_future.wait()
        assert cancelled_future._final_state is None
        with pytest.raises(distributed.CancelledError):
            cancelled_future.result()

        wrapped_error = MagicMock(spec=distributed.Future)
        wrapped_error.cancelled.return_value = False
        wrapped_error.done.return_value = True
        wrapped_error.status = "error"
        boom = RuntimeError("scheduler error")
        wrapped_error.exception.return_value = boom
        wrapped_error.result.side_effect = boom
        error_future: PrefectDaskFuture[None] = PrefectDaskFuture(
            task_run_id=uuid4(),
            wrapped_future=wrapped_error,
        )
        error_future.wait()
        assert error_future.state.type == StateType.CRASHED
        assert get_state_exception(error_future.state, _sync=True) is boom
        assert error_future.result(raise_on_failure=False) is boom
        with pytest.raises(RuntimeError, match="scheduler error"):
            error_future.result(raise_on_failure=True)

    def test_cancelled_dask_future_does_not_report_crash(self):
        dask_future = MagicMock(spec=distributed.Future)
        dask_future.cancelled.return_value = True
        dask_future.status = "cancelled"

        @task
        def dummy() -> None:
            return None

        with DaskTaskRunner() as runner:
            real_executor = runner._crash_executor
            mock_executor = MagicMock()
            runner._crash_executor = mock_executor
            task_run_id = uuid4()
            reconciler = _CrashReconciler(
                task_run_id=task_run_id,
                dask_future=dask_future,
                future_ref=weakref.ref(
                    PrefectDaskFuture(
                        task_run_id=task_run_id, wrapped_future=dask_future
                    )
                ),
                pending_reconcilers=runner._pending_reconcilers,
                task=dummy,
                settings_context=SettingsContext.get(),
                flow_run_context=None,
                runner_logger=runner.logger,
            )
            runner._pending_reconcilers[task_run_id] = reconciler
            try:
                runner._on_dask_future_done(
                    dask_future=dask_future,
                    reconciler=reconciler,
                )
            finally:
                runner._crash_executor = real_executor
            assert reconciler._done_event.is_set()
            mock_executor.submit.assert_not_called()

    def test_prefect_dask_future_and_runner_are_picklable(self):
        task_run_id = uuid4()
        stub_future: PrefectDaskFuture[None] = PrefectDaskFuture(
            task_run_id=task_run_id,
            wrapped_future="stub",  # type: ignore[arg-type]
        )
        stub_future._reconciler = _CrashReconciler(
            task_run_id=task_run_id,
            dask_future=MagicMock(),
            future_ref=weakref.ref(stub_future),
            pending_reconcilers={},
            task=MagicMock(),
            settings_context=None,
            flow_run_context=None,
            runner_logger=MagicMock(),
        )
        restored = cloudpickle.loads(cloudpickle.dumps(stub_future))
        assert restored.task_run_id == stub_future.task_run_id
        assert restored._reconciler is None

        with DaskTaskRunner() as runner:
            restored_runner = cloudpickle.loads(cloudpickle.dumps(runner))
            assert restored_runner._crash_executor is None
            assert restored_runner._pending_reconcilers == {}

    def test_done_callback_waiting_on_crashing_task_does_not_deadlock(self):
        @task
        def succeed() -> str:
            return "ok"

        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def test_flow() -> tuple[UUID, State, list[object], list[str]]:
                callback_done = threading.Event()
                callback_results: list[object] = []
                callback_threads: list[str] = []

                fut_a = succeed.submit()
                fut_b = _kill_worker_after_running.submit()

                def on_a_done(_: object) -> None:
                    callback_threads.append(threading.current_thread().name)
                    try:
                        callback_results.append(fut_b.result(raise_on_failure=False))
                    finally:
                        callback_done.set()

                fut_a.add_done_callback(on_a_done)
                assert callback_done.wait(timeout=15.0)
                return (
                    fut_b.task_run_id,
                    fut_b.state,
                    callback_results,
                    callback_threads,
                )

            task_run_id, fut_state, callback_results, callback_threads = test_flow()

        assert callback_threads and callback_threads[0].startswith(
            "Dask-Callback-Thread"
        )
        assert len(callback_results) == 1
        assert isinstance(callback_results[0], KilledWorker)
        assert fut_state.type == StateType.CRASHED
        with get_client(sync_client=True) as client:
            task_run = client.read_task_run(task_run_id=task_run_id)
        assert task_run.state is not None
        assert task_run.state.type == StateType.CRASHED

    def test_teardown_reconciles_errored_futures_when_callback_thread_is_busy(self):
        cb_started = threading.Event()
        cb_gate = threading.Event()

        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):
            try:
                with distributed.Client(cluster) as raw_client:
                    blocker = raw_client.submit(lambda: None)
                    blocker.result()

                    def hold_callback_thread(_: object) -> None:
                        cb_started.set()
                        cb_gate.wait(timeout=15.0)

                    blocker.add_done_callback(hold_callback_thread)
                    assert cb_started.wait(timeout=5.0)

                    @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
                    def test_flow() -> UUID:
                        future = _kill_worker_after_running.submit()
                        deadline = time.monotonic() + 15.0
                        while (
                            not future.wrapped_future.done()
                            and time.monotonic() < deadline
                        ):
                            time.sleep(0.05)
                        assert future.wrapped_future.status == "error"
                        return future.task_run_id

                    task_run_id = test_flow()

                # Even while Dask's callback thread is still blocked, runner exit
                # must already have reconciled the errored future to Crashed.
                with get_client(sync_client=True) as client:
                    task_run = client.read_task_run(task_run_id=task_run_id)

                assert task_run.state is not None
                assert task_run.state.type == StateType.CRASHED
            finally:
                cb_gate.set()

    def test_async_flow_under_run_coro_as_sync_does_not_deadlock_on_worker_crash(self):
        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            async def async_flow() -> tuple[UUID, UUID, object]:
                consumed_future = _kill_worker_after_running.submit()
                deadline = time.monotonic() + 15.0
                while (
                    not consumed_future.wrapped_future.done()
                    and time.monotonic() < deadline
                ):
                    await asyncio.sleep(0.05)

                # Wait until the Dask callback claims reconciliation so .result()
                # blocks RunSyncEventLoopThread while _crash_executor converts state.
                reconciler = consumed_future._reconciler
                assert reconciler is not None
                while not reconciler._claimed and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)

                result_exc = consumed_future.result(raise_on_failure=False)
                unconsumed_future = _kill_worker_after_running.submit()
                while (
                    not unconsumed_future.wrapped_future.done()
                    and time.monotonic() < deadline
                ):
                    await asyncio.sleep(0.05)

                return (
                    consumed_future.task_run_id,
                    unconsumed_future.task_run_id,
                    result_exc,
                )

            consumed_id, unconsumed_id, result_exc = run_coro_as_sync(async_flow())

        assert isinstance(result_exc, KilledWorker)
        with get_client(sync_client=True) as client:
            consumed_run = client.read_task_run(task_run_id=consumed_id)
            unconsumed_run = client.read_task_run(task_run_id=unconsumed_id)

        assert consumed_run.state is not None
        assert consumed_run.state.type == StateType.CRASHED
        assert unconsumed_run.state is not None
        assert unconsumed_run.state.type == StateType.CRASHED

    def test_reconcile_retries_transient_object_not_found_during_event_ingestion(
        self, monkeypatch
    ):
        @flow
        def parent_flow() -> UUID:
            return get_run_context().flow_run.id

        flow_run_id = parent_flow()

        @task
        def sample_task() -> None:
            return None

        with get_client(sync_client=True) as client:
            task_run = client.create_task_run(
                task=sample_task,
                flow_run_id=flow_run_id,
                dynamic_key="delayed-ingestion-test",
                state=Running(),
            )

        real_read_task_run = SyncPrefectClient.read_task_run
        attempts = 0

        def flaky_read_task_run(self, task_run_id: UUID):
            nonlocal attempts
            if task_run_id == task_run.id:
                attempts += 1
                if attempts < 3:
                    raise ObjectNotFound(http_exc=Exception("not ingested yet"))
            return real_read_task_run(self, task_run_id=task_run_id)

        monkeypatch.setattr(SyncPrefectClient, "read_task_run", flaky_read_task_run)
        monkeypatch.setattr(
            _CrashReconciler, "_OBJECT_NOT_FOUND_RETRY_DELAYS", (0.01, 0.01, 0.01)
        )
        monkeypatch.setattr(
            _CrashReconciler, "_FINAL_STATE_SETTLE_DELAYS", (0.01, 0.01)
        )

        with DaskTaskRunner() as runner:
            reconciler = _CrashReconciler(
                task_run_id=task_run.id,
                dask_future=MagicMock(),
                future_ref=weakref.ref(
                    PrefectDaskFuture(
                        task_run_id=task_run.id,
                        wrapped_future=MagicMock(),
                    )
                ),
                pending_reconcilers=runner._pending_reconcilers,
                task=sample_task,
                settings_context=SettingsContext.get(),
                flow_run_context=None,
                runner_logger=runner.logger,
            )
            reconciler.reconcile(RuntimeError("worker lost before ingestion"))

        assert attempts == 5
        with get_client(sync_client=True) as client:
            updated_run = client.read_task_run(task_run_id=task_run.id)
        assert updated_run.state is not None
        assert updated_run.state.type == StateType.CRASHED

    def test_fallback_crashed_state_preserves_task_identity_and_allows_flow_retry(
        self, monkeypatch
    ):
        task_run_id = uuid4()
        flow_run_id = uuid4()
        broken_wrapped = MagicMock()
        broken_wrapped.cancelled.return_value = False
        broken_wrapped.done.return_value = True
        broken_wrapped.status = "error"
        broken_wrapped.result.side_effect = RuntimeError("worker lost")

        deserialized_future = cloudpickle.loads(
            cloudpickle.dumps(
                PrefectDaskFuture(
                    task_run_id=task_run_id,
                    wrapped_future=MagicMock(),
                    _flow_run_id=flow_run_id,
                )
            )
        )
        deserialized_future._wrapped_future = broken_wrapped
        deserialized_future.wait()

        assert deserialized_future._final_state is not None
        assert deserialized_future._final_state.type == StateType.CRASHED
        assert deserialized_future._final_state.state_details.task_run_id == task_run_id
        assert deserialized_future._final_state.state_details.flow_run_id == flow_run_id
        assert isinstance(
            get_state_exception(deserialized_future._final_state), RuntimeError
        )

        # Returning a future whose API reconciliation returned None must still
        # resolve the parent flow to Failed (retriable) rather than Crashed.
        monkeypatch.setattr(
            _CrashReconciler, "_propose_crashed_state", lambda *a, **kw: None
        )
        attempts = {"count": 0}

        @task
        def recover_task() -> str:
            return "recovered"

        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):

            @flow(
                task_runner=DaskTaskRunner(address=cluster.scheduler_address),
                retries=1,
                retry_delay_seconds=0,
            )
            def retryable_flow():
                attempts["count"] += 1
                if attempts["count"] == 1:
                    future = _kill_worker_after_running.submit()
                    future.wait()
                    return future
                return recover_task.submit().result()

            state = retryable_flow(return_state=True)

        assert attempts["count"] == 2
        assert state.type == StateType.COMPLETED
        assert state.result() == "recovered"

    def test_completed_futures_release_captured_flow_contexts(self):
        class _LargePayload:
            pass

        @task
        def ok_task() -> int:
            return 42

        payload = _LargePayload()
        retained_futures: list[PrefectDaskFuture[int]] = []

        with LocalCluster(
            n_workers=1,
            processes=True,
            threads_per_worker=1,
            dashboard_address=None,
        ) as cluster:

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def context_flow(data: _LargePayload) -> int:
                future = ok_task.submit()
                retained_futures.append(future)
                return future.result()

            assert context_flow(payload) == 42

        completed_future = retained_futures[0]
        assert completed_future._reconciler is not None
        assert completed_future._reconciler.flow_run_context is None
        assert completed_future._reconciler.settings_context is None
        assert completed_future._reconciler.task is None
        assert completed_future._reconciler.dask_future is None
        assert completed_future._reconciler.runner_logger is None
        assert completed_future._reconciler._runner_ref is None
        assert completed_future._reconciler._pending_reconcilers == {}

        # Verify no strong reference remains from _reconciler to payload or contexts
        assert payload not in gc.get_referents(completed_future._reconciler)

        # Verify _CrashReconciler strips parameters immediately and releases copied contexts
        with DaskTaskRunner() as runner:
            flow_ctx_payload = _LargePayload()
            flow_ctx_payload_ref = weakref.ref(flow_ctx_payload)
            synthetic_ctx = FlowRunContext.model_construct(
                flow_run=None,
                flow=None,
                task_runner=runner,
                parameters={"big": flow_ctx_payload},
                run_results={},
            )
            reconciler = _CrashReconciler(
                task_run_id=uuid4(),
                dask_future=MagicMock(),
                future_ref=weakref.ref(
                    PrefectDaskFuture(
                        task_run_id=uuid4(),
                        wrapped_future=MagicMock(),
                    )
                ),
                pending_reconcilers=runner._pending_reconcilers,
                task=ok_task,
                settings_context=SettingsContext.get(),
                flow_run_context=synthetic_ctx,
                runner_logger=runner.logger,
            )
            del synthetic_ctx, flow_ctx_payload
            gc.collect()
            assert flow_ctx_payload_ref() is None
            assert reconciler.flow_run_context is not None
            copied_ctx_ref = weakref.ref(reconciler.flow_run_context)
            reconciler.cancel()
            gc.collect()
            assert reconciler.flow_run_context is None
            assert copied_ctx_ref() is None

    def test_timed_future_waits_bound_slow_reconciliation(self, monkeypatch):
        cb_started = threading.Event()
        cb_gate = threading.Event()
        reconcile_started = threading.Event()
        api_gate = threading.Event()
        slow_calls: list[UUID] = []
        original_propose = _CrashReconciler._propose_crashed_state

        def slow_propose(self, *args, **kwargs):
            slow_calls.append(self.task_run_id)
            reconcile_started.set()
            api_gate.wait(timeout=1.5)
            return original_propose(self, *args, **kwargs)

        monkeypatch.setattr(_CrashReconciler, "_propose_crashed_state", slow_propose)

        try:
            with (
                dask.config.set({"distributed.scheduler.allowed-failures": 0}),
                LocalCluster(
                    n_workers=1,
                    processes=True,
                    threads_per_worker=1,
                    dashboard_address=None,
                ) as cluster,
            ):
                with distributed.Client(cluster.scheduler_address) as blocker_client:
                    blocker = blocker_client.submit(lambda: None)

                    def hold_callback_thread(_: object) -> None:
                        cb_started.set()
                        cb_gate.wait(timeout=15.0)

                    blocker.add_done_callback(hold_callback_thread)
                    assert cb_started.wait(timeout=5.0)

                    @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
                    def timed_flow() -> tuple[float, float, UUID, UUID, bool]:
                        wait_future = _kill_worker_after_running.submit()
                        deadline = time.monotonic() + 15.0
                        while (
                            not wait_future.wrapped_future.done()
                            and time.monotonic() < deadline
                        ):
                            time.sleep(0.05)

                        t0 = time.monotonic()
                        wait_future.wait(timeout=0)
                        wait_elapsed = time.monotonic() - t0

                        result_future = _kill_worker_after_running.submit()
                        deadline = time.monotonic() + 15.0
                        while (
                            not result_future.wrapped_future.done()
                            and time.monotonic() < deadline
                        ):
                            time.sleep(0.05)

                        t1 = time.monotonic()
                        raised_killed_worker = False
                        try:
                            result_future.result(timeout=0.05)
                        except KilledWorker:
                            raised_killed_worker = True
                        result_elapsed = time.monotonic() - t1

                        assert wait_future._final_state is not None
                        assert (
                            wait_future._final_state.state_details.task_run_id
                            == wait_future.task_run_id
                        )
                        assert result_future._final_state is not None
                        assert (
                            result_future._final_state.state_details.task_run_id
                            == result_future.task_run_id
                        )

                        return (
                            wait_elapsed,
                            result_elapsed,
                            wait_future.task_run_id,
                            result_future.task_run_id,
                            raised_killed_worker,
                        )

                    (
                        wait_elapsed,
                        result_elapsed,
                        wait_id,
                        result_id,
                        raised_killed_worker,
                    ) = timed_flow()

                assert raised_killed_worker
                assert wait_elapsed < 0.5
                assert result_elapsed < 0.5
                assert reconcile_started.is_set()
                assert set(slow_calls) >= {wait_id, result_id}
                with get_client(sync_client=True) as client:
                    assert client.read_task_run(wait_id).state.type == StateType.CRASHED
                    assert (
                        client.read_task_run(result_id).state.type == StateType.CRASHED
                    )
        finally:
            api_gate.set()
            cb_gate.set()

    def test_dependency_propagated_error_skips_reconciliation_for_dependents(
        self, monkeypatch
    ):
        reconcile_attempts: list[UUID] = []
        read_calls: list[UUID] = []
        original_reconcile = _CrashReconciler.reconcile
        original_read_task_run = SyncPrefectClient.read_task_run

        def track_reconcile(self, *args, **kwargs):
            reconcile_attempts.append(self.task_run_id)
            return original_reconcile(self, *args, **kwargs)

        def track_read_task_run(self, task_run_id: UUID):
            read_calls.append(task_run_id)
            return original_read_task_run(self, task_run_id=task_run_id)

        monkeypatch.setattr(_CrashReconciler, "reconcile", track_reconcile)
        monkeypatch.setattr(SyncPrefectClient, "read_task_run", track_read_task_run)

        retained_futures: list[PrefectDaskFuture[object]] = []

        @task
        def downstream_task(value: str = "") -> str:
            return value

        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def fanout_flow() -> tuple[UUID, list[UUID], list[State]]:
                upstream = _kill_worker_after_running.submit()
                dependents = [
                    downstream_task.submit(upstream),
                    downstream_task.submit(wait_for=[upstream]),
                    downstream_task.submit(upstream),
                    downstream_task.submit(wait_for=[upstream]),
                ]
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and (
                    not upstream.wrapped_future.done()
                    or not all(dep.wrapped_future.done() for dep in dependents)
                ):
                    time.sleep(0.05)

                # Consume one dependent explicitly to verify resolve() also skips API calls
                dependents[0].wait()
                dep_states = [dep.state for dep in dependents]
                retained_futures.extend([upstream, *dependents])
                return (
                    upstream.task_run_id,
                    [dep.task_run_id for dep in dependents],
                    dep_states,
                )

            upstream_id, dependent_ids, dep_states = fanout_flow()

        with get_client(sync_client=True) as client:
            upstream_run = client.read_task_run(task_run_id=upstream_id)
        assert upstream_run.state is not None
        assert upstream_run.state.type == StateType.CRASHED

        assert reconcile_attempts == [upstream_id]
        assert not (set(read_calls) & set(dependent_ids))
        for dep_id, dep_state in zip(dependent_ids, dep_states, strict=True):
            assert dep_state.type == StateType.CRASHED
            assert dep_state.state_details.task_run_id == dep_id
        for fut in retained_futures:
            assert fut._reconciler is not None
            assert fut._reconciler._upstream_futures == ()

    def test_provisional_timeout_state_is_replaced_when_reconciliation_completes(
        self, monkeypatch, tmp_path
    ):
        gate_file = str(tmp_path / "release_reconcile")

        def delayed_completed_propose(self, *args, **kwargs):
            deadline = time.monotonic() + 5.0
            while not Path(gate_file).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            return Completed(
                data="persisted",
                state_details=StateDetails(
                    task_run_id=self.task_run_id,
                    flow_run_id=self.flow_run_id,
                ),
            )

        monkeypatch.setattr(
            _CrashReconciler, "_propose_crashed_state", delayed_completed_propose
        )

        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def persisted_flow() -> PrefectDaskFuture[str]:
                future = _kill_worker_after_running.submit()
                deadline = time.monotonic() + 15.0
                while not future.wrapped_future.done() and time.monotonic() < deadline:
                    time.sleep(0.05)

                future.wait(timeout=0)
                assert future._final_state is not None
                assert future._final_state.type == StateType.CRASHED
                assert future._final_state_is_provisional is True

                Path(gate_file).write_text("release")
                assert future._reconciler is not None
                assert future._reconciler._done_event.wait(timeout=5.0)
                assert future._final_state_is_provisional is False
                assert future.state.type == StateType.COMPLETED
                assert future.result() == "persisted"
                return future

            flow_state = persisted_flow(return_state=True)

        assert flow_state.type == StateType.COMPLETED
        assert flow_state.result().result() == "persisted"

    def test_reconcile_waits_for_delayed_final_state_before_proposing_crash(
        self, monkeypatch
    ):
        @flow
        def parent_flow() -> UUID:
            return get_run_context().flow_run.id

        flow_run_id = parent_flow()

        @task
        def sample_task() -> str:
            return "late-ok"

        with get_client(sync_client=True) as client:
            task_run = client.create_task_run(
                task=sample_task,
                flow_run_id=flow_run_id,
                dynamic_key="delayed-final-state-test",
                state=Running(),
            )

        real_read_task_run = SyncPrefectClient.read_task_run
        real_set_task_run_state = SyncPrefectClient.set_task_run_state
        read_calls = 0
        crash_proposals: list[UUID] = []

        def delayed_final_read(self, task_run_id: UUID):
            nonlocal read_calls
            if task_run_id == task_run.id:
                read_calls += 1
                if read_calls == 3:
                    real_set_task_run_state(
                        self,
                        task_run_id=task_run_id,
                        state=Completed(message="late-ok"),
                        force=True,
                    )
            return real_read_task_run(self, task_run_id=task_run_id)

        def track_set_state(self, task_run_id: UUID, *args, **kwargs):
            crash_proposals.append(task_run_id)
            return real_set_task_run_state(
                self, task_run_id=task_run_id, *args, **kwargs
            )

        monkeypatch.setattr(SyncPrefectClient, "read_task_run", delayed_final_read)
        monkeypatch.setattr(SyncPrefectClient, "set_task_run_state", track_set_state)
        monkeypatch.setattr(
            _CrashReconciler, "_FINAL_STATE_SETTLE_DELAYS", (0.01, 0.01, 0.01)
        )

        fut = PrefectDaskFuture(
            task_run_id=task_run.id,
            wrapped_future=MagicMock(),
            _flow_run_id=flow_run_id,
        )
        with DaskTaskRunner() as runner:
            reconciler = _CrashReconciler(
                task_run_id=task_run.id,
                dask_future=MagicMock(),
                future_ref=weakref.ref(fut),
                pending_reconcilers=runner._pending_reconcilers,
                task=sample_task,
                settings_context=SettingsContext.get(),
                flow_run_context=None,
                runner_logger=runner.logger,
            )
            reconciler.reconcile(RuntimeError("worker lost right after completion"))

        assert read_calls == 3
        assert crash_proposals == []
        assert fut._final_state is not None
        assert fut._final_state.type == StateType.COMPLETED
        assert fut._final_state.message == "late-ok"

    def test_reconcile_respects_in_flight_terminal_event_before_proposing_crash(
        self, monkeypatch
    ):
        @flow
        def parent_flow() -> UUID:
            return get_run_context().flow_run.id

        flow_run_id = parent_flow()

        @task
        def sample_task() -> str:
            return "ok"

        with get_client(sync_client=True) as client:
            task_run = client.create_task_run(
                task=sample_task,
                flow_run_id=flow_run_id,
                dynamic_key="in-flight-event-test",
                state=Running(),
            )

        real_set_task_run_state = SyncPrefectClient.set_task_run_state
        crash_proposals: list[UUID] = []
        filter_payloads: list[dict[str, object]] = []
        store = ResultStore()
        persisted_record = store.create_result_record("event-ok")
        store.persist_result_record(persisted_record)
        event_id = uuid4()

        def track_set_state(self, task_run_id: UUID, *args, **kwargs):
            crash_proposals.append(task_run_id)
            return real_set_task_run_state(
                self, task_run_id=task_run_id, *args, **kwargs
            )

        monkeypatch.setattr(SyncPrefectClient, "set_task_run_state", track_set_state)
        monkeypatch.setattr(_CrashReconciler, "_FINAL_STATE_SETTLE_DELAYS", (0.01,))
        monkeypatch.setattr(
            _CrashReconciler, "_OBJECT_NOT_FOUND_RETRY_DELAYS", (0.01, 0.01)
        )

        with get_client(sync_client=True) as sync_client:
            client_cls = type(sync_client._client)
            real_post = client_cls.post

            def post_with_terminal_event(client_self, url, *args, **kwargs):
                if str(url).endswith("/events/filter"):
                    filter_payloads.append(kwargs.get("json", {}))
                    return MagicMock(
                        status_code=200,
                        json=lambda: {
                            "events": [
                                {
                                    "id": str(event_id),
                                    "occurred": "2099-01-01T00:00:00+00:00",
                                    "resource": {"prefect.state-type": "COMPLETED"},
                                    "payload": {
                                        "validated_state": {
                                            "type": "COMPLETED",
                                            "name": "Completed",
                                            "message": "from-event",
                                            "state_details": {
                                                "untrackable_result": False
                                            },
                                            "data": persisted_record.metadata.model_dump(
                                                mode="json"
                                            ),
                                        }
                                    },
                                }
                            ]
                        },
                    )
                return real_post(client_self, url, *args, **kwargs)

            monkeypatch.setattr(client_cls, "post", post_with_terminal_event)

        dask_future = MagicMock(spec=distributed.Future)
        dask_future.cancelled.return_value = False
        dask_future.done.return_value = True
        dask_future.status = "error"
        fut = PrefectDaskFuture(
            task_run_id=task_run.id,
            wrapped_future=dask_future,
            _flow_run_id=flow_run_id,
        )
        with DaskTaskRunner() as runner:
            reconciler = _CrashReconciler(
                task_run_id=task_run.id,
                dask_future=dask_future,
                future_ref=weakref.ref(fut),
                pending_reconcilers=runner._pending_reconcilers,
                task=sample_task,
                settings_context=SettingsContext.get(),
                flow_run_context=None,
                runner_logger=runner.logger,
            )
            reconciler.reconcile(RuntimeError("worker lost before recorder flushed"))

        assert len(filter_payloads) == 1
        assert (
            f"prefect.task-run.{task_run.id}"
            in filter_payloads[0]["filter"]["resource"]["id"]
        )
        assert crash_proposals == []
        assert reconciler._settled is True
        assert fut._final_state is not None
        assert fut._final_state.type == StateType.COMPLETED
        assert fut._final_state.state_details.task_run_id == task_run.id
        assert fut.result() == "event-ok"
        with get_client(sync_client=True) as client:
            updated_run = client.read_task_run(task_run_id=task_run.id)
        assert updated_run.state is not None
        assert updated_run.state.type == StateType.RUNNING

    def test_reconcile_remains_retryable_when_partial_terminal_event_is_settling(
        self, monkeypatch
    ):
        @flow
        def parent_flow() -> UUID:
            return get_run_context().flow_run.id

        flow_run_id = parent_flow()

        @task
        def sample_task() -> str:
            return "ok"

        with get_client(sync_client=True) as client:
            task_run = client.create_task_run(
                task=sample_task,
                flow_run_id=flow_run_id,
                dynamic_key="partial-event-retry-test",
                state=Running(),
            )

        monkeypatch.setattr(_CrashReconciler, "_FINAL_STATE_SETTLE_DELAYS", (0.01,))
        monkeypatch.setattr(_CrashReconciler, "_OBJECT_NOT_FOUND_RETRY_DELAYS", (0.01,))

        with get_client(sync_client=True) as sync_client:
            client_cls = type(sync_client._client)
            real_post = client_cls.post

            def post_partial_terminal_event(client_self, url, *args, **kwargs):
                if str(url).endswith("/events/filter"):
                    return MagicMock(
                        status_code=200,
                        json=lambda: {
                            "events": [
                                {"resource": {"prefect.state-type": "COMPLETED"}}
                            ]
                        },
                    )
                return real_post(client_self, url, *args, **kwargs)

            monkeypatch.setattr(client_cls, "post", post_partial_terminal_event)

        dask_future = MagicMock(spec=distributed.Future)
        dask_future.cancelled.return_value = False
        dask_future.done.return_value = True
        dask_future.status = "error"
        boom = RuntimeError("worker lost before recorder flushed")
        dask_future.exception.return_value = boom
        dask_future.result.side_effect = boom
        dask_future._state = MagicMock(exception=boom)

        with DaskTaskRunner(
            cluster_kwargs={"processes": False, "dashboard_address": None}
        ) as runner:
            fut = PrefectDaskFuture(
                task_run_id=task_run.id,
                wrapped_future=dask_future,
                _flow_run_id=flow_run_id,
            )
            reconciler = _CrashReconciler(
                task_run_id=task_run.id,
                dask_future=dask_future,
                future_ref=weakref.ref(fut),
                pending_reconcilers=runner._pending_reconcilers,
                task=sample_task,
                settings_context=SettingsContext.get(),
                flow_run_context=None,
                runner_logger=runner.logger,
                runner_ref=weakref.ref(runner),
            )
            fut._reconciler = reconciler
            runner._pending_reconcilers[task_run.id] = reconciler

            fut.wait(timeout=0)
            assert reconciler._done_event.wait(timeout=5.0)
            assert reconciler._settled is False
            assert fut._final_state is not None
            assert fut._final_state.type == StateType.CRASHED
            assert fut._final_state_is_provisional is True

            with get_client(sync_client=True) as client:
                client.set_task_run_state(
                    task_run_id=task_run.id,
                    state=Completed(message="settled-later"),
                    force=True,
                )

            resolved = fut.state
            assert resolved.type == StateType.COMPLETED
            assert resolved.message == "settled-later"
            assert reconciler._settled is True
            assert fut._final_state_is_provisional is False

    def test_cancel_all_aborts_queued_crash_reports_promptly(self, monkeypatch):
        @task
        def sample_task() -> None:
            return None

        started_gate = threading.Event()
        active_count = 0
        count_lock = threading.Lock()

        def slow_missing_read(self, task_run_id: UUID):
            nonlocal active_count
            with count_lock:
                active_count += 1
                if active_count >= 4:
                    started_gate.set()
            raise ObjectNotFound(http_exc=Exception("missing"))

        monkeypatch.setattr(SyncPrefectClient, "read_task_run", slow_missing_read)
        monkeypatch.setattr(
            _CrashReconciler, "_OBJECT_NOT_FOUND_RETRY_DELAYS", (10.0, 10.0)
        )

        reconcilers: list[_CrashReconciler] = []
        with DaskTaskRunner(
            cluster_kwargs={"processes": False, "dashboard_address": None}
        ) as runner:
            # Force client start before scheduling synthetic errored futures
            _ = runner.client
            for _ in range(10):
                task_run_id = uuid4()
                dask_future = MagicMock(spec=distributed.Future)
                dask_future.cancelled.return_value = False
                dask_future.status = "error"
                dask_future.exception.return_value = RuntimeError("worker lost")
                prefect_future = PrefectDaskFuture(
                    task_run_id=task_run_id,
                    wrapped_future=dask_future,
                )
                reconciler = _CrashReconciler(
                    task_run_id=task_run_id,
                    dask_future=dask_future,
                    future_ref=weakref.ref(prefect_future),
                    pending_reconcilers=runner._pending_reconcilers,
                    task=sample_task,
                    settings_context=SettingsContext.get(),
                    flow_run_context=None,
                    runner_logger=runner.logger,
                    runner_ref=weakref.ref(runner),
                )
                runner._pending_reconcilers[task_run_id] = reconciler
                reconcilers.append(reconciler)
                runner._on_dask_future_done(dask_future, reconciler)

            assert started_gate.wait(timeout=5.0)
            assert len(runner._pending_reconcilers) == 10

            t0 = time.monotonic()
            runner.cancel_all()
            cancel_elapsed = time.monotonic() - t0

        assert cancel_elapsed < 1.5
        assert all(reconciler._cancel_event.is_set() for reconciler in reconcilers)
        assert runner._pending_reconcilers == {}

    def test_reconcile_stays_retryable_across_404s_until_task_run_is_visible(
        self, monkeypatch
    ):
        @flow
        def parent_flow() -> UUID:
            return get_run_context().flow_run.id

        flow_run_id = parent_flow()

        @task
        def sample_task() -> str:
            return "ok"

        monkeypatch.setattr(_CrashReconciler, "_OBJECT_NOT_FOUND_RETRY_DELAYS", (0.01,))
        monkeypatch.setattr(_CrashReconciler, "_FINAL_STATE_SETTLE_DELAYS", (0.01,))

        with get_client(sync_client=True) as client:
            state_retry_run = client.create_task_run(
                task=sample_task,
                flow_run_id=flow_run_id,
                dynamic_key="recorder-flush-retry-via-state",
                state=Running(),
            )
            teardown_retry_run = client.create_task_run(
                task=sample_task,
                flow_run_id=flow_run_id,
                dynamic_key="recorder-flush-retry-via-teardown",
                state=Running(),
            )
        assert state_retry_run.id is not None
        assert teardown_retry_run.id is not None

        hidden_ids = {state_retry_run.id, teardown_retry_run.id}
        real_read_task_run = SyncPrefectClient.read_task_run

        def gated_read_task_run(client_self, task_run_id: UUID):
            if task_run_id in hidden_ids:
                raise ObjectNotFound(http_exc=Exception("recorder not flushed yet"))
            return real_read_task_run(client_self, task_run_id=task_run_id)

        monkeypatch.setattr(SyncPrefectClient, "read_task_run", gated_read_task_run)

        def _make_errored_dask_future(exc: BaseException) -> distributed.Future:
            fut = MagicMock(spec=distributed.Future)
            fut.cancelled.return_value = False
            fut.done.return_value = True
            fut.status = "error"
            fut.exception.return_value = exc
            fut.result.side_effect = exc
            fut._state = MagicMock(exception=exc)
            return fut

        boom_state = RuntimeError("worker died before recorder flush")
        boom_teardown = RuntimeError("worker died before recorder flush")
        state_dask_future = _make_errored_dask_future(boom_state)
        teardown_dask_future = _make_errored_dask_future(boom_teardown)

        with DaskTaskRunner(
            cluster_kwargs={"processes": False, "dashboard_address": None}
        ) as runner:
            state_fut = PrefectDaskFuture(
                task_run_id=state_retry_run.id,
                wrapped_future=state_dask_future,
                _flow_run_id=flow_run_id,
            )
            state_reconciler = _CrashReconciler(
                task_run_id=state_retry_run.id,
                dask_future=state_dask_future,
                future_ref=weakref.ref(state_fut),
                pending_reconcilers=runner._pending_reconcilers,
                task=sample_task,
                settings_context=SettingsContext.get(),
                flow_run_context=None,
                runner_logger=runner.logger,
                runner_ref=weakref.ref(runner),
            )
            state_fut._reconciler = state_reconciler
            runner._pending_reconcilers[state_retry_run.id] = state_reconciler

            teardown_fut = PrefectDaskFuture(
                task_run_id=teardown_retry_run.id,
                wrapped_future=teardown_dask_future,
                _flow_run_id=flow_run_id,
            )
            teardown_reconciler = _CrashReconciler(
                task_run_id=teardown_retry_run.id,
                dask_future=teardown_dask_future,
                future_ref=weakref.ref(teardown_fut),
                pending_reconcilers=runner._pending_reconcilers,
                task=sample_task,
                settings_context=SettingsContext.get(),
                flow_run_context=None,
                runner_logger=runner.logger,
                runner_ref=weakref.ref(runner),
            )
            teardown_fut._reconciler = teardown_reconciler
            runner._pending_reconcilers[teardown_retry_run.id] = teardown_reconciler

            state_fut.wait(timeout=0)
            teardown_fut.wait(timeout=0)
            assert state_reconciler._done_event.wait(timeout=5.0)
            assert teardown_reconciler._done_event.wait(timeout=5.0)

            assert state_reconciler._settled is False
            assert state_reconciler._claimed is False
            assert teardown_reconciler._settled is False
            assert teardown_reconciler._claimed is False
            assert state_retry_run.id in runner._pending_reconcilers
            assert teardown_retry_run.id in runner._pending_reconcilers
            assert state_fut._final_state is not None
            assert state_fut._final_state.type == StateType.CRASHED
            assert state_fut._final_state_is_provisional is True

            # Simulate the batched task run recorder flushing after worker death
            hidden_ids.clear()

            resolved = state_fut.state
            assert resolved.type == StateType.CRASHED
            assert state_fut._final_state_is_provisional is False
            assert state_reconciler._settled is True
            assert state_retry_run.id not in runner._pending_reconcilers

        # Teardown retry should have settled teardown_retry_run as well
        assert teardown_reconciler._settled is True
        assert teardown_fut._final_state_is_provisional is False
        assert runner._pending_reconcilers == {}

        with get_client(sync_client=True) as client:
            for run_id in (state_retry_run.id, teardown_retry_run.id):
                persisted_run = client.read_task_run(task_run_id=run_id)
                assert persisted_run.state is not None
                assert persisted_run.state.type == StateType.CRASHED

    def test_unconsumed_future_recovers_when_recorder_flushes_after_worker_death(
        self, monkeypatch
    ):
        real_read_task_run = SyncPrefectClient.read_task_run
        first_404_at: dict[UUID, float] = {}
        seen_404_ids: set[UUID] = set()
        lock = threading.Lock()

        def delayed_visibility_read(client_self, task_run_id: UUID):
            with lock:
                start = first_404_at.get(task_run_id)
                if start is None:
                    first_404_at[task_run_id] = time.monotonic()
                    seen_404_ids.add(task_run_id)
                    raise ObjectNotFound(http_exc=Exception("recorder batch pending"))
                if time.monotonic() - start < 2.0:
                    seen_404_ids.add(task_run_id)
                    raise ObjectNotFound(http_exc=Exception("recorder batch pending"))
            return real_read_task_run(client_self, task_run_id=task_run_id)

        with (
            dask.config.set({"distributed.scheduler.allowed-failures": 0}),
            LocalCluster(
                n_workers=1,
                processes=True,
                threads_per_worker=1,
                dashboard_address=None,
            ) as cluster,
        ):
            # Gate client reads only after patching so worker task reaches Running
            monkeypatch.setattr(
                SyncPrefectClient, "read_task_run", delayed_visibility_read
            )

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def unconsumed_flow() -> UUID:
                future = _kill_worker_after_running.submit()
                deadline = time.monotonic() + 15.0
                while not future.wrapped_future.done() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert future.wrapped_future.status == "error"
                return future.task_run_id

            task_run_id = unconsumed_flow()

        assert task_run_id in seen_404_ids
        with get_client(sync_client=True) as client:
            persisted_run = client.read_task_run(task_run_id=task_run_id)
        assert persisted_run.state is not None
        assert persisted_run.state.type == StateType.CRASHED

    def test_temporary_gather_error_on_finished_dask_future_does_not_record_crash(
        self, monkeypatch
    ):
        task_run_id = uuid4()
        dask_future = MagicMock(spec=distributed.Future)
        dask_future.done.return_value = True
        dask_future.cancelled.return_value = False
        dask_future.status = "finished"

        reconciler = MagicMock(spec=_CrashReconciler)
        future: PrefectDaskFuture[str] = PrefectDaskFuture(
            task_run_id=task_run_id,
            wrapped_future=dask_future,
            _reconciler=reconciler,
        )

        gather_error = RuntimeError("temporary gather failure")
        completed_state = Completed(data="recovered-value")
        dask_future.result.side_effect = [gather_error, gather_error, completed_state]

        future.wait()
        assert future._final_state is None
        reconciler.resolve.assert_not_called()
        reconciler.cancel.assert_not_called()

        with pytest.raises(RuntimeError, match="temporary gather failure"):
            future.result()
        assert future._final_state is None
        reconciler.resolve.assert_not_called()
        reconciler.cancel.assert_not_called()

        assert future.result() == "recovered-value"
        reconciler.cancel.assert_called_once_with()
        assert future._final_state is completed_state
        assert future.result() == "recovered-value"

        @task
        def succeed() -> str:
            return "live-ok"

        real_future_result = distributed.Future.result
        injected_errors = 0

        def flaky_gather(fut_self, timeout=None):
            nonlocal injected_errors
            if fut_self.status == "finished" and injected_errors < 2:
                injected_errors += 1
                raise RuntimeError("transient gather timeout")
            return real_future_result(fut_self, timeout=timeout)

        with LocalCluster(
            n_workers=1,
            processes=False,
            threads_per_worker=1,
            dashboard_address=None,
        ) as cluster:
            monkeypatch.setattr(distributed.Future, "result", flaky_gather)

            @flow(task_runner=DaskTaskRunner(address=cluster.scheduler_address))
            def retry_gather_flow() -> tuple[UUID, str]:
                submitted = succeed.submit()
                deadline = time.monotonic() + 10.0
                while (
                    not submitted.wrapped_future.done() and time.monotonic() < deadline
                ):
                    time.sleep(0.05)
                assert submitted.wrapped_future.status == "finished"

                submitted.wait()
                assert submitted._final_state is None

                with pytest.raises(RuntimeError, match="transient gather timeout"):
                    submitted.result()
                assert submitted._final_state is None

                return submitted.task_run_id, submitted.result()

            finished_id, resolved_value = retry_gather_flow()

        assert injected_errors == 2
        assert resolved_value == "live-ok"
        with get_client(sync_client=True) as client:
            persisted_run = client.read_task_run(task_run_id=finished_id)
        assert persisted_run.state is not None
        assert persisted_run.state.type == StateType.COMPLETED
