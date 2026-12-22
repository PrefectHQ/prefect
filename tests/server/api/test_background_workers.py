import asyncio
from uuid import uuid4

from docket import Docket, Worker

from prefect.server.api.background_workers import (
    background_worker,
    background_worker_with_services,
)


async def test_background_worker_shuts_down_when_worker_cancellation_is_lost(
    monkeypatch,
):
    """
    On Python 3.11, `asyncio.wait_for` can swallow a cancellation when its inner
    future completes in the same loop iteration. docket's worker uses `wait_for`
    internally, so `worker_task.cancel()` alone may not stop it and shutdown
    would hang. Simulate that lost cancellation and ensure shutdown still
    completes.
    """
    original_run_forever = Worker.run_forever
    worker_started = asyncio.Event()
    cancellation_ignored = asyncio.Event()

    async def run_forever_ignoring_cancellation(self: Worker) -> None:
        async def run() -> None:
            worker_started.set()
            await original_run_forever(self)

        inner = asyncio.ensure_future(run())
        while True:
            try:
                return await asyncio.shield(inner)
            except asyncio.CancelledError:
                cancellation_ignored.set()

    monkeypatch.setattr(Worker, "run_forever", run_forever_ignoring_cancellation)

    docket = Docket(name=f"test-docket-{uuid4().hex[:8]}", url="memory://")
    async with docket, background_worker(docket, ephemeral=True):
        await worker_started.wait()

    # Shutdown now goes through the worker's graceful stop rather than
    # cancelling `run_forever`, so no cancellation needs to be lost (or
    # swallowed) for shutdown to complete.
    assert not cancellation_ignored.is_set()


async def test_background_jobs_finish_and_publish_before_services_stop(monkeypatch):
    """A job finishing during shutdown must complete, then its deferred
    state events publish, and only then may event consumers stop. This is
    the ordering both the API server and `prefect server services start`
    rely on (e.g. a `Late` event from a job completing at shutdown)."""
    order: list[str] = []
    job_started = asyncio.Event()
    release_job = asyncio.Event()

    async def job() -> None:
        job_started.set()
        await release_job.wait()
        order.append("job finished")

    async def fake_drain() -> None:
        order.append("events published")

    monkeypatch.setattr(
        "prefect.server.orchestration.instrumentation_policies"
        ".drain_pending_flow_run_state_events",
        fake_drain,
    )

    class FakeServices:
        async def __aenter__(self):
            order.append("services started")
            return self

        async def __aexit__(self, *exc):
            order.append("services stopped")

    docket = Docket(name=f"test-docket-{uuid4().hex[:8]}", url="memory://")
    async with docket:
        docket.register(job)

        async def run() -> None:
            async with background_worker_with_services(
                docket, FakeServices(), ephemeral=True
            ):
                await docket.add(job)()
                await job_started.wait()

        shutdown = asyncio.create_task(run())
        await job_started.wait()
        # Give shutdown a chance to (incorrectly) stop services early.
        await asyncio.sleep(0.2)
        assert not shutdown.done()
        assert order == ["services started"]

        release_job.set()
        await asyncio.wait_for(shutdown, timeout=10)

    assert order == [
        "services started",
        "job finished",
        "events published",
        "services stopped",
    ]


async def test_background_worker_immediate_exit():
    """Exiting before `run_forever` gets a chance to start must not raise
    `AttributeError` on the worker's stopping event."""
    docket = Docket(name=f"test-docket-{uuid4().hex[:8]}", url="memory://")
    async with docket, background_worker(docket, ephemeral=True):
        pass


async def test_events_publish_before_services_stop_on_exceptional_exit(monkeypatch):
    """An exception inside the lifespan must still drain deferred events
    after the worker stops and before the consuming services stop."""
    order: list[str] = []

    async def fake_drain() -> None:
        order.append("events published")

    monkeypatch.setattr(
        "prefect.server.orchestration.instrumentation_policies"
        ".drain_pending_flow_run_state_events",
        fake_drain,
    )

    class FakeServices:
        async def __aenter__(self):
            order.append("services started")
            return self

        async def __aexit__(self, *exc):
            order.append("services stopped")

    docket = Docket(name=f"test-docket-{uuid4().hex[:8]}", url="memory://")
    async with docket:
        try:
            async with background_worker_with_services(
                docket, FakeServices(), ephemeral=True
            ):
                raise RuntimeError("lifespan failed")
        except RuntimeError:
            pass

    assert order == [
        "services started",
        "events published",
        "services stopped",
    ]
