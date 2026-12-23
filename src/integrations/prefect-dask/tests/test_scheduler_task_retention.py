import multiprocessing
import os
import time
from unittest.mock import MagicMock, patch
from uuid import uuid4

import distributed
import pytest
from prefect_dask import DaskTaskRunner
from prefect_dask.client import PrefectDaskClient

from prefect import flow, task


def _serve_retention_cluster(connection, stop):
    with distributed.LocalCluster(
        n_workers=1,
        threads_per_worker=2,
        processes=True,
        dashboard_address=None,
    ) as cluster:
        connection.send(cluster.scheduler_address)
        connection.close()
        stop.wait()


def _scheduler_retention_snapshot(task_names, dask_scheduler=None):
    import gc
    import os

    gc.collect()
    names = set(task_names)

    retained = [
        id(obj)
        for obj in gc.get_objects()
        if type(obj).__module__ == "prefect.tasks"
        and type(obj).__name__ == "Task"
        and getattr(obj, "name", None) in names
    ]

    prefixes = tuple(names) + ("prefect-task-", "prefect-context-")
    active_keys = sorted(
        str(key)
        for key in dask_scheduler.tasks
        if str(key).startswith(prefixes)
    )

    return {
        "pid": os.getpid(),
        "retained": sorted(retained),
        "active_keys": active_keys,
    }


def test_scheduler_does_not_retain_prefect_tasks():
    ctx = multiprocessing.get_context("spawn")
    receiver, sender = ctx.Pipe(duplex=False)
    stop = ctx.Event()
    process = ctx.Process(
        target=_serve_retention_cluster,
        args=(sender, stop),
    )

    process.start()
    sender.close()

    try:
        assert receiver.poll(60), "Scheduler startup timed out"
        address = receiver.recv()

        token = uuid4().hex
        make_name = f"scheduler-retention-make-range-{token}"
        identity_name = f"scheduler-retention-identity-{token}"
        tracked_names = {make_name, identity_name}

        @task(name=make_name)
        def make_range(n: int) -> list[int]:
            return list(range(n))

        @task(name=identity_name)
        def identity(x: int) -> int:
            return x

        @flow(task_runner=DaskTaskRunner(address=address))
        def test_flow(n: int):
            values = make_range.submit(n)
            futures = identity.map(values)
            return [future.result() for future in futures]

        with distributed.Client(address, set_as_default=False) as client:
            initial = client.run_on_scheduler(
                _scheduler_retention_snapshot, tracked_names
            )

            assert initial["pid"] != os.getpid()
            assert initial["retained"] == []
            assert initial["active_keys"] == []

            for _ in range(3):
                assert test_flow(10) == list(range(10))

                deadline = time.monotonic() + 15

                while True:
                    snapshot = client.run_on_scheduler(
                        _scheduler_retention_snapshot, tracked_names
                    )

                    if not snapshot["retained"] and not snapshot["active_keys"]:
                        break

                    if time.monotonic() >= deadline:
                        pytest.fail(f"Scheduler retained objects: {snapshot}")

                    time.sleep(0.1)

    finally:
        receiver.close()
        stop.set()
        process.join(timeout=30)

        if process.is_alive():
            process.terminate()
            process.join(timeout=10)

    assert process.exitcode == 0


def test_zero_worker_adaptive_cluster_can_run_prefect_task():
    with distributed.LocalCluster(n_workers=0, dashboard_address=None) as cluster:
        cluster.adapt(minimum=0, maximum=1)
        task_runner = DaskTaskRunner(address=cluster.scheduler_address)

        @task
        def increment(value: int) -> int:
            return value + 1

        @flow(task_runner=task_runner)
        def test_flow() -> int:
            return increment.submit(1).result()

        assert test_flow() == 2


def test_payload_futures_are_released_when_run_submission_fails():
    client = PrefectDaskClient.__new__(PrefectDaskClient)
    task_future = MagicMock()
    context_future = MagicMock()

    @task
    def noop() -> None:
        return None

    with (
        patch.object(
            PrefectDaskClient,
            "_submit_payload",
            side_effect=[task_future, context_future],
        ),
        patch.object(
            PrefectDaskClient,
            "_submit_prefect_run",
            side_effect=RuntimeError("submission failed"),
        ),
        pytest.raises(RuntimeError, match="submission failed"),
    ):
        client.submit(noop, parameters={}, wait_for=[])

    task_future.release.assert_called_once_with()
    context_future.release.assert_called_once_with()

def test_payload_transport_contract():
    import threading
    from weakref import WeakSet

    import cloudpickle

    client = PrefectDaskClient.__new__(PrefectDaskClient)
    client._prefect_futures = WeakSet()
    client._prefect_futures_lock = threading.Lock()

    task_future = MagicMock()
    context_future = MagicMock()
    run_future = MagicMock()

    @task(name="payload-transport-contract")
    def noop():
        return None

    with patch.object(
        distributed.Client,
        "submit",
        side_effect=[task_future, context_future, run_future],
    ) as submit:
        result = client.submit(noop, parameters={}, wait_for=[])

    calls = submit.call_args_list

    assert len(calls) == 3, (
        "Task and context must be submitted as separate dependencies"
    )

    task_call, context_call, run_call = calls

    assert isinstance(task_call.args[1], bytes)
    assert isinstance(context_call.args[1], bytes)

    restored_task = cloudpickle.loads(task_call.args[1])
    restored_context = cloudpickle.loads(context_call.args[1])

    assert restored_task.name == noop.name
    assert isinstance(restored_context, dict)

    assert run_call.kwargs["task"] is task_future
    assert run_call.kwargs["context"] is context_future
    assert run_call.args[0].__name__ == "_run_prefect_task"

    assert result is run_future
    assert run_future in client._prefect_futures

    task_future.release.assert_called_once_with()
    context_future.release.assert_called_once_with()
