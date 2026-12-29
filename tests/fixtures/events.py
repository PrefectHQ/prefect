from collections.abc import AsyncGenerator

import pytest

from prefect.events.worker import EventsWorker
from prefect.server.events.clients import AssertingEventsClient


@pytest.fixture
def clean_asserting_events_client():
    AssertingEventsClient.last = None
    AssertingEventsClient.all.clear()


@pytest.fixture(autouse=True)
async def workspace_events_client(
    clean_asserting_events_client: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[None, None]:
    # Imported here to avoid a circular import at conftest load time:
    # instrumentation_policies imports server models, which import the
    # orchestration policies that import it back.
    from prefect.server.orchestration.instrumentation_policies import (
        drain_pending_flow_run_state_events,
    )

    # Flow run state events are published by tasks scheduled from
    # `after_commit` listeners, so a previous test's publishers may still
    # be in flight on the session-scoped loop. Drain them before resetting
    # the asserting client, or a late emit would repopulate it and pollute
    # this test's assertions.
    await drain_pending_flow_run_state_events()
    AssertingEventsClient.reset()

    monkeypatch.setattr(
        "prefect.server.events.clients.PrefectServerEventsClient",
        AssertingEventsClient,
    )
    monkeypatch.setattr(
        "prefect.server.events.actions.PrefectServerEventsClient",
        AssertingEventsClient,
    )
    monkeypatch.setattr(
        "prefect.server.orchestration.instrumentation_policies.PrefectServerEventsClient",
        AssertingEventsClient,
    )
    monkeypatch.setattr(
        "prefect.server.models.deployments.PrefectServerEventsClient",
        AssertingEventsClient,
    )

    yield

    # Drain this test's deferred publishers while the asserting client is
    # still patched in (monkeypatch teardown runs after this fixture), so
    # they cannot land in the next test.
    await drain_pending_flow_run_state_events()
    AssertingEventsClient.reset()


@pytest.fixture(scope="session", autouse=True)
async def drain_events_workers():
    """
    Ensure that all workers have finished before the test session ends.
    """
    yield
    from prefect.server.orchestration.instrumentation_policies import (
        drain_pending_flow_run_state_events,
    )

    await drain_pending_flow_run_state_events()
    await EventsWorker.drain_all()
