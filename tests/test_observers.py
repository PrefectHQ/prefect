import asyncio
import contextvars
import queue
import signal
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Generator
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Any, cast
from unittest import mock
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import httpx2
import pytest
from websockets.exceptions import ConnectionClosedError

import prefect.runner._cancellation_manager as cancellation_manager_module
from prefect import flow
from prefect._flow_run_suspension import (
    FlowRunSuspensionRequest,
    ObserverReadyEvent,
    _active_flow_run_suspension_requests,
    _start_flow_run_suspension_observer,
    adopt_prestarted_flow_run_suspension_observer,
    is_suspended_flow_run_state,
    observe_flow_run_suspension,
    observe_flow_run_suspension_async,
    prestart_flow_run_suspension_observer,
)
from prefect._internal.observers import (
    FlowRunCancellingObserver,
    FlowRunSuspendingObserver,
)
from prefect._internal.testing import retry_asserts
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.filters import FlowRunFilter
from prefect.client.schemas.objects import FlowRun, State, StateType
from prefect.events import Event, Resource
from prefect.events.filters import EventAnyResourceFilter, EventFilter, EventNameFilter
from prefect.events.utilities import emit_event
from prefect.exceptions import ObjectNotFound, Pause, TerminationSignal
from prefect.flow_engine import run_flow_async
from prefect.runner import Runner
from prefect.runner._cancellation_manager import CancellationManager
from prefect.settings import PREFECT_API_URL, temporary_settings
from prefect.states import Running, Scheduled, Suspended
from prefect.types._datetime import DateTime, now


@flow
def test_flow():
    """Simple test flow for observer tests."""


def suspension_event(
    flow_run_id: uuid.UUID,
    state_id: uuid.UUID,
    occurred: DateTime | None = None,
) -> Event:
    """A `Suspended` state change event, whose ID is the ID of the new state."""
    return Event(
        id=state_id,
        occurred=occurred or cast(DateTime, now("UTC")),
        event="prefect.flow-run.Suspended",
        resource=Resource({"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"}),
    )


class TestFlowRunCancellingObserver:
    async def test_observer_initialization(self):
        """Test observer initializes with correct parameters."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(on_cancelling=callback, polling_interval=5)

        assert observer.on_cancelling == callback
        assert observer.polling_interval == 5
        assert observer._in_flight_flow_run_ids == set()
        assert observer._is_shutting_down is False

    async def test_observer_validates_event_filter_has_cancelling_event(self):
        """Test observer validates that event_filter includes the Cancelling event."""
        callback = AsyncMock()

        # Valid filter with Cancelling event should work
        valid_filter = EventFilter(
            event=EventNameFilter(name=["prefect.flow-run.Cancelling"]),
            any_resource=EventAnyResourceFilter(id=["prefect.work-pool.test-id"]),
        )
        observer = FlowRunCancellingObserver(
            on_cancelling=callback, event_filter=valid_filter
        )
        assert observer._event_filter == valid_filter

        # Filter without event should raise
        with pytest.raises(
            ValueError, match="must include 'prefect.flow-run.Cancelling'"
        ):
            FlowRunCancellingObserver(
                on_cancelling=callback,
                event_filter=EventFilter(),
            )

        # Filter with wrong event name should raise
        with pytest.raises(
            ValueError, match="must include 'prefect.flow-run.Cancelling'"
        ):
            FlowRunCancellingObserver(
                on_cancelling=callback,
                event_filter=EventFilter(
                    event=EventNameFilter(name=["prefect.flow-run.Running"])
                ),
            )

        # Filter with None event.name should raise
        with pytest.raises(
            ValueError, match="must include 'prefect.flow-run.Cancelling'"
        ):
            FlowRunCancellingObserver(
                on_cancelling=callback,
                event_filter=EventFilter(event=EventNameFilter()),
            )

    async def test_add_remove_in_flight_flow_runs(self):
        """Test tracking of in-flight flow run IDs."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(on_cancelling=callback)

        flow_run_id = uuid.uuid4()

        # Test adding
        observer.add_in_flight_flow_run_id(flow_run_id)
        assert flow_run_id in observer._in_flight_flow_run_ids

        # Test removing
        observer.remove_in_flight_flow_run_id(flow_run_id)
        assert flow_run_id not in observer._in_flight_flow_run_ids

        # Test removing non-existent ID doesn't error
        observer.remove_in_flight_flow_run_id(uuid.uuid4())

    async def test_observer_context_manager_lifecycle(self):
        """Test observer async context manager setup and teardown."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(on_cancelling=callback)

        assert observer._client is None

        async with observer:
            assert observer._client is not None

            # Give the consumer task a moment to start
            await asyncio.sleep(0.1)

        # After exit, shutdown flag should be set
        assert observer._is_shutting_down is True

    async def test_observer_handles_empty_in_flight_list(self):
        """Test observer behavior with no flow runs to track."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=callback,
            polling_interval=0.1,  # Fast polling for test
        )

        async with observer:
            # Trigger polling check manually
            await observer._check_for_cancelled_flow_runs()

        # Should not call callback with no flow runs
        callback.assert_not_called()

    async def test_polling_with_mocked_flow_runs(self):
        """Test polling correctly identifies cancelling flow runs using mock."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=callback, polling_interval=0.1
        )

        flow_run_id = uuid.uuid4()

        # Mock the read_flow_runs method to return a cancelling flow run
        mock_flow_run = mock.MagicMock()
        mock_flow_run.id = flow_run_id
        mock_flow_run.state.type = StateType.CANCELLING
        mock_flow_run.state.name = "Cancelling"

        async with observer:
            # Add flow run to tracking
            observer.add_in_flight_flow_run_id(flow_run_id)

            # Mock the client's read_flow_runs:
            # - First call (named cancelling) returns empty
            # - Second call (typed cancelling) returns our mock flow run
            with patch.object(
                observer._client, "read_flow_runs", side_effect=[[], [mock_flow_run]]
            ):
                # Trigger polling check
                await observer._check_for_cancelled_flow_runs()

            # Should call callback once
            callback.assert_called_once_with(flow_run_id)

    async def test_polling_avoids_duplicate_cancellations(self):
        """Test polling doesn't trigger callback multiple times for same flow run."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=callback, polling_interval=0.1
        )

        flow_run_id = uuid.uuid4()
        mock_flow_run = mock.MagicMock()
        mock_flow_run.id = flow_run_id

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)

            # First call - should trigger callback
            with patch.object(
                observer._client, "read_flow_runs", side_effect=[[], [mock_flow_run]]
            ):
                await observer._check_for_cancelled_flow_runs()

            assert callback.call_count == 1

            # Second call - the flow run was already dispatched, so it is not
            # read or dispatched again
            with patch.object(
                observer._client, "read_flow_runs", side_effect=[[mock_flow_run]] * 2
            ) as read_flow_runs:
                await observer._check_for_cancelled_flow_runs()

            read_flow_runs.assert_not_called()
            assert callback.call_count == 1  # Still only called once

    async def test_polling_filters_by_in_flight_ids(self):
        """Test polling only checks tracked flow runs."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=callback, polling_interval=0.1
        )

        flow_run_id_1 = uuid.uuid4()
        flow_run_id_2 = uuid.uuid4()

        # Mock flow run that should be processed
        mock_flow_run_1 = mock.MagicMock()
        mock_flow_run_1.id = flow_run_id_1

        async with observer:
            # Only track first flow run
            observer.add_in_flight_flow_run_id(flow_run_id_1)
            # Don't track second flow run

            # Mock: first query returns empty, second query returns the tracked flow run
            with patch.object(
                observer._client, "read_flow_runs", side_effect=[[], [mock_flow_run_1]]
            ) as mock_read:
                await observer._check_for_cancelled_flow_runs()

                # Verify the filter includes only the tracked flow run
                call_args = mock_read.call_args_list
                # Should be called twice (once for named cancelling, once for typed cancelling)
                assert len(call_args) == 2

                # Check that both calls filter by the tracked flow run ID
                for call in call_args:
                    filter_arg = call[1]["flow_run_filter"]
                    id_filter = filter_arg.id.any_
                    assert flow_run_id_1 in id_filter
                    assert flow_run_id_2 not in id_filter

            # Should call callback for the tracked flow run
            callback.assert_called_once_with(flow_run_id_1)

    async def test_observer_consumes_cancelling_events(self):
        """Test observer consumes websocket events and calls callback."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(on_cancelling=callback)

        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)

            # Give observer time to set up subscription
            await asyncio.sleep(0.1)

            # Emit cancelling event
            emit_event(
                event="prefect.flow-run.Cancelling",
                resource={"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"},
                id=uuid.uuid4(),
            )

            # Retry assertion to handle event propagation delays under CI load
            async for attempt in retry_asserts(max_attempts=5, delay=0.5):
                with attempt:
                    callback.assert_called_once_with(flow_run_id)

    async def test_consume_events_ignores_non_in_flight_flow_runs(self):
        """Test that websocket events for flow runs not in the in-flight set are ignored."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(on_cancelling=callback)

        in_flight_id = uuid.uuid4()
        other_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(in_flight_id)
            await asyncio.sleep(0.1)

            # Emit events for both in-flight and non-in-flight flow runs
            emit_event(
                event="prefect.flow-run.Cancelling",
                resource={"prefect.resource.id": f"prefect.flow-run.{other_id}"},
                id=uuid.uuid4(),
            )
            emit_event(
                event="prefect.flow-run.Cancelling",
                resource={"prefect.resource.id": f"prefect.flow-run.{in_flight_id}"},
                id=uuid.uuid4(),
            )

            # Retry assertion to handle event propagation delays under CI load
            async for attempt in retry_asserts(max_attempts=5, delay=0.5):
                with attempt:
                    callback.assert_called_once_with(in_flight_id)

    async def test_client_not_initialized_error(self):
        """Test error handling when client is not initialized."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(on_cancelling=callback)

        # Try to check for cancelled flow runs without initializing
        with pytest.raises(RuntimeError, match="Client not initialized"):
            await observer._check_for_cancelled_flow_runs()

    async def test_observer_initialization_with_on_failure(self):
        """Test observer initializes with on_failure callback."""
        on_cancelling = AsyncMock()
        on_failure = mock.MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=on_cancelling,
            on_failure=on_failure,
            polling_interval=5,
        )

        assert observer.on_cancelling == on_cancelling
        assert observer.on_failure == on_failure
        assert observer.polling_interval == 5

    async def test_polling_fallback_detects_cancelling_flow_runs(self):
        """Test that polling fallback actually detects cancelling flow runs
        when the subscriber connection fails."""
        callback = AsyncMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=callback, polling_interval=0.1
        )

        flow_run_id = uuid.uuid4()
        mock_flow_run = MagicMock()
        mock_flow_run.id = flow_run_id

        with patch(
            "prefect._internal.observers.get_events_subscriber",
            side_effect=Exception("WebSocket connection failed"),
        ):
            async with observer:
                observer.add_in_flight_flow_run_id(flow_run_id)

                # Use the polling mechanism to check for cancellations
                with patch.object(
                    observer._client,
                    "read_flow_runs",
                    side_effect=[[], [mock_flow_run]],
                ):
                    await observer._check_for_cancelled_flow_runs()

                callback.assert_called_once_with(flow_run_id)


class TestFlowRunSuspendingObserver:
    async def consume(
        self,
        observer: FlowRunSuspendingObserver,
        *events: Event,
    ) -> None:
        """Deliver `events` to the observer as the events stream would."""
        for event in events:
            observer._handle_event(event)

    async def test_observer_validates_event_filter_has_suspended_event(self):
        callback = AsyncMock()

        valid_filter = EventFilter(
            event=EventNameFilter(name=["prefect.flow-run.Suspended"]),
            any_resource=EventAnyResourceFilter(id=["prefect.work-pool.test-id"]),
        )
        observer = FlowRunSuspendingObserver(
            on_suspended=callback, event_filter=valid_filter
        )
        assert observer._event_filter == valid_filter

        with pytest.raises(
            ValueError, match="must include 'prefect.flow-run.Suspended'"
        ):
            FlowRunSuspendingObserver(
                on_suspended=callback,
                event_filter=EventFilter(
                    event=EventNameFilter(name=["prefect.flow-run.Running"])
                ),
            )

    async def test_polling_with_mocked_suspended_flow_runs(self):
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(
            on_suspended=callback, polling_interval=0.1
        )

        flow_run_id = uuid.uuid4()
        state = Suspended()
        mock_flow_run = mock.MagicMock()
        mock_flow_run.id = flow_run_id
        mock_flow_run.state = state

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)

            with patch.object(
                observer._client, "read_flow_runs", return_value=[mock_flow_run]
            ):
                await observer._check_for_suspended_flow_runs()

            callback.assert_called_once_with(flow_run_id, state)

    async def test_watch_flow_run_id_checks_current_state(self):
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(on_suspended=callback)

        flow_run_id = uuid.uuid4()
        state = Suspended()
        flow_run = mock.MagicMock(state=state)

        async with observer:
            with patch.object(
                observer._client,
                "read_flow_run",
                return_value=flow_run,
            ) as read_flow_run:
                await observer.watch_flow_run_id(flow_run_id)

            assert flow_run_id in observer._in_flight_flow_run_ids
            read_flow_run.assert_called_once_with(flow_run_id)
            callback.assert_called_once_with(flow_run_id, state)

    async def test_watch_flow_run_id_retries_initial_check_until_success(self, caplog):
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(
            on_suspended=callback, polling_interval=0.01
        )

        flow_run_id = uuid.uuid4()
        state = Suspended()
        flow_run = mock.MagicMock(state=state)
        caplog.set_level("WARNING", logger="prefect.FlowRunSuspendingObserver")

        async with observer:
            with patch.object(
                observer._client,
                "read_flow_run",
                side_effect=[
                    RuntimeError("boom"),
                    RuntimeError("still boom"),
                    flow_run,
                ],
            ) as read_flow_run:
                await observer.watch_flow_run_id(flow_run_id)

            assert flow_run_id in observer._in_flight_flow_run_ids
            assert read_flow_run.call_count == 3
            callback.assert_called_once_with(flow_run_id, state)
            assert "Failed to check current state" in caplog.text

    async def test_event_confirmation_retries_until_transition_visible(
        self, monkeypatch, caplog
    ):
        callback = MagicMock()
        monkeypatch.setattr(
            "prefect._internal.observers.SUSPENSION_CONFIRMATION_WARNING_AFTER", 0
        )
        monkeypatch.setattr(
            "prefect._internal.observers.SUSPENSION_CONFIRMATION_INTERVAL", 0
        )
        caplog.set_level("WARNING", logger="prefect.FlowRunSuspendingObserver")
        observer = FlowRunSuspendingObserver(on_suspended=callback)

        flow_run_id = uuid.uuid4()
        stale_state = Running(
            timestamp=cast(DateTime, now("UTC") - timedelta(seconds=1))
        )
        suspended_state = Suspended()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)

            with patch.object(
                observer._client,
                "read_flow_run",
                side_effect=[
                    RuntimeError("temporarily unavailable"),
                    MagicMock(state=stale_state),
                    MagicMock(state=suspended_state),
                ],
            ) as read_flow_run:
                await self.consume(
                    observer, suspension_event(flow_run_id, suspended_state.id)
                )

                async for attempt in retry_asserts():
                    with attempt:
                        callback.assert_called_once_with(flow_run_id, suspended_state)

            assert read_flow_run.await_count == 3
            assert "continuing to retry" in caplog.text

    async def test_superseded_suspension_still_notifies(self):
        """A suspension the run has already moved past (e.g. it was resumed
        before this observer confirmed it) must still stop the engine: the
        resumed run gets a fresh submission, and this engine continuing would
        double-execute. The confirmation reconstructs the reported Suspended
        state from the event's identity."""
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(on_suspended=callback)

        flow_run_id = uuid.uuid4()
        state_id = uuid.uuid4()
        occurred = cast(DateTime, now("UTC") - timedelta(seconds=5))
        resumed_state = Scheduled()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)

            with patch.object(
                observer._client,
                "read_flow_run",
                return_value=MagicMock(state=resumed_state),
            ):
                await self.consume(
                    observer,
                    suspension_event(flow_run_id, state_id, occurred=occurred),
                )

                async for attempt in retry_asserts():
                    with attempt:
                        callback.assert_called_once()

        notified_flow_run_id, notified_state = callback.call_args[0]
        assert notified_flow_run_id == flow_run_id
        assert notified_state.id == state_id
        assert notified_state.timestamp == occurred
        assert is_suspended_flow_run_state(notified_state)

    async def test_confirmation_abandoned_when_flow_run_deleted(self):
        """A deleted flow run has nothing left to suspend: the confirmation
        stops instead of retrying forever."""
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(on_suspended=callback)

        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)

            with patch.object(
                observer._client,
                "read_flow_run",
                side_effect=ObjectNotFound(Exception("deleted")),
            ) as read_flow_run:
                await self.consume(
                    observer, suspension_event(flow_run_id, uuid.uuid4())
                )

                async for attempt in retry_asserts():
                    with attempt:
                        assert read_flow_run.await_count == 1

                await asyncio.sleep(0)
                assert read_flow_run.await_count == 1
                callback.assert_not_called()

    @pytest.mark.parametrize(
        ("event_offset", "should_suspend"),
        [(-1, False), (1, True)],
        ids=["replayed-event", "clock-skewed-new-event"],
    )
    async def test_event_is_filtered_against_server_checkpoint(
        self, event_offset: int, should_suspend: bool
    ):
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(on_suspended=callback)

        flow_run_id = uuid.uuid4()
        checkpoint = cast(DateTime, now("UTC") - timedelta(minutes=5))
        current_state = Running(timestamp=checkpoint)
        suspended_state = Suspended()

        async with observer:
            with patch.object(
                observer._client,
                "read_flow_run",
                side_effect=[
                    MagicMock(state=current_state),
                    MagicMock(state=suspended_state),
                ],
            ) as read_flow_run:
                await observer.watch_flow_run_id(flow_run_id)
                await self.consume(
                    observer,
                    suspension_event(
                        flow_run_id,
                        suspended_state.id,
                        occurred=cast(
                            DateTime, checkpoint + timedelta(seconds=event_offset)
                        ),
                    ),
                )

                if should_suspend:
                    async for attempt in retry_asserts():
                        with attempt:
                            callback.assert_called_once_with(
                                flow_run_id, suspended_state
                            )
                else:
                    await asyncio.sleep(0)
                    # Only the initial state check read the flow run; the
                    # replayed event was filtered before any confirmation read.
                    assert read_flow_run.await_count == 1
                    callback.assert_not_called()

    async def test_event_is_buffered_during_initial_state_check(self):
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(on_suspended=callback)

        flow_run_id = uuid.uuid4()
        checkpoint = cast(DateTime, now("UTC") - timedelta(seconds=1))
        current_state = Running(timestamp=checkpoint)
        suspended_state = Suspended()
        initial_read_started = asyncio.Event()
        release_initial_read = asyncio.Event()
        read_count = 0

        async def read_flow_run(observed_flow_run_id: uuid.UUID):
            assert observed_flow_run_id == flow_run_id
            nonlocal read_count
            read_count += 1
            if read_count == 1:
                initial_read_started.set()
                await release_initial_read.wait()
                return MagicMock(state=current_state)
            return MagicMock(state=suspended_state)

        async with observer:
            with patch.object(observer._client, "read_flow_run", read_flow_run):
                watch_task = asyncio.create_task(
                    observer.watch_flow_run_id(flow_run_id)
                )
                await initial_read_started.wait()
                await self.consume(
                    observer,
                    suspension_event(
                        flow_run_id,
                        suspended_state.id,
                        occurred=cast(DateTime, checkpoint + timedelta(milliseconds=1)),
                    ),
                )
                await asyncio.sleep(0)
                # Confirmation waits behind the initialization gate: only the
                # in-flight initial check has read the flow run.
                assert read_count == 1
                callback.assert_not_called()

                release_initial_read.set()
                await watch_task

                async for attempt in retry_asserts():
                    with attempt:
                        callback.assert_called_once_with(flow_run_id, suspended_state)

    async def test_confirmation_does_not_block_other_flow_runs(self):
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(on_suspended=callback)

        blocked_flow_run_id = uuid.uuid4()
        flow_run_id = uuid.uuid4()
        suspended_state = Suspended()
        blocked = asyncio.Event()

        async def read_flow_run(observed_flow_run_id: uuid.UUID):
            if observed_flow_run_id == blocked_flow_run_id:
                await blocked.wait()
                raise ObjectNotFound(Exception("gone"))
            return MagicMock(state=suspended_state)

        async with observer:
            observer.add_in_flight_flow_run_id(blocked_flow_run_id)
            observer.add_in_flight_flow_run_id(flow_run_id)

            with patch.object(observer._client, "read_flow_run", read_flow_run):
                await self.consume(
                    observer,
                    suspension_event(blocked_flow_run_id, uuid.uuid4()),
                    suspension_event(flow_run_id, suspended_state.id),
                )

                async for attempt in retry_asserts():
                    with attempt:
                        callback.assert_called_once_with(flow_run_id, suspended_state)

    @pytest.mark.parametrize("stop", ["remove", "shutdown"])
    async def test_pending_confirmation_is_cancelled(self, stop: str):
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(on_suspended=callback)

        flow_run_id = uuid.uuid4()
        blocked = asyncio.Event()
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def read_flow_run(observed_flow_run_id: uuid.UUID):
            started.set()
            try:
                await blocked.wait()
            finally:
                cancelled.set()
            raise ObjectNotFound(Exception("gone"))

        async with AsyncExitStack() as stack:
            await stack.enter_async_context(observer)
            observer.add_in_flight_flow_run_id(flow_run_id)

            with patch.object(observer._client, "read_flow_run", read_flow_run):
                await self.consume(
                    observer,
                    suspension_event(flow_run_id, uuid.uuid4()),
                )
                await started.wait()

                if stop == "remove":
                    observer.remove_in_flight_flow_run_id(flow_run_id)
                else:
                    await stack.aclose()

                await cancelled.wait()
                callback.assert_not_called()

    def test_observe_flow_run_suspension_waits_for_initial_check(self, monkeypatch):
        flow_run_id = uuid.uuid4()
        suspension_request = FlowRunSuspensionRequest()
        watch_started = threading.Event()
        release_watch = threading.Event()
        entered_context = threading.Event()
        exit_context = threading.Event()
        errors: list[BaseException] = []

        class FakeFlowRunSuspendingObserver:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, observed_flow_run_id):
                assert observed_flow_run_id == flow_run_id
                watch_started.set()
                await asyncio.to_thread(release_watch.wait)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeFlowRunSuspendingObserver,
        )

        def enter_observer_context():
            try:
                with observe_flow_run_suspension(flow_run_id, suspension_request):
                    entered_context.set()
                    exit_context.wait(timeout=2)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=enter_observer_context)
        thread.start()

        assert watch_started.wait(timeout=2)
        assert not entered_context.wait(timeout=2.2)

        release_watch.set()
        assert entered_context.wait(timeout=2)

        exit_context.set()
        thread.join(timeout=2)

        assert not thread.is_alive()
        assert not errors

    def test_observe_flow_run_suspension_stops_observer_interrupted_during_initial_check(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        watch_started = threading.Event()
        threads: list[threading.Thread] = []

        class FakeFlowRunSuspendingObserver:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, observed_flow_run_id):
                watch_started.set()
                # Retries until stopped, like the real observer while the API is
                # unavailable.
                while True:
                    await asyncio.sleep(0.01)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeFlowRunSuspendingObserver,
        )

        class InterruptedReadyEvent:
            def __init__(self, ready_event: ObserverReadyEvent):
                self._ready_event = ready_event

            def is_set(self) -> bool:
                return self._ready_event.is_set()

            def wait(self, timeout: float | None = None) -> bool:
                assert watch_started.wait(timeout=10)
                # Raises like the SIGTERM handler of the engine does.
                raise TerminationSignal(signal=signal.SIGTERM)

        def start_observer_with_interrupted_wait(*args, **kwargs):
            thread, ready_event, stop = _start_flow_run_suspension_observer(
                *args, **kwargs
            )
            threads.append(thread)
            return thread, InterruptedReadyEvent(ready_event), stop

        monkeypatch.setattr(
            "prefect._flow_run_suspension._start_flow_run_suspension_observer",
            start_observer_with_interrupted_wait,
        )

        with pytest.raises(TerminationSignal):
            with observe_flow_run_suspension(uuid.uuid4(), FlowRunSuspensionRequest()):
                pass

        (thread,) = threads
        thread.join(timeout=10)
        assert not thread.is_alive()

    async def test_observe_flow_run_suspension_async_waits_for_initial_check_without_blocking_event_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        flow_run_id = uuid.uuid4()
        test_loop = asyncio.get_running_loop()
        watch_started = asyncio.Event()
        release_watch = asyncio.Event()
        watch_released = False

        class FakeFlowRunSuspendingObserver:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, observed_flow_run_id):
                nonlocal watch_released
                assert observed_flow_run_id == flow_run_id
                test_loop.call_soon_threadsafe(watch_started.set)
                # Completes only if the caller's event loop keeps running.
                await asyncio.wait_for(
                    asyncio.wrap_future(
                        asyncio.run_coroutine_threadsafe(
                            release_watch.wait(), test_loop
                        )
                    ),
                    timeout=10,
                )
                watch_released = True

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeFlowRunSuspendingObserver,
        )

        entered_context = asyncio.Event()
        exit_context = asyncio.Event()

        async def run_with_observer():
            async with observe_flow_run_suspension_async(
                flow_run_id, FlowRunSuspensionRequest()
            ):
                entered_context.set()
                await exit_context.wait()

        observed = asyncio.create_task(run_with_observer())
        await watch_started.wait()
        assert not entered_context.is_set()

        release_watch.set()
        await asyncio.wait_for(entered_context.wait(), timeout=10)
        assert watch_released

        exit_context.set()
        await asyncio.wait_for(observed, timeout=10)

    async def test_observe_flow_run_suspension_async_exits_without_waiting_for_observer_shutdown(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        observer_exited = threading.Event()
        join = MagicMock()

        class FakeFlowRunSuspendingObserver:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                observer_exited.set()

            async def watch_flow_run_id(self, observed_flow_run_id):
                pass

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeFlowRunSuspendingObserver,
        )

        def start_observer_recording_join(*args, **kwargs):
            thread, ready_event, stop = _start_flow_run_suspension_observer(
                *args, **kwargs
            )
            monkeypatch.setattr(thread, "join", join)
            return thread, ready_event, stop

        monkeypatch.setattr(
            "prefect._flow_run_suspension._start_flow_run_suspension_observer",
            start_observer_recording_join,
        )

        async with observe_flow_run_suspension_async(
            uuid.uuid4(), FlowRunSuspensionRequest()
        ):
            pass

        join.assert_not_called()
        # The observer still shuts down after the context exits.
        assert await asyncio.to_thread(observer_exited.wait, 10)

    async def test_observe_flow_run_suspension_async_marks_suspension_request(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        flow_run_id = uuid.uuid4()
        suspension_request = FlowRunSuspensionRequest()
        suspended_state = Suspended()

        class FakeFlowRunSuspendingObserver:
            def __init__(self, on_suspended, **kwargs):
                self.on_suspended = on_suspended

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, observed_flow_run_id):
                self.on_suspended(observed_flow_run_id, suspended_state)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeFlowRunSuspendingObserver,
        )

        async with observe_flow_run_suspension_async(flow_run_id, suspension_request):
            assert suspension_request.get_state() is suspended_state

    async def test_observe_flow_run_suspension_async_stops_observer_cancelled_during_initial_check(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        test_loop = asyncio.get_running_loop()
        watch_started = asyncio.Event()
        observer_exited = threading.Event()

        class FakeFlowRunSuspendingObserver:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                observer_exited.set()

            async def watch_flow_run_id(self, observed_flow_run_id):
                test_loop.call_soon_threadsafe(watch_started.set)
                # Retries until stopped, like the real observer while the API is
                # unavailable.
                while True:
                    await asyncio.sleep(0.01)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeFlowRunSuspendingObserver,
        )

        async def run_with_observer():
            async with observe_flow_run_suspension_async(
                uuid.uuid4(), FlowRunSuspensionRequest()
            ):
                pass

        observed = asyncio.create_task(run_with_observer())
        await asyncio.wait_for(watch_started.wait(), timeout=10)
        observed.cancel()

        done, _ = await asyncio.wait([observed], timeout=10)
        assert observed in done
        assert observed.cancelled()
        assert await asyncio.to_thread(observer_exited.wait, 10)


class TestPrestartFlowRunSuspensionObserver:
    @pytest.fixture
    def release_watch(self) -> Generator[threading.Event, None, None]:
        release_watch = threading.Event()
        yield release_watch
        release_watch.set()

    @pytest.fixture
    def observer_exited(self) -> threading.Event:
        return threading.Event()

    @pytest.fixture
    def watch_started(self) -> threading.Event:
        return threading.Event()

    @pytest.fixture
    def suspended_state(self) -> State:
        return Suspended()

    @pytest.fixture(autouse=True)
    def fake_observer(
        self,
        monkeypatch: pytest.MonkeyPatch,
        release_watch: threading.Event,
        observer_exited: threading.Event,
        watch_started: threading.Event,
        suspended_state: State,
    ) -> None:
        class FakeFlowRunSuspendingObserver:
            def __init__(self, on_suspended, **kwargs):
                self.on_suspended = on_suspended

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                observer_exited.set()

            async def watch_flow_run_id(self, flow_run_id):
                watch_started.set()
                await asyncio.to_thread(release_watch.wait)
                self.on_suspended(flow_run_id, suspended_state)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeFlowRunSuspendingObserver,
        )

    def test_prestart_does_not_wait_for_initial_check(
        self,
        release_watch: threading.Event,
        observer_exited: threading.Event,
        suspended_state: State,
    ):
        flow_run_id = uuid.uuid4()

        with prestart_flow_run_suspension_observer(flow_run_id):
            prestarted_observer = adopt_prestarted_flow_run_suspension_observer(
                flow_run_id
            )
            assert prestarted_observer is not None
            assert not prestarted_observer.ready_event.is_set()
            assert adopt_prestarted_flow_run_suspension_observer(uuid.uuid4()) is None

            release_watch.set()

            assert prestarted_observer.ready_event.wait(timeout=2)
            assert prestarted_observer.suspension_request.get_state() is suspended_state

        assert adopt_prestarted_flow_run_suspension_observer(flow_run_id) is None
        assert observer_exited.is_set()

    def test_exit_removes_observer_when_body_raises(
        self, release_watch: threading.Event, observer_exited: threading.Event
    ):
        flow_run_id = uuid.uuid4()
        release_watch.set()

        with pytest.raises(ValueError):
            with prestart_flow_run_suspension_observer(flow_run_id):
                prestarted_observer = adopt_prestarted_flow_run_suspension_observer(
                    flow_run_id
                )
                assert prestarted_observer is not None
                assert prestarted_observer.ready_event.wait(timeout=2)
                raise ValueError("flow failed to load")

        assert adopt_prestarted_flow_run_suspension_observer(flow_run_id) is None
        assert observer_exited.is_set()

    def test_early_stop_does_not_wait_for_initial_check(
        self, release_watch: threading.Event
    ):
        flow_run_id = uuid.uuid4()
        stopped = threading.Event()

        with prestart_flow_run_suspension_observer(flow_run_id) as stop:
            prestarted_observer = adopt_prestarted_flow_run_suspension_observer(
                flow_run_id
            )
            assert prestarted_observer is not None
            stopper = threading.Thread(target=lambda: (stop(), stopped.set()))
            stopper.start()

            assert stopped.wait(timeout=1)
            assert adopt_prestarted_flow_run_suspension_observer(flow_run_id) is None

        release_watch.set()
        assert prestarted_observer.ready_event.wait(timeout=2)

    @pytest.fixture
    def threads_in_first_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> "queue.Queue[threading.Thread]":
        threads_in_first_check: queue.Queue[threading.Thread] = queue.Queue()

        class FirstCheckNeverCompletes:
            def __init__(self, on_suspended, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id):
                threads_in_first_check.put(threading.current_thread())
                await asyncio.Event().wait()

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FirstCheckNeverCompletes,
        )
        return threads_in_first_check

    def test_stop_ends_an_observer_still_in_its_first_check(
        self, threads_in_first_check: "queue.Queue[threading.Thread]"
    ):
        flow_run_id = uuid.uuid4()

        with prestart_flow_run_suspension_observer(flow_run_id) as stop:
            prestarted_observer = adopt_prestarted_flow_run_suspension_observer(
                flow_run_id
            )
            assert prestarted_observer is not None
            observer_thread = threads_in_first_check.get(timeout=2)

            stop()

            observer_thread.join(timeout=2)
            assert not observer_thread.is_alive()
            assert prestarted_observer.ready_event.is_set()

    def test_exit_ends_an_observer_still_in_its_first_check(
        self, threads_in_first_check: "queue.Queue[threading.Thread]"
    ):
        flow_run_id = uuid.uuid4()

        with prestart_flow_run_suspension_observer(flow_run_id):
            prestarted_observer = adopt_prestarted_flow_run_suspension_observer(
                flow_run_id
            )
            assert prestarted_observer is not None
            observer_thread = threads_in_first_check.get(timeout=2)

        observer_thread.join(timeout=2)
        assert not observer_thread.is_alive()
        assert prestarted_observer.ready_event.is_set()

    def test_exit_does_not_wait_for_an_observer_stopped_early(
        self, watch_started: threading.Event
    ):
        # Once the fake observer's first check starts, its thread cannot exit
        # until `release_watch` is set, so a join on exit would take its full
        # timeout.
        prestart = prestart_flow_run_suspension_observer(uuid.uuid4())
        stop = prestart.__enter__()
        assert watch_started.wait(timeout=2)
        stop()

        started = time.monotonic()
        prestart.__exit__(None, None, None)

        assert time.monotonic() - started < 1

    def test_exit_does_not_wait_for_an_observer_that_is_not_ready(
        self, watch_started: threading.Event
    ):
        # Once the fake observer's first check starts, its thread cannot exit
        # until `release_watch` is set, so a join on exit would take its full
        # timeout.
        prestart = prestart_flow_run_suspension_observer(uuid.uuid4())
        prestart.__enter__()
        assert watch_started.wait(timeout=2)

        started = time.monotonic()
        prestart.__exit__(None, None, None)

        assert time.monotonic() - started < 1

    def test_exit_does_not_wait_when_stop_marks_unready_observer_ready(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        release_thread = threading.Event()
        ready_event = ObserverReadyEvent()
        thread = threading.Thread(target=release_thread.wait, daemon=True)
        thread.start()

        monkeypatch.setattr(
            "prefect._flow_run_suspension._start_flow_run_suspension_observer",
            lambda flow_run_id, suspension_request: (
                thread,
                ready_event,
                ready_event.set,
            ),
        )

        try:
            prestart = prestart_flow_run_suspension_observer(uuid.uuid4())
            prestart.__enter__()

            started = time.monotonic()
            prestart.__exit__(None, None, None)

            assert time.monotonic() - started < 1
            assert ready_event.is_set()
        finally:
            release_thread.set()
            thread.join(timeout=2)

    def test_no_observer_is_prestarted_without_an_api_url(self):
        flow_run_id = uuid.uuid4()

        with temporary_settings({PREFECT_API_URL: None}):
            with prestart_flow_run_suspension_observer(flow_run_id) as stop:
                assert (
                    adopt_prestarted_flow_run_suspension_observer(flow_run_id) is None
                )
                stop()

    def test_exit_keeps_a_newer_observer_for_the_same_flow_run(
        self, release_watch: threading.Event
    ):
        flow_run_id = uuid.uuid4()
        release_watch.set()

        with prestart_flow_run_suspension_observer(flow_run_id) as stop_first:
            with prestart_flow_run_suspension_observer(flow_run_id):
                newer_observer = adopt_prestarted_flow_run_suspension_observer(
                    flow_run_id
                )
                stop_first()

                assert (
                    adopt_prestarted_flow_run_suspension_observer(flow_run_id)
                    is newer_observer
                )


class TestStartFlowRunSuspensionObserver:
    @pytest.fixture
    def release_check(self) -> Generator[threading.Event, None, None]:
        release_check = threading.Event()
        yield release_check
        release_check.set()

    @pytest.fixture
    def cleanup_finished(self) -> threading.Event:
        return threading.Event()

    @pytest.fixture
    def loops_in_first_check(
        self,
        monkeypatch: pytest.MonkeyPatch,
        release_check: threading.Event,
        cleanup_finished: threading.Event,
    ) -> "queue.Queue[asyncio.AbstractEventLoop]":
        loops_in_first_check: queue.Queue[asyncio.AbstractEventLoop] = queue.Queue()

        class FirstCheckBlocksTheLoop:
            def __init__(self, on_suspended, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                await asyncio.sleep(0.01)
                cleanup_finished.set()

            async def watch_flow_run_id(self, flow_run_id):
                loops_in_first_check.put(asyncio.get_running_loop())
                # Blocking holds the loop thread, so a callback queued while the
                # check is blocked runs only after the check returns.
                release_check.wait(timeout=5)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FirstCheckBlocksTheLoop,
        )
        return loops_in_first_check

    def test_stop_during_first_check_does_not_cancel_cleanup_after_check_finishes(
        self,
        loops_in_first_check: "queue.Queue[asyncio.AbstractEventLoop]",
        release_check: threading.Event,
        cleanup_finished: threading.Event,
    ):
        thread, ready_event, stop = _start_flow_run_suspension_observer(
            uuid.uuid4(), FlowRunSuspensionRequest()
        )
        loops_in_first_check.get(timeout=2)

        stop()
        release_check.set()

        thread.join(timeout=2)
        assert not thread.is_alive()
        assert ready_event.is_set()
        assert cleanup_finished.is_set()

    def test_stop_twice_queues_one_cancel(
        self,
        monkeypatch: pytest.MonkeyPatch,
        loops_in_first_check: "queue.Queue[asyncio.AbstractEventLoop]",
        release_check: threading.Event,
    ):
        thread, _, stop = _start_flow_run_suspension_observer(
            uuid.uuid4(), FlowRunSuspensionRequest()
        )
        loop = loops_in_first_check.get(timeout=2)
        queued_callbacks: list[Callable[..., object]] = []
        call_soon_threadsafe = loop.call_soon_threadsafe

        def record_queued_callback(callback, *args, **kwargs):
            queued_callbacks.append(callback)
            return call_soon_threadsafe(callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_soon_threadsafe", record_queued_callback)

        stop()
        stop()
        callbacks_queued_by_stop = len(queued_callbacks)
        release_check.set()

        thread.join(timeout=2)
        assert not thread.is_alive()
        assert callbacks_queued_by_stop == 1

    def test_stop_before_the_event_loop_starts_skips_the_first_check(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        first_check_entered = threading.Event()

        class FirstCheckNeverCompletes:
            def __init__(self, on_suspended, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id):
                first_check_entered.set()
                await asyncio.Event().wait()

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FirstCheckNeverCompletes,
        )

        loop_start_gate = threading.Event()
        run = asyncio.run

        def run_after_gate(main, **kwargs):
            loop_start_gate.wait(timeout=5)
            return run(main, **kwargs)

        monkeypatch.setattr("prefect._flow_run_suspension.asyncio.run", run_after_gate)

        try:
            thread, ready_event, stop = _start_flow_run_suspension_observer(
                uuid.uuid4(), FlowRunSuspensionRequest()
            )
            stop()
        finally:
            loop_start_gate.set()

        thread.join(timeout=2)
        assert not thread.is_alive()
        assert not first_check_entered.is_set()
        assert ready_event.is_set()


class TestSharedFlowRunSuspensionObserver:
    async def test_concurrent_runs_share_single_observer_and_dispatch_independently(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        instances: list[Any] = []
        threads: set[threading.Thread] = set()
        exited = threading.Event()

        class FakeSharedObserver:
            def __init__(self, on_suspended, **kwargs):
                self.on_suspended = on_suspended
                self.watched: list[uuid.UUID] = []
                self.removed: list[uuid.UUID] = []
                instances.append(self)

            async def __aenter__(self):
                threads.add(threading.current_thread())
                return self

            async def __aexit__(self, *exc_info):
                exited.set()

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                self.watched.append(flow_run_id)

            def remove_in_flight_flow_run_id(self, flow_run_id: uuid.UUID):
                self.removed.append(flow_run_id)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeSharedObserver,
        )

        flow_run_1 = uuid.uuid4()
        flow_run_2 = uuid.uuid4()
        request_1 = FlowRunSuspensionRequest()
        request_2 = FlowRunSuspensionRequest()
        suspended_state = Suspended()

        async with observe_flow_run_suspension_async(flow_run_1, request_1):
            async with observe_flow_run_suspension_async(flow_run_2, request_2):
                assert len(instances) == 1
                assert len(threads) == 1
                assert set(instances[0].watched) == {flow_run_1, flow_run_2}

                instances[0].on_suspended(flow_run_1, suspended_state)
                assert request_1.get_state() is suspended_state
                assert request_2.get_state() is None

            async for attempt in retry_asserts():
                with attempt:
                    assert flow_run_2 in instances[0].removed
            assert not exited.is_set()

        assert await asyncio.to_thread(exited.wait, 5)
        assert flow_run_1 in instances[0].removed

    def test_idle_shutdown_and_restart_for_subsequent_run(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        instances: list[object] = []
        threads: list[threading.Thread] = []
        exits = 0

        class FakeSharedObserver:
            def __init__(self, on_suspended, **kwargs):
                instances.append(self)

            async def __aenter__(self):
                threads.append(threading.current_thread())
                return self

            async def __aexit__(self, *exc_info):
                nonlocal exits
                exits += 1

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                pass

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeSharedObserver,
        )

        with observe_flow_run_suspension(uuid.uuid4(), FlowRunSuspensionRequest()):
            pass

        assert len(instances) == 1
        assert exits == 1
        assert not threads[0].is_alive()

        with observe_flow_run_suspension(uuid.uuid4(), FlowRunSuspensionRequest()):
            pass

        assert len(instances) == 2
        assert len(threads) == 2
        assert threads[0] is not threads[1]
        assert exits == 2
        assert not threads[1].is_alive()

    async def test_sync_exit_does_not_block_joining_while_sibling_is_active(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        exited = threading.Event()

        class FakeSharedObserver:
            def __init__(self, on_suspended, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                exited.set()

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                pass

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeSharedObserver,
        )

        def run_sync_watch() -> float:
            with observe_flow_run_suspension(uuid.uuid4(), FlowRunSuspensionRequest()):
                started = time.monotonic()
            return time.monotonic() - started

        async with observe_flow_run_suspension_async(
            uuid.uuid4(), FlowRunSuspensionRequest()
        ):
            elapsed = await asyncio.to_thread(run_sync_watch)
            assert elapsed < 1.0
            assert not exited.is_set()

        assert await asyncio.to_thread(exited.wait, 5)

    async def test_different_connection_settings_use_separate_observers(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        instances: list[object] = []

        class FakeSharedObserver:
            def __init__(self, on_suspended, **kwargs):
                instances.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                pass

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeSharedObserver,
        )

        async with AsyncExitStack() as stack:
            with temporary_settings({"api.url": "http://api-a.local/api"}):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=10
                    )
                )
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=10
                    )
                )
                assert len(instances) == 1

                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=5
                    )
                )
                assert len(instances) == 2

            with temporary_settings({"api.url": "http://api-b.local/api"}):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=10
                    )
                )
                assert len(instances) == 3

            with temporary_settings(
                {
                    "api.url": "http://api-a.local/api",
                    "client.custom_headers": {"Authorization": "Bearer token-1"},
                }
            ):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=10
                    )
                )
                assert len(instances) == 4

            with temporary_settings(
                {
                    "api.url": "http://api-a.local/api",
                    "client.custom_headers": {"Authorization": "Bearer token-2"},
                }
            ):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=10
                    )
                )
                assert len(instances) == 5

            with temporary_settings(
                {
                    "api.url": "http://api-a.local/api",
                    "api.tls_insecure_skip_verify": True,
                }
            ):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=10
                    )
                )
                assert len(instances) == 6

            with temporary_settings(
                {
                    "api.url": "http://api-a.local/api",
                    "api.ssl_cert_file": "/tmp/custom-ca.pem",
                }
            ):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=10
                    )
                )
                assert len(instances) == 7

            with temporary_settings(
                {
                    "api.url": "http://api-a.local/api",
                    "api.request_timeout": 15.0,
                }
            ):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        uuid.uuid4(), FlowRunSuspensionRequest(), polling_interval=10
                    )
                )
                assert len(instances) == 8

    async def test_failure_during_startup_sets_ready_and_allows_recovery(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        attempts = 0
        suspended_state = Suspended()

        class FlakyObserver:
            def __init__(self, on_suspended, **kwargs):
                self.on_suspended = on_suspended

            async def __aenter__(self):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("startup failure")
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                self.on_suspended(flow_run_id, suspended_state)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FlakyObserver,
        )

        # First run encounters startup failure: must not hang and must degrade cleanly.
        request_1 = FlowRunSuspensionRequest()
        async with observe_flow_run_suspension_async(uuid.uuid4(), request_1):
            assert request_1.get_state() is None

        # Next run starts a fresh observer that succeeds.
        request_2 = FlowRunSuspensionRequest()
        async with observe_flow_run_suspension_async(uuid.uuid4(), request_2):
            assert request_2.get_state() is suspended_state

        assert attempts == 2

    async def test_shared_observer_stays_alive_across_outage_so_existing_runs_recover(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        instances: list[Any] = []
        first_exited = threading.Event()

        class RecoveringObserver:
            def __init__(self, on_suspended, on_failure=None, **kwargs):
                self.on_suspended = on_suspended
                self.on_failure = on_failure
                self.index = len(instances)
                instances.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                if self.index == 0:
                    first_exited.set()

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                pass

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            RecoveringObserver,
        )

        flow_run_1 = uuid.uuid4()
        flow_run_2 = uuid.uuid4()
        request_1 = FlowRunSuspensionRequest()
        request_2 = FlowRunSuspensionRequest()
        suspended_state_1 = Suspended()
        suspended_state_2 = Suspended()

        async with observe_flow_run_suspension_async(flow_run_1, request_1):
            assert len(instances) == 1
            # Do not pass an on_failure callback that shuts down the shared
            # observer before ObservationDelivery can recover after an outage.
            assert instances[0].on_failure is None
            assert not first_exited.is_set()

            async with observe_flow_run_suspension_async(flow_run_2, request_2):
                assert len(instances) == 1
                instances[0].on_suspended(flow_run_1, suspended_state_1)
                instances[0].on_suspended(flow_run_2, suspended_state_2)
                assert request_1.get_state() is suspended_state_1
                assert request_2.get_state() is suspended_state_2

        assert await asyncio.to_thread(first_exited.wait, 5)

    async def test_concurrent_initial_checks_do_not_block_each_other(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        blocked_run_id = uuid.uuid4()
        fast_run_id = uuid.uuid4()
        blocked_started = threading.Event()
        release_blocked = threading.Event()

        class BlockingInitialCheckObserver:
            def __init__(self, on_suspended, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                if flow_run_id == blocked_run_id:
                    blocked_started.set()
                    await asyncio.to_thread(release_blocked.wait)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            BlockingInitialCheckObserver,
        )

        async def watch_blocked():
            async with observe_flow_run_suspension_async(
                blocked_run_id, FlowRunSuspensionRequest()
            ):
                pass

        blocked_task = asyncio.create_task(watch_blocked())
        try:
            assert await asyncio.to_thread(blocked_started.wait, 5)

            async with observe_flow_run_suspension_async(
                fast_run_id, FlowRunSuspensionRequest()
            ):
                assert not blocked_task.done()
        finally:
            release_blocked.set()
            await asyncio.wait_for(blocked_task, timeout=5)

    async def test_polling_batches_more_than_200_watched_flow_runs(self):
        notified: list[uuid.UUID] = []
        observer = FlowRunSuspendingObserver(
            on_suspended=lambda flow_run_id, _state: notified.append(flow_run_id)
        )
        flow_run_ids = [uuid.uuid4() for _ in range(250)]
        suspended_state = Suspended()
        batch_sizes: list[int] = []

        async def read_flow_runs(*, flow_run_filter: FlowRunFilter):
            assert flow_run_filter.id is not None
            assert flow_run_filter.id.any_ is not None
            batch = list(flow_run_filter.id.any_)
            batch_sizes.append(len(batch))
            return [
                MagicMock(id=flow_run_id, state=suspended_state)
                for flow_run_id in batch
            ]

        async with observer:
            for flow_run_id in flow_run_ids:
                observer.add_in_flight_flow_run_id(flow_run_id)

            with patch.object(observer._client, "read_flow_runs", read_flow_runs):
                await observer._check_for_suspended_flow_runs()

        assert batch_sizes == [200, 50]
        assert set(notified) == set(flow_run_ids)

    async def test_polling_pages_through_small_server_limit(self):
        notified: list[uuid.UUID] = []
        observer = FlowRunSuspendingObserver(
            on_suspended=lambda flow_run_id, _state: notified.append(flow_run_id)
        )
        flow_run_1 = uuid.uuid4()
        flow_run_2 = uuid.uuid4()
        suspended_state = Suspended()
        calls = 0

        async def read_flow_runs(*, flow_run_filter: FlowRunFilter):
            nonlocal calls
            calls += 1
            assert flow_run_filter.id is not None
            assert flow_run_filter.id.any_ is not None
            # Simulate a server API limit of 1 item per response.
            first_id = list(flow_run_filter.id.any_)[0]
            return [MagicMock(id=first_id, state=suspended_state)]

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_1)
            observer.add_in_flight_flow_run_id(flow_run_2)

            with patch.object(observer._client, "read_flow_runs", read_flow_runs):
                await observer._check_for_suspended_flow_runs()

        assert calls == 2
        assert set(notified) == {flow_run_1, flow_run_2}

    async def test_polling_dispatches_each_page_before_subsequent_page_fails(self):
        notified: list[uuid.UUID] = []
        observer = FlowRunSuspendingObserver(
            on_suspended=lambda flow_run_id, _state: notified.append(flow_run_id)
        )
        flow_run_1 = uuid.uuid4()
        flow_run_2 = uuid.uuid4()
        suspended_state = Suspended()
        calls = 0
        first_returned_id: uuid.UUID | None = None

        async def read_flow_runs(*, flow_run_filter: FlowRunFilter):
            nonlocal calls, first_returned_id
            calls += 1
            assert flow_run_filter.id is not None
            assert flow_run_filter.id.any_ is not None
            if calls == 1:
                first_returned_id = next(iter(flow_run_filter.id.any_))
                return [MagicMock(id=first_returned_id, state=suspended_state)]
            raise RuntimeError("page 2 failed")

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_1)
            observer.add_in_flight_flow_run_id(flow_run_2)

            with patch.object(observer._client, "read_flow_runs", read_flow_runs):
                with pytest.raises(RuntimeError, match="page 2 failed"):
                    await observer._check_for_suspended_flow_runs()

        assert calls == 2
        assert first_returned_id is not None
        assert notified == [first_returned_id]

    async def test_thread_start_failure_cleans_up_registry_and_releases_waiters(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect._flow_run_suspension import _shared_observers

        instances: list[Any] = []
        suspended_state = Suspended()

        class FakeObserver:
            def __init__(self, on_suspended, **kwargs):
                self.on_suspended = on_suspended
                instances.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                self.on_suspended(flow_run_id, suspended_state)

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeObserver,
        )

        original_start = threading.Thread.start
        failed_once = False
        sibling_ready_event = None

        def flaky_start(self: threading.Thread) -> None:
            nonlocal failed_once, sibling_ready_event
            if not failed_once:
                failed_once = True
                # Simulate a concurrent run attaching before thread.start() fails.
                from prefect._flow_run_suspension import (
                    _start_flow_run_suspension_observer,
                )

                _, sibling_ready_event, _ = _start_flow_run_suspension_observer(
                    uuid.uuid4(), FlowRunSuspensionRequest()
                )
                assert not sibling_ready_event.is_set()
                raise RuntimeError("can't start new thread")
            original_start(self)

        monkeypatch.setattr(threading.Thread, "start", flaky_start)

        with pytest.raises(RuntimeError, match="can't start new thread"):
            async with observe_flow_run_suspension_async(
                uuid.uuid4(), FlowRunSuspensionRequest()
            ):
                pass

        assert sibling_ready_event is not None
        assert sibling_ready_event.is_set()
        assert len(_shared_observers) == 0

        # The next run must start a fresh observer and get its ready signal.
        request_2 = FlowRunSuspensionRequest()
        async with observe_flow_run_suspension_async(uuid.uuid4(), request_2):
            assert request_2.get_state() is suspended_state

        assert len(instances) == 1

    async def test_thread_start_failure_sync_sibling_exits_cleanly(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect._flow_run_suspension import _shared_observers

        class FakeObserver:
            def __init__(self, on_suspended, **kwargs):
                self.on_suspended = on_suspended

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                pass

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeObserver,
        )

        sibling_attached = threading.Event()
        sibling_errors: list[BaseException] = []
        sibling_entered = threading.Event()

        def run_sibling() -> None:
            try:
                with observe_flow_run_suspension(
                    uuid.uuid4(), FlowRunSuspensionRequest()
                ):
                    sibling_entered.set()
            except BaseException as exc:
                sibling_errors.append(exc)

        original_start = threading.Thread.start
        caller_context = contextvars.copy_context()
        sibling_thread = threading.Thread(
            target=caller_context.run, args=(run_sibling,), daemon=True
        )

        def failing_start(self: threading.Thread) -> None:
            original_start(sibling_thread)
            # Wait until sibling attaches to the unstarted shared observer
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if _shared_observers:
                    shared = next(iter(_shared_observers.values()))
                    if len(shared._watches) == 2:
                        sibling_attached.set()
                        break
                time.sleep(0.005)
            assert sibling_attached.is_set()
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(threading.Thread, "start", failing_start)

        with pytest.raises(RuntimeError, match="can't start new thread"):
            with observe_flow_run_suspension(uuid.uuid4(), FlowRunSuspensionRequest()):
                pass

        sibling_thread.join(timeout=5)
        assert not sibling_thread.is_alive()
        assert sibling_entered.is_set()
        assert sibling_errors == []
        assert len(_shared_observers) == 0

    async def test_cancelling_initial_check_before_start_cleans_up_tasks_and_pending_watches(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect._flow_run_suspension import (
            _shared_observers,
            _SuspensionWatchEntry,
        )

        class FakeObserver:
            def __init__(self, on_suspended, **kwargs):
                self.on_suspended = on_suspended

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                pass

            def remove_in_flight_flow_run_id(self, flow_run_id: uuid.UUID) -> None:
                pass

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeObserver,
        )

        async with observe_flow_run_suspension_async(
            uuid.uuid4(), FlowRunSuspensionRequest()
        ):
            shared = next(iter(_shared_observers.values()))
            loop = shared._loop
            assert loop is not None

            cancelled_watches: list[_SuspensionWatchEntry] = []
            done = threading.Event()

            def cancel_before_first_step() -> None:
                for _ in range(100):
                    watch = _SuspensionWatchEntry(
                        flow_run_id=uuid.uuid4(),
                        suspension_request=FlowRunSuspensionRequest(),
                    )
                    shared.add_watch_locked(watch)
                    shared._start_pending_watches()
                    shared._watches.discard(watch)
                    watch.stopped = True
                    # Cancel immediately in the same loop turn before the
                    # coroutine takes its first step.
                    shared._on_watch_stopped(watch, should_shutdown=False)
                    cancelled_watches.append(watch)
                loop.call_soon(done.set)

            loop.call_soon_threadsafe(cancel_before_first_step)
            assert await asyncio.to_thread(done.wait, 5.0)

            # Yield once more on the observer loop so all done callbacks run.
            drained = threading.Event()
            loop.call_soon_threadsafe(lambda: loop.call_soon(drained.set))
            assert await asyncio.to_thread(drained.wait, 5.0)

            assert len(shared._watch_tasks) == 0
            assert len(shared._pending_ready) == 0
            assert all(w.ready_event.is_set() for w in cancelled_watches)

    def test_stopping_watch_before_loop_published_marks_ready_and_clears_pending(self):
        from prefect._flow_run_suspension import (
            _get_shared_observer_key,
            _SharedFlowRunSuspensionObserver,
            _SuspensionWatchEntry,
        )

        key = _get_shared_observer_key(FlowRunSuspendingObserver, 10.0)
        shared = _SharedFlowRunSuspensionObserver(
            key=key,
            observer_cls=FlowRunSuspendingObserver,
            polling_interval=10.0,
            context=contextvars.copy_context(),
        )
        sibling = _SuspensionWatchEntry(
            flow_run_id=uuid.uuid4(),
            suspension_request=FlowRunSuspensionRequest(),
        )
        watch = _SuspensionWatchEntry(
            flow_run_id=uuid.uuid4(),
            suspension_request=FlowRunSuspensionRequest(),
        )
        shared.add_watch_locked(sibling)
        shared.add_watch_locked(watch)

        assert shared._loop is None
        assert watch in shared._pending_ready

        shared.stop_watch(watch)

        assert watch not in shared._pending_ready
        assert watch.ready_event.is_set()
        assert sibling in shared._pending_ready
        assert not shared.is_stopping

    async def test_fork_resets_shared_observer_state(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from prefect._flow_run_suspension import (
            _reset_shared_observers_after_fork,
            _shared_observers,
        )

        instances: list[Any] = []

        class FakeObserver:
            def __init__(self, on_suspended, **kwargs):
                self.on_suspended = on_suspended
                instances.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                pass

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            FakeObserver,
        )

        async with observe_flow_run_suspension_async(
            uuid.uuid4(), FlowRunSuspensionRequest()
        ):
            assert len(instances) == 1
            assert len(_shared_observers) == 1

            # Simulate a forked child inheriting the registry with a different PID.
            monkeypatch.setattr("prefect._flow_run_suspension.os.getpid", lambda: -1)
            async with observe_flow_run_suspension_async(
                uuid.uuid4(), FlowRunSuspensionRequest()
            ):
                assert len(instances) == 2

            # Simulate the POSIX after_in_child fork hook resetting the registry.
            _reset_shared_observers_after_fork()
            assert len(_shared_observers) == 0

            async with observe_flow_run_suspension_async(
                uuid.uuid4(), FlowRunSuspensionRequest()
            ):
                assert len(instances) == 3

    async def test_resumed_execution_does_not_inherit_previous_suspension(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        flow_run_id = uuid.uuid4()
        suspended_state_1 = Suspended(message="first suspension")
        suspended_state_2 = Suspended(message="second suspension")
        states = iter([suspended_state_1, Running()])
        read_calls = 0

        async def fake_read_flow_run(self, requested_id: uuid.UUID):
            nonlocal read_calls
            assert requested_id == flow_run_id
            read_calls += 1
            return MagicMock(id=flow_run_id, state=next(states))

        monkeypatch.setattr(
            "prefect.client.orchestration.PrefectClient.read_flow_run",
            fake_read_flow_run,
        )

        request_1 = FlowRunSuspensionRequest()
        request_2 = FlowRunSuspensionRequest()

        async with observe_flow_run_suspension_async(flow_run_id, request_1):
            assert request_1.get_state() is suspended_state_1
            assert read_calls == 1

            # Execution 2 starts after resume while execution 1 has not exited yet.
            async with observe_flow_run_suspension_async(flow_run_id, request_2):
                assert read_calls == 2
                assert request_2.get_state() is None

        # Verify a subsequent watch for the same flow_run_id still receives suspensions.
        states = iter([suspended_state_2])
        request_3 = FlowRunSuspensionRequest()
        async with observe_flow_run_suspension_async(flow_run_id, request_3):
            assert request_3.get_state() is suspended_state_2

    async def test_delayed_suspension_event_only_stops_old_overlapping_execution(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from datetime import timedelta

        from prefect.types._datetime import now

        flow_run_id = uuid.uuid4()
        base_time = now("UTC")
        running_1 = Running(timestamp=base_time)
        delayed_suspended_id = uuid.uuid4()
        delayed_suspended_occurred = base_time + timedelta(seconds=1)
        running_2 = Running(timestamp=base_time + timedelta(seconds=2))

        initial_states = iter([running_1, running_2])
        observers: list[
            tuple[FlowRunSuspendingObserver, asyncio.AbstractEventLoop]
        ] = []

        original_aenter = FlowRunSuspendingObserver.__aenter__

        async def recording_aenter(self: FlowRunSuspendingObserver):
            observer = await original_aenter(self)
            observers.append((observer, asyncio.get_running_loop()))
            return observer

        async def fake_read_flow_run(self, requested_id: uuid.UUID):
            assert requested_id == flow_run_id
            state = next(initial_states, running_2)
            return MagicMock(id=flow_run_id, state=state)

        monkeypatch.setattr(FlowRunSuspendingObserver, "__aenter__", recording_aenter)
        monkeypatch.setattr(
            "prefect.client.orchestration.PrefectClient.read_flow_run",
            fake_read_flow_run,
        )

        request_1 = FlowRunSuspensionRequest()
        request_2 = FlowRunSuspensionRequest()

        async with observe_flow_run_suspension_async(flow_run_id, request_1):
            async with observe_flow_run_suspension_async(flow_run_id, request_2):
                assert len(observers) == 2

                delayed_event = Event(
                    id=delayed_suspended_id,
                    occurred=delayed_suspended_occurred,
                    event="prefect.flow-run.Suspended",
                    resource={"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"},
                )
                for observer, loop in observers:
                    loop.call_soon_threadsafe(observer._handle_event, delayed_event)

                deadline = time.monotonic() + 5.0
                while request_1.get_state() is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)

                assert request_1.get_state() is not None
                assert request_2.get_state() is None

    async def test_resumed_execution_during_cleanup_gets_fresh_watch_checkpoint(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from datetime import timedelta

        from prefect._flow_run_suspension import _SharedFlowRunSuspensionObserver
        from prefect.types._datetime import now

        sibling_id = uuid.uuid4()
        flow_run_id = uuid.uuid4()
        base_time = now("UTC")
        running_1 = Running(timestamp=base_time)
        delayed_suspended_id = uuid.uuid4()
        delayed_suspended_occurred = base_time + timedelta(seconds=1)
        running_2 = Running(timestamp=base_time + timedelta(seconds=2))
        new_suspended_id = uuid.uuid4()
        new_suspended_occurred = base_time + timedelta(seconds=3)
        new_suspended_state = Suspended(
            id=new_suspended_id, timestamp=new_suspended_occurred
        )

        initial_states = iter([running_1, running_2, new_suspended_state])
        observers: list[
            tuple[FlowRunSuspendingObserver, asyncio.AbstractEventLoop]
        ] = []

        original_aenter = FlowRunSuspendingObserver.__aenter__

        async def recording_aenter(self: FlowRunSuspendingObserver):
            observer = await original_aenter(self)
            observers.append((observer, asyncio.get_running_loop()))
            return observer

        async def fake_read_flow_run(self, requested_id: uuid.UUID):
            if requested_id == sibling_id:
                return MagicMock(id=sibling_id, state=running_1)
            assert requested_id == flow_run_id
            state = next(initial_states, new_suspended_state)
            return MagicMock(id=flow_run_id, state=state)

        cleanup_entered = threading.Event()
        release_cleanup = threading.Event()
        original_on_watch_stopped = _SharedFlowRunSuspensionObserver._on_watch_stopped

        def gated_on_watch_stopped(
            self: _SharedFlowRunSuspensionObserver,
            watch,
            should_shutdown: bool,
        ) -> None:
            if watch.flow_run_id == flow_run_id and not cleanup_entered.is_set():
                cleanup_entered.set()
                release_cleanup.wait(timeout=5.0)
            original_on_watch_stopped(self, watch, should_shutdown)

        monkeypatch.setattr(FlowRunSuspendingObserver, "__aenter__", recording_aenter)
        monkeypatch.setattr(
            "prefect.client.orchestration.PrefectClient.read_flow_run",
            fake_read_flow_run,
        )
        monkeypatch.setattr(
            _SharedFlowRunSuspensionObserver,
            "_on_watch_stopped",
            gated_on_watch_stopped,
        )

        sibling_request = FlowRunSuspensionRequest()
        request_1 = FlowRunSuspensionRequest()
        request_2 = FlowRunSuspensionRequest()

        async with observe_flow_run_suspension_async(sibling_id, sibling_request):
            try:
                async with observe_flow_run_suspension_async(flow_run_id, request_1):
                    assert len(observers) == 1

                # Wait until gen 1's cleanup is queued and paused on the observer thread
                assert await asyncio.to_thread(cleanup_entered.wait, 5.0)

                async with observe_flow_run_suspension_async(flow_run_id, request_2):
                    # Gen 2 must not reuse the retiring watch on the shared observer
                    assert len(observers) == 2

                    # Deliver the delayed suspension event BEFORE cleanup even finishes,
                    # and also after cleanup finishes.
                    delayed_event = Event(
                        id=delayed_suspended_id,
                        occurred=delayed_suspended_occurred,
                        event="prefect.flow-run.Suspended",
                        resource={
                            "prefect.resource.id": f"prefect.flow-run.{flow_run_id}"
                        },
                    )
                    for observer, loop in observers:
                        loop.call_soon_threadsafe(observer._handle_event, delayed_event)

                    release_cleanup.set()
                    await asyncio.sleep(0.1)

                    for observer, loop in observers:
                        loop.call_soon_threadsafe(observer._handle_event, delayed_event)
                    await asyncio.sleep(0.1)

                    assert request_2.get_state() is None

                    # A real suspension after gen 2's checkpoint still stops gen 2
                    new_event = Event(
                        id=new_suspended_id,
                        occurred=new_suspended_occurred,
                        event="prefect.flow-run.Suspended",
                        resource={
                            "prefect.resource.id": f"prefect.flow-run.{flow_run_id}"
                        },
                    )
                    gen2_observer, gen2_loop = observers[1]
                    gen2_loop.call_soon_threadsafe(
                        gen2_observer._handle_event, new_event
                    )

                    deadline = time.monotonic() + 5.0
                    while request_2.get_state() is None and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)

                    assert request_2.get_state() is not None
                    assert request_2.get_state().id == new_suspended_id
            finally:
                release_cleanup.set()

    async def test_concurrent_deployment_flow_runs_share_real_observer_and_suspend_only_target(
        self, prefect_client
    ):
        both_started = asyncio.Event()
        started_count = 0
        release_runs = asyncio.Event()
        observer_threads_seen: list[int] = []

        @flow(name=f"shared-observer-target-{uuid.uuid4()}")
        async def wait_flow() -> str:
            nonlocal started_count
            started_count += 1
            if started_count == 2:
                observer_threads_seen.append(
                    sum(
                        1
                        for t in threading.enumerate()
                        if getattr(getattr(t, "_target", None), "__name__", None)
                        == "_observer_thread"
                    )
                )
                both_started.set()
            await release_runs.wait()
            return "done"

        flow_id = await prefect_client.create_flow(wait_flow)
        deployment_id = await prefect_client.create_deployment(
            flow_id=flow_id, name=f"shared-observer-{uuid.uuid4()}"
        )
        run_1 = await prefect_client.create_flow_run_from_deployment(deployment_id)
        run_2 = await prefect_client.create_flow_run_from_deployment(deployment_id)

        task_1 = asyncio.create_task(
            run_flow_async(wait_flow, flow_run=run_1, return_type="state")
        )
        task_2 = asyncio.create_task(
            run_flow_async(wait_flow, flow_run=run_2, return_type="state")
        )

        try:
            await asyncio.wait_for(both_started.wait(), timeout=15)
            assert observer_threads_seen == [1]

            await prefect_client.set_flow_run_state(run_1.id, Suspended(), force=True)
            # Wait briefly for the suspension event/poll to mark run_1's request
            # before releasing both runs to reach their completion boundary.
            async for attempt in retry_asserts(max_attempts=20, delay=0.1):
                with attempt:
                    req = _active_flow_run_suspension_requests.get(run_1.id)
                    assert req is not None and req.is_requested()

            release_runs.set()
            state_1, state_2 = await asyncio.wait_for(
                asyncio.gather(task_1, task_2, return_exceptions=True),
                timeout=15,
            )
        finally:
            release_runs.set()
            for task in (task_1, task_2):
                if not task.done():
                    task.cancel()

        assert isinstance(state_1, Pause) or (
            isinstance(state_1, State)
            and state_1.is_paused()
            and state_1.name == "Suspended"
        )
        assert isinstance(state_2, State) and state_2.is_completed()

    async def test_suspended_run_stays_suspended_when_shared_observer_fails_during_first_check(
        self,
        prefect_client: PrefectClient,
        monkeypatch: pytest.MonkeyPatch,
    ):

        body_ran = False

        @flow
        async def suspended_flow():
            nonlocal body_ran
            body_ran = True
            return "ran"

        flow_id = await prefect_client.create_flow(suspended_flow)
        deployment_id = await prefect_client.create_deployment(
            flow_id=flow_id, name=f"suspended-failure-{uuid.uuid4()}"
        )
        flow_run = await prefect_client.create_flow_run_from_deployment(deployment_id)
        await prefect_client.set_flow_run_state(flow_run.id, Suspended(), force=True)
        flow_run = await prefect_client.read_flow_run(flow_run.id)

        first_check_entered = threading.Event()
        release_first_check = threading.Event()
        failure_triggered = threading.Event()
        poll_failures = 0

        class DisconnectingSubscriber:
            async def __aenter__(self):
                raise ConnectionError("event stream disconnected")

            async def __aexit__(self, *exc_info):
                pass

        original_init = FlowRunSuspendingObserver.__init__

        def fast_polling_init(self, *args, **kwargs):
            kwargs["polling_interval"] = 0.05
            original_init(self, *args, **kwargs)

        original_read_flow_run = PrefectClient.read_flow_run

        async def held_read_flow_run(self, flow_run_id: uuid.UUID):
            if (
                flow_run_id == flow_run.id
                and not first_check_entered.is_set()
                and threading.current_thread() is not threading.main_thread()
            ):
                first_check_entered.set()
                await asyncio.to_thread(release_first_check.wait, 10.0)
            return await original_read_flow_run(self, flow_run_id)

        async def failing_read_flow_runs(self, *args, **kwargs):
            nonlocal poll_failures
            poll_failures += 1
            raise unavailable()

        original_handle_unavailable = FlowRunSuspendingObserver._handle_unavailable

        def recording_handle_unavailable(self, error):
            original_handle_unavailable(self, error)
            failure_triggered.set()

        monkeypatch.setattr(
            "prefect._internal.observers.get_events_subscriber",
            lambda **kwargs: DisconnectingSubscriber(),
        )
        monkeypatch.setattr(FlowRunSuspendingObserver, "__init__", fast_polling_init)
        monkeypatch.setattr(PrefectClient, "read_flow_run", held_read_flow_run)
        monkeypatch.setattr(PrefectClient, "read_flow_runs", failing_read_flow_runs)
        monkeypatch.setattr(
            FlowRunSuspendingObserver,
            "_handle_unavailable",
            recording_handle_unavailable,
        )

        run_task = asyncio.create_task(
            run_flow_async(suspended_flow, flow_run=flow_run, return_type="state")
        )
        try:
            assert await asyncio.to_thread(first_check_entered.wait, 10.0)
            assert await asyncio.to_thread(failure_triggered.wait, 10.0)
            assert poll_failures >= 3

            # The shared observer's failure shutdown must not cancel the active
            # run's pending first check or unblock it to transition to Running.
            await asyncio.sleep(0.1)
            assert not run_task.done()

            release_first_check.set()
            with pytest.raises(Pause) as exc_info:
                await asyncio.wait_for(run_task, timeout=10.0)
        finally:
            release_first_check.set()
            if not run_task.done():
                run_task.cancel()

        assert not body_ran
        assert (
            exc_info.value.state is not None
            and exc_info.value.state.is_paused()
            and exc_info.value.state.name == "Suspended"
        )
        server_run = await original_read_flow_run(prefect_client, flow_run.id)
        assert (
            server_run.state is not None
            and server_run.state.is_paused()
            and server_run.state.name == "Suspended"
        )

    async def test_pending_confirmation_survives_shared_observer_failure_and_raises_pause(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):

        flow_run_id = uuid.uuid4()
        initial_ts = now("UTC")
        suspended_occurred = initial_ts + timedelta(seconds=1)
        resumed_ts = initial_ts + timedelta(seconds=2)
        suspended_state_id = uuid.uuid4()

        stream_connections = 0
        watch_ready = threading.Event()
        confirmation_entered = threading.Event()
        release_confirmation = threading.Event()
        failure_triggered = threading.Event()
        poll_failures = 0
        read_calls = 0

        class ScriptedDisconnectSubscriber:
            def __init__(self, index: int):
                self._index = index

            async def __aenter__(self):
                if self._index > 0:
                    raise ConnectionError("event stream disconnected")
                return self

            async def __aexit__(self, *exc_info):
                pass

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._index == 0:
                    self._index = -1
                    await asyncio.to_thread(watch_ready.wait, 10.0)
                    return Event(
                        id=suspended_state_id,
                        occurred=suspended_occurred,
                        event="prefect.flow-run.Suspended",
                        resource={
                            "prefect.resource.id": f"prefect.flow-run.{flow_run_id}"
                        },
                    )
                await asyncio.to_thread(confirmation_entered.wait, 10.0)
                raise ConnectionError("event stream disconnected")

        def subscriber_factory(**kwargs):
            nonlocal stream_connections
            idx = stream_connections
            stream_connections += 1
            return ScriptedDisconnectSubscriber(idx)

        async def fake_read_flow_run(self, requested_id: uuid.UUID):
            nonlocal read_calls
            assert requested_id == flow_run_id
            read_calls += 1
            if read_calls == 1:
                return MagicMock(
                    id=flow_run_id,
                    state=Running(timestamp=initial_ts),
                )
            confirmation_entered.set()
            await asyncio.to_thread(release_confirmation.wait, 10.0)
            return MagicMock(
                id=flow_run_id,
                state=Running(timestamp=resumed_ts),
            )

        async def failing_read_flow_runs(self, *args, **kwargs):
            nonlocal poll_failures
            poll_failures += 1
            raise unavailable()

        original_handle_unavailable = FlowRunSuspendingObserver._handle_unavailable

        def recording_handle_unavailable(self, error):
            original_handle_unavailable(self, error)
            failure_triggered.set()

        monkeypatch.setattr(
            "prefect._internal.observers.get_events_subscriber",
            subscriber_factory,
        )
        monkeypatch.setattr(PrefectClient, "read_flow_run", fake_read_flow_run)
        monkeypatch.setattr(PrefectClient, "read_flow_runs", failing_read_flow_runs)
        monkeypatch.setattr(
            FlowRunSuspendingObserver,
            "_handle_unavailable",
            recording_handle_unavailable,
        )

        suspension_request = FlowRunSuspensionRequest()
        try:
            async with observe_flow_run_suspension_async(
                flow_run_id,
                suspension_request,
                polling_interval=0.05,
            ):
                watch_ready.set()
                assert await asyncio.to_thread(confirmation_entered.wait, 10.0)
                assert await asyncio.to_thread(failure_triggered.wait, 10.0)
                assert poll_failures >= 3

                release_confirmation.set()

                async for attempt in retry_asserts(max_attempts=20, delay=0.05):
                    with attempt:
                        assert suspension_request.is_requested()

                with pytest.raises(Pause) as exc_info:
                    suspension_request.raise_if_requested()

                assert exc_info.value.state is not None
                assert exc_info.value.state.id == suspended_state_id
                assert exc_info.value.state.is_paused()
                assert exc_info.value.state.name == "Suspended"
        finally:
            watch_ready.set()
            confirmation_entered.set()
            release_confirmation.set()

    async def test_stopping_last_watch_cancels_initial_check_once_before_client_closes(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        watch_entered = threading.Event()
        observer_exited = threading.Event()
        events_order: list[str] = []
        cleanup_interrupted = False

        class CleanupCheckingObserver:
            def __init__(self, on_suspended, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                events_order.append("client_closed")
                observer_exited.set()

            async def watch_flow_run_id(self, flow_run_id: uuid.UUID):
                nonlocal cleanup_interrupted
                watch_entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    try:
                        # Simulate async HTTP response cleanup on cancellation.
                        await asyncio.sleep(0.05)
                        events_order.append("initial_check_cleaned_up")
                    except asyncio.CancelledError:
                        cleanup_interrupted = True
                        raise

        monkeypatch.setattr(
            "prefect._internal.observers.FlowRunSuspendingObserver",
            CleanupCheckingObserver,
        )

        thread, ready_event, stop = _start_flow_run_suspension_observer(
            uuid.uuid4(), FlowRunSuspensionRequest()
        )
        assert await asyncio.to_thread(watch_entered.wait, 5.0)

        stop()

        assert await asyncio.to_thread(observer_exited.wait, 5.0)
        await asyncio.to_thread(thread.join, 5.0)
        assert not thread.is_alive()
        assert ready_event.is_set()
        assert not cleanup_interrupted
        assert events_order == ["initial_check_cleaned_up", "client_closed"]

    async def test_stopping_last_watch_awaits_removed_watch_confirmation_cleanup_before_client_closes(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        flow_run_id = uuid.uuid4()
        initial_ts = now("UTC")
        suspended_occurred = initial_ts + timedelta(seconds=1)
        suspended_state_id = uuid.uuid4()

        watch_ready = threading.Event()
        confirmation_entered = threading.Event()
        events_order: list[str] = []
        cleanup_interrupted = False
        read_calls = 0

        class OneEventSubscriber:
            def __init__(self):
                self._sent = False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._sent:
                    self._sent = True
                    await asyncio.to_thread(watch_ready.wait, 10.0)
                    return Event(
                        id=suspended_state_id,
                        occurred=suspended_occurred,
                        event="prefect.flow-run.Suspended",
                        resource={
                            "prefect.resource.id": f"prefect.flow-run.{flow_run_id}"
                        },
                    )
                await asyncio.Event().wait()

        async def fake_read_flow_run(self, requested_id: uuid.UUID):
            nonlocal read_calls, cleanup_interrupted
            assert requested_id == flow_run_id
            read_calls += 1
            if read_calls == 1:
                return MagicMock(
                    id=flow_run_id,
                    state=Running(timestamp=initial_ts),
                )
            confirmation_entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                try:
                    # Simulate async HTTP response cleanup on cancellation.
                    await asyncio.sleep(0.05)
                    events_order.append("confirmation_cleaned_up")
                except asyncio.CancelledError:
                    cleanup_interrupted = True
                    raise

        original_client_aexit = PrefectClient.__aexit__

        async def recording_client_aexit(self, *exc_info):
            events_order.append("client_closed")
            return await original_client_aexit(self, *exc_info)

        monkeypatch.setattr(
            "prefect._internal.observers.get_events_subscriber",
            lambda **kwargs: OneEventSubscriber(),
        )
        monkeypatch.setattr(PrefectClient, "read_flow_run", fake_read_flow_run)
        monkeypatch.setattr(PrefectClient, "__aexit__", recording_client_aexit)

        thread, ready_event, stop = _start_flow_run_suspension_observer(
            flow_run_id, FlowRunSuspensionRequest()
        )
        try:
            await ready_event.wait_async()
            watch_ready.set()
            assert await asyncio.to_thread(confirmation_entered.wait, 5.0)

            stop()

            await asyncio.to_thread(thread.join, 5.0)
            assert not thread.is_alive()
        finally:
            watch_ready.set()
            stop()

        assert not cleanup_interrupted
        assert events_order == ["confirmation_cleaned_up", "client_closed"]

    async def test_failed_delivery_gives_new_runs_a_fresh_observer(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        flow_run_1 = uuid.uuid4()
        flow_run_2 = uuid.uuid4()
        initial_ts = now("UTC")
        suspended_occurred = initial_ts + timedelta(seconds=1)
        suspended_state_id = uuid.uuid4()

        observers: list[FlowRunSuspendingObserver] = []
        api_recovered = threading.Event()
        run_2_ready = threading.Event()
        run_2_reads = 0

        original_init = FlowRunSuspendingObserver.__init__

        def tracking_init(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            observers.append(self)

        class ScriptedSubscriber:
            def __init__(self, recovered: bool):
                self._recovered = recovered
                self._sent = False

            async def __aenter__(self):
                if not self._recovered:
                    raise ConnectionError("event stream disconnected")
                return self

            async def __aexit__(self, *exc_info):
                pass

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._sent:
                    self._sent = True
                    await asyncio.to_thread(run_2_ready.wait, 10.0)
                    return Event(
                        id=suspended_state_id,
                        occurred=suspended_occurred,
                        event="prefect.flow-run.Suspended",
                        resource={
                            "prefect.resource.id": f"prefect.flow-run.{flow_run_2}"
                        },
                    )
                await asyncio.Event().wait()

        async def fake_read_flow_run(self, requested_id: uuid.UUID):
            nonlocal run_2_reads
            if requested_id == flow_run_1:
                return MagicMock(id=flow_run_1, state=Running(timestamp=initial_ts))
            assert requested_id == flow_run_2
            run_2_reads += 1
            if run_2_reads == 1:
                return MagicMock(id=flow_run_2, state=Running(timestamp=initial_ts))
            return MagicMock(
                id=flow_run_2,
                state=State(
                    id=suspended_state_id,
                    type=StateType.PAUSED,
                    name="Suspended",
                    timestamp=suspended_occurred,
                ),
            )

        async def fake_read_flow_runs(self, *args, **kwargs):
            if not api_recovered.is_set():
                request = httpx2.Request("POST", "http://api/flow_runs/filter")
                raise httpx2.HTTPStatusError(
                    "403 Forbidden",
                    request=request,
                    response=httpx2.Response(403, request=request),
                )
            return []

        monkeypatch.setattr(FlowRunSuspendingObserver, "__init__", tracking_init)
        monkeypatch.setattr(
            "prefect._internal.observers.get_events_subscriber",
            lambda **kwargs: ScriptedSubscriber(api_recovered.is_set()),
        )
        monkeypatch.setattr(PrefectClient, "read_flow_run", fake_read_flow_run)
        monkeypatch.setattr(PrefectClient, "read_flow_runs", fake_read_flow_runs)

        request_1 = FlowRunSuspensionRequest()
        request_2 = FlowRunSuspensionRequest()
        try:
            async with observe_flow_run_suspension_async(
                flow_run_1, request_1, polling_interval=0.05
            ):
                async for attempt in retry_asserts(max_attempts=40, delay=0.05):
                    with attempt:
                        assert len(observers) == 1
                        assert observers[0].is_failed

                api_recovered.set()

                async with observe_flow_run_suspension_async(
                    flow_run_2, request_2, polling_interval=0.05
                ):
                    assert len(observers) == 2
                    assert not observers[1].is_failed
                    run_2_ready.set()

                    async for attempt in retry_asserts(max_attempts=40, delay=0.05):
                        with attempt:
                            assert request_2.is_requested()

                    state = request_2.get_state()
                    assert state is not None
                    assert state.id == suspended_state_id
        finally:
            api_recovered.set()
            run_2_ready.set()

    async def test_unavailable_delivery_keeps_shared_observer_for_recovery(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        flow_run_1 = uuid.uuid4()
        flow_run_2 = uuid.uuid4()
        initial_ts = now("UTC")
        suspended_occurred = initial_ts + timedelta(seconds=1)
        suspended_state_1_id = uuid.uuid4()
        suspended_state_2_id = uuid.uuid4()

        observers: list[FlowRunSuspendingObserver] = []
        unavailable_triggered = threading.Event()
        api_recovered = threading.Event()
        reads_by_run: dict[uuid.UUID, int] = {flow_run_1: 0, flow_run_2: 0}

        original_init = FlowRunSuspendingObserver.__init__
        original_handle_unavailable = FlowRunSuspendingObserver._handle_unavailable

        def tracking_init(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            observers.append(self)

        def recording_handle_unavailable(self, error):
            original_handle_unavailable(self, error)
            unavailable_triggered.set()

        class RecoveringSubscriber:
            def __init__(self):
                self._events = [
                    Event(
                        id=suspended_state_1_id,
                        occurred=suspended_occurred,
                        event="prefect.flow-run.Suspended",
                        resource={
                            "prefect.resource.id": f"prefect.flow-run.{flow_run_1}"
                        },
                    ),
                    Event(
                        id=suspended_state_2_id,
                        occurred=suspended_occurred,
                        event="prefect.flow-run.Suspended",
                        resource={
                            "prefect.resource.id": f"prefect.flow-run.{flow_run_2}"
                        },
                    ),
                ]

            async def __aenter__(self):
                if not api_recovered.is_set():
                    raise ConnectionError("event stream disconnected")
                return self

            async def __aexit__(self, *exc_info):
                pass

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self._events:
                    return self._events.pop(0)
                await asyncio.Event().wait()

        async def fake_read_flow_run(self, requested_id: uuid.UUID):
            reads_by_run[requested_id] += 1
            if reads_by_run[requested_id] == 1:
                return MagicMock(id=requested_id, state=Running(timestamp=initial_ts))
            state_id = (
                suspended_state_1_id
                if requested_id == flow_run_1
                else suspended_state_2_id
            )
            return MagicMock(
                id=requested_id,
                state=State(
                    id=state_id,
                    type=StateType.PAUSED,
                    name="Suspended",
                    timestamp=suspended_occurred,
                ),
            )

        async def fake_read_flow_runs(self, *args, **kwargs):
            if not api_recovered.is_set():
                raise unavailable()
            return []

        monkeypatch.setattr(
            "prefect._internal._observation_delivery.reconnect_delay",
            lambda attempt: 0.02,
        )
        monkeypatch.setattr(FlowRunSuspendingObserver, "__init__", tracking_init)
        monkeypatch.setattr(
            FlowRunSuspendingObserver,
            "_handle_unavailable",
            recording_handle_unavailable,
        )
        monkeypatch.setattr(
            "prefect._internal.observers.get_events_subscriber",
            lambda **kwargs: RecoveringSubscriber(),
        )
        monkeypatch.setattr(PrefectClient, "read_flow_run", fake_read_flow_run)
        monkeypatch.setattr(PrefectClient, "read_flow_runs", fake_read_flow_runs)

        request_1 = FlowRunSuspensionRequest()
        request_2 = FlowRunSuspensionRequest()
        try:
            async with observe_flow_run_suspension_async(
                flow_run_1, request_1, polling_interval=0.05
            ):
                assert await asyncio.to_thread(unavailable_triggered.wait, 10.0)
                assert len(observers) == 1
                assert not observers[0].is_failed

                async with observe_flow_run_suspension_async(
                    flow_run_2, request_2, polling_interval=0.05
                ):
                    assert len(observers) == 1
                    api_recovered.set()

                    async for attempt in retry_asserts(max_attempts=40, delay=0.05):
                        with attempt:
                            assert request_1.is_requested()
                            assert request_2.is_requested()
        finally:
            api_recovered.set()

    async def test_custom_headers_preserve_order_for_case_colliding_keys(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        flow_run_west = uuid.uuid4()
        flow_run_east = uuid.uuid4()
        initial_ts = now("UTC")
        observers: list[FlowRunSuspendingObserver] = []
        observed_regions: dict[uuid.UUID, str | None] = {}

        original_init = FlowRunSuspendingObserver.__init__

        def tracking_init(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            observers.append(self)

        class QuietSubscriber:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                pass

            def __aiter__(self):
                return self

            async def __anext__(self):
                await asyncio.Event().wait()

        async def recording_read_flow_run(self, requested_id: uuid.UUID):
            observed_regions[requested_id] = self._client.headers.get("x-region")
            return MagicMock(id=requested_id, state=Running(timestamp=initial_ts))

        monkeypatch.setattr(FlowRunSuspendingObserver, "__init__", tracking_init)
        monkeypatch.setattr(
            "prefect._internal.observers.get_events_subscriber",
            lambda **kwargs: QuietSubscriber(),
        )
        monkeypatch.setattr(PrefectClient, "read_flow_run", recording_read_flow_run)

        async with AsyncExitStack() as stack:
            with temporary_settings(
                {
                    "client.custom_headers": {
                        "X-Region": "east",
                        "x-region": "west",
                    }
                }
            ):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        flow_run_west, FlowRunSuspensionRequest()
                    )
                )

            with temporary_settings(
                {
                    "client.custom_headers": {
                        "x-region": "west",
                        "X-Region": "east",
                    }
                }
            ):
                await stack.enter_async_context(
                    observe_flow_run_suspension_async(
                        flow_run_east, FlowRunSuspensionRequest()
                    )
                )

            assert len(observers) == 2
            assert observed_regions == {
                flow_run_west: "west",
                flow_run_east: "east",
            }


CLOSE = object()
HANG = object()


class ScriptedConnection:
    """One events websocket connection, fed by the test."""

    def __init__(self, *items: object):
        self.items: asyncio.Queue[object] = asyncio.Queue()
        for item in items:
            self.send(item)

    def send(self, item: object) -> None:
        """Deliver an `Event`, raise an exception, or `CLOSE` the stream."""
        self.items.put_nowait(item)


class ScriptedEventStream:
    """
    Stands in for the events subscriber. Each connection attempt follows the
    next script entry: an exception fails setup, `HANG` never completes setup,
    an `asyncio.Event` completes setup once set, and a `ScriptedConnection`
    succeeds. Attempts beyond the script fail.
    """

    def __init__(self, *script: object):
        self.script = list(script)
        self.attempts = 0
        self.connections = 0
        self.exits = 0
        self.abandoned = 0
        self.factory_kwargs: dict[str, object] = {}
        self._connection: ScriptedConnection | None = None

    def __call__(self, **kwargs: object) -> "ScriptedEventStream":
        self.factory_kwargs = kwargs
        return self

    async def __aenter__(self) -> "ScriptedEventStream":
        self.attempts += 1
        entry = self.script.pop(0) if self.script else ConnectionError("down")
        if isinstance(entry, BaseException):
            raise entry
        try:
            if entry is HANG:
                await asyncio.Event().wait()
            if isinstance(entry, asyncio.Event):
                await entry.wait()
                entry = ScriptedConnection()
        except asyncio.CancelledError:
            self.abandoned += 1
            raise
        assert isinstance(entry, ScriptedConnection)
        self._connection = entry
        self.connections += 1
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.exits += 1
        self._connection = None

    def __aiter__(self) -> "ScriptedEventStream":
        return self

    async def __anext__(self) -> Event:
        assert self._connection is not None
        item = await self._connection.items.get()
        if item is CLOSE:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        assert isinstance(item, Event)
        return item


class ReconnectTimer:
    """Replaces reconnect delays with waits the test releases explicitly."""

    def __init__(self):
        self.delays: list[float] = []
        self._waiters: list[asyncio.Future[None]] = []

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        await waiter

    @property
    def pending(self) -> int:
        return sum(not waiter.done() for waiter in self._waiters)

    async def fire(self) -> None:
        """Release the next reconnect delay, waiting for it to start."""
        await until(lambda: self.pending > 0)
        waiter = next(waiter for waiter in self._waiters if not waiter.done())
        waiter.set_result(None)


class FakeAPI:
    """Stands in for the API client, serving current flow run states."""

    def __init__(self):
        self.cancelling: set[uuid.UUID] = set()
        self.suspended: dict[uuid.UUID, State] = {}
        self.states: dict[uuid.UUID, State] = {}
        self.failures: list[Exception] = []
        self.gate: asyncio.Event | None = None
        self.hold: Callable[[int], Awaitable[None]] | None = None
        self.reads = 0
        self.waiting = 0
        self.enters = 0
        self.exits = 0

    async def __aenter__(self) -> "FakeAPI":
        self.enters += 1
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.exits += 1

    async def read_flow_runs(self, flow_run_filter: FlowRunFilter) -> list[MagicMock]:
        self.reads += 1
        self.waiting += 1
        try:
            if self.hold is not None:
                await self.hold(self.reads)
            if self.gate is not None:
                await self.gate.wait()
        finally:
            self.waiting -= 1
        if self.failures:
            raise self.failures.pop(0)
        assert flow_run_filter.id is not None and flow_run_filter.state is not None
        assert flow_run_filter.id.any_ is not None
        assert flow_run_filter.state.type is not None
        assert flow_run_filter.state.type.any_ is not None
        requested = set(flow_run_filter.id.any_)
        if StateType.CANCELLING in flow_run_filter.state.type.any_:
            return [MagicMock(id=id) for id in requested & self.cancelling]
        if StateType.PAUSED in flow_run_filter.state.type.any_:
            return [
                MagicMock(id=id, state=self.suspended[id])
                for id in requested & self.suspended.keys()
            ]
        return []

    async def read_flow_run(self, flow_run_id: uuid.UUID) -> MagicMock:
        return MagicMock(state=self.states.get(flow_run_id))


class HeldReads:
    """Holds each API read until the test resolves it, in the order started."""

    def __init__(self):
        self.reads: list[asyncio.Future[None]] = []
        self.taken = 0

    async def __call__(self, read: int) -> None:
        read_completes = asyncio.get_running_loop().create_future()
        self.reads.append(read_completes)
        await read_completes

    async def next(self) -> asyncio.Future[None]:
        """Wait for the next read to start and return its outcome to resolve."""
        await until(lambda: len(self.reads) > self.taken)
        self.taken += 1
        return self.reads[self.taken - 1]


def unavailable() -> httpx2.HTTPStatusError:
    request = httpx2.Request("POST", "http://api/flow_runs/filter")
    return httpx2.HTTPStatusError(
        "unavailable", request=request, response=httpx2.Response(503, request=request)
    )


async def until(predicate: Callable[[], bool], timeout: float = 5) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.001)


def cancelling_event(flow_run_id: uuid.UUID) -> Event:
    return Event(
        id=uuid.uuid4(),
        event="prefect.flow-run.Cancelling",
        resource=Resource({"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"}),
    )


class RecoveryCase:
    """Drives one observer through its public interface for recovery tests."""

    def __init__(self, kind: str, api: FakeAPI):
        self.kind = kind
        self.api = api
        self.callback = MagicMock()
        self.on_failure = MagicMock()
        if kind == "cancelling":
            self.observer: FlowRunCancellingObserver | FlowRunSuspendingObserver = (
                FlowRunCancellingObserver(
                    on_cancelling=self.callback,
                    polling_interval=0.01,
                    on_failure=self.on_failure,
                )
            )
        else:
            self.observer = FlowRunSuspendingObserver(
                on_suspended=self.callback,
                polling_interval=0.01,
                on_failure=self.on_failure,
            )

    @property
    def notified(self) -> list[uuid.UUID]:
        return [call.args[0] for call in self.callback.call_args_list]

    def signal_by_polling(self, flow_run_id: uuid.UUID) -> None:
        """Make the server report the signal to current-state checks."""
        if self.kind == "cancelling":
            self.api.cancelling.add(flow_run_id)
        else:
            state = Suspended()
            self.api.suspended[flow_run_id] = state
            self.api.states[flow_run_id] = state

    def signal_event(self, flow_run_id: uuid.UUID) -> Event:
        """An event for the signal; only confirmation reads observe the state."""
        if self.kind == "cancelling":
            return cancelling_event(flow_run_id)
        state = Suspended()
        self.api.states[flow_run_id] = state
        return suspension_event(flow_run_id, state.id)


@pytest.fixture
def timer(monkeypatch: pytest.MonkeyPatch) -> ReconnectTimer:
    timer = ReconnectTimer()
    monkeypatch.setattr("prefect._internal._observation_delivery._sleep", timer.sleep)
    return timer


@pytest.fixture
def api() -> Generator[FakeAPI, None, None]:
    api = FakeAPI()
    with patch("prefect._internal.observers.get_client", return_value=api):
        yield api


@pytest.fixture
def stream() -> Generator[ScriptedEventStream, None, None]:
    stream = ScriptedEventStream()
    with patch("prefect._internal.observers.get_events_subscriber", stream):
        yield stream


@pytest.fixture(params=["cancelling", "suspending"])
def case(request: pytest.FixtureRequest, api: FakeAPI) -> RecoveryCase:
    return RecoveryCase(request.param, api)


RESTORED = "reconnected to the events stream and stopped polling"


def restored(caplog: pytest.LogCaptureFixture) -> int:
    return caplog.text.count(RESTORED)


async def assert_not_polling(api: FakeAPI) -> None:
    reads = api.reads
    await asyncio.sleep(0.1)
    assert api.reads == reads


@pytest.mark.usefixtures("timer")
class TestObserverRecovery:
    @pytest.fixture(autouse=True)
    def capture_logs(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level("DEBUG", logger="prefect.FlowRunCancellingObserver")
        caplog.set_level("DEBUG", logger="prefect.FlowRunSuspendingObserver")

    async def test_recovers_after_initial_connection_failure(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        connection = ScriptedConnection()
        stream.script = [ConnectionError("down"), connection]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            assert "Falling back to polling" in caplog.text

            await until(lambda: api.reads >= 3)
            await until(lambda: timer.pending == 1)
            await timer.fire()

            await until(lambda: restored(caplog) == 1)
            await assert_not_polling(api)

            connection.send(case.signal_event(flow_run_id))
            await until(lambda: case.notified == [flow_run_id])

        assert stream.factory_kwargs["reconnection_attempts"] == 0
        assert stream.exits == 1
        case.on_failure.assert_not_called()

    @pytest.mark.parametrize("ending", ["closed", "failed"])
    async def test_recovers_after_stream_ends(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
        ending: str,
    ):
        first, second = ScriptedConnection(), ScriptedConnection()
        stream.script = [first, second]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await assert_not_polling(api)

            first.send(
                CLOSE if ending == "closed" else ConnectionClosedError(None, None)
            )
            await until(lambda: api.reads >= 3)
            assert "Switching to polling mode until it reconnects" in caplog.text
            assert stream.exits == 1

            await timer.fire()
            await until(lambda: restored(caplog) == 1)
            await assert_not_polling(api)

            second.send(case.signal_event(flow_run_id))
            await until(lambda: case.notified == [flow_run_id])

        case.on_failure.assert_not_called()

    async def test_repeated_outages_recover_each_time(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        connections = [ScriptedConnection() for _ in range(3)]
        stream.script = list(connections)

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(uuid.uuid4())
            for cycle, connection in enumerate(connections[:-1], start=1):
                connection.send(CLOSE)
                await timer.fire()
                await until(lambda cycle=cycle: restored(caplog) == cycle)
            await assert_not_polling(api)

        assert stream.connections == 3
        assert stream.exits == 3

    async def test_keeps_polling_while_setup_hangs(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # Expire the setup deadline explicitly instead of racing a short
        # wall-clock timeout against polling, which loses under CI load.
        setup_timeout_seconds = 3600.0
        monkeypatch.setattr(
            "prefect._internal._observation_delivery.SETUP_TIMEOUT_SECONDS",
            setup_timeout_seconds,
        )
        setup_deadlines: list[asyncio.Timeout] = []
        real_timeout = asyncio.timeout

        def tracking_timeout(delay: float | None) -> asyncio.Timeout:
            deadline = real_timeout(delay)
            if delay == setup_timeout_seconds:
                setup_deadlines.append(deadline)
            return deadline

        monkeypatch.setattr(asyncio, "timeout", tracking_timeout)
        stream.script = [ConnectionError("down"), HANG, ScriptedConnection()]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: timer.pending == 1)
            await timer.fire()
            await until(lambda: stream.attempts == 2)

            case.signal_by_polling(flow_run_id)
            await until(lambda: case.notified == [flow_run_id])
            assert stream.abandoned == 0

            hanging_setup = setup_deadlines[-1]
            assert not hanging_setup.expired()
            hanging_setup.reschedule(asyncio.get_running_loop().time())
            await until(lambda: stream.abandoned == 1)
            await until(lambda: timer.pending == 1)
            assert "failed to reconnect to the events stream" in caplog.text
            await timer.fire()
            await until(lambda: restored(caplog) == 1)

        assert case.notified == [flow_run_id]
        case.on_failure.assert_not_called()

    async def test_flapping_connection_keeps_backing_off(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(
            "prefect._internal._observation_delivery.RECONNECT_MAX_DELAY_SECONDS", 8
        )
        # Every handshake succeeds, but each stream closes right away
        stream.script = [ScriptedConnection(CLOSE) for _ in range(7)]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            for attempt in range(2, 8):
                await until(lambda: timer.pending == 1)
                await timer.fire()
                await until(lambda attempt=attempt: stream.connections == attempt)

            case.signal_by_polling(flow_run_id)
            await until(lambda: case.notified == [flow_run_id])

        assert restored(caplog) == 0
        assert stream.exits == stream.connections
        # Jittered delays grow with each failed attempt and stay capped
        assert timer.delays[0] <= 1
        assert all(4 <= delay <= 8 for delay in timer.delays[3:])
        case.on_failure.assert_not_called()

    async def test_reports_failure_when_polling_fails_without_stream(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
    ):
        flow_run_ids = {uuid.uuid4(), uuid.uuid4()}
        captured: list[set[uuid.UUID]] = []
        case.on_failure.side_effect = captured.append
        api.failures = [ValueError("not retryable")]

        async with case.observer:
            for flow_run_id in flow_run_ids:
                case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: bool(captured))
            case.observer.add_in_flight_flow_run_id(uuid.uuid4())

        assert captured == [flow_run_ids]
        case.callback.assert_not_called()

    async def test_reports_failure_after_transient_polling_failures(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
    ):
        flow_run_id = uuid.uuid4()
        api.failures = [httpx2.ConnectError("down") for _ in range(3)]

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: case.on_failure.called)

        case.on_failure.assert_called_once_with({flow_run_id})

    async def test_failure_is_not_deferred_by_pending_setup(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        stream.script = [ConnectionError("down"), HANG]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: timer.pending == 1)
            await timer.fire()
            await until(lambda: stream.attempts == 2)

            api.failures = [ValueError("not retryable")]
            await until(lambda: case.on_failure.called)
            assert stream.abandoned == 1

        case.on_failure.assert_called_once_with({flow_run_id})

    async def test_poll_failure_does_not_override_established_stream(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        setup_completes = asyncio.Event()
        stream.script = [ConnectionError("down"), setup_completes]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: timer.pending == 1)
            await timer.fire()
            await until(lambda: stream.attempts == 2)

            api.gate = asyncio.Event()
            await until(lambda: api.waiting == 1)
            api.failures = [ValueError("not retryable")]
            # The poll fails and setup completes at the same time
            api.gate.set()
            setup_completes.set()

            await until(lambda: restored(caplog) == 1)
            await assert_not_polling(api)

        case.on_failure.assert_not_called()

    @pytest.mark.parametrize("first_failure", ["polling", "reconciliation"])
    async def test_failed_reconciliation_keeps_working_stream(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
        first_failure: str,
    ):
        held = HeldReads()
        api.hold = held
        connection = ScriptedConnection()
        stream.script = [ConnectionError("down"), connection]
        first_run, second_run, running = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

        async def exhaust_polling(first_poll: asyncio.Future[None]) -> None:
            first_poll.set_exception(unavailable())
            for _ in range(2):
                (await held.next()).set_exception(unavailable())

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(first_run)
            case.observer.add_in_flight_flow_run_id(second_run)
            case.observer.add_in_flight_flow_run_id(running)
            poll = await held.next()
            await timer.fire()
            reconciliation = await held.next()
            assert stream.connections == 1

            connection.send(case.signal_event(first_run))
            await until(lambda: case.notified == [first_run])

            if first_failure == "polling":
                await exhaust_polling(poll)
                reconciliation.set_exception(unavailable())
            else:
                reconciliation.set_exception(unavailable())
                await until(lambda: timer.pending == 1)
                await exhaust_polling(poll)
            await until(lambda: timer.pending == 1)
            await asyncio.sleep(0.1)
            assert held.taken == len(held.reads), "polling should have stopped"

            # The stream keeps delivering while both HTTP mechanisms are failing
            connection.send(case.signal_event(second_run))
            await until(lambda: case.notified == [first_run, second_run])
            assert stream.exits == 0
            case.on_failure.assert_not_called()
            assert restored(caplog) == 0

            # The handoff completes once the current state has been checked
            api.hold = None
            reads = api.reads
            await timer.fire()
            await until(lambda: restored(caplog) == 1)
            assert api.reads > reads

        case.on_failure.assert_not_called()

    @pytest.mark.parametrize("next_action", ["stream_end", "shutdown"])
    async def test_leaves_reconciliation_retry_safely(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
        next_action: str,
    ):
        held = HeldReads()
        api.hold = held
        first, second = ScriptedConnection(), ScriptedConnection()
        stream.script = [ConnectionError("down"), first, second]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            poll = await held.next()
            await timer.fire()
            reconciliation = await held.next()
            reconciliation.set_exception(unavailable())
            await until(lambda: timer.pending == 1)

            if next_action == "stream_end":
                api.hold = None
                poll.set_result(None)
                first.send(CLOSE)
                await until(lambda: stream.exits == 1)
                await timer.fire()
                await until(lambda: restored(caplog) == 1)
                second.send(case.signal_event(flow_run_id))
                await until(lambda: case.notified == [flow_run_id])

        if next_action == "shutdown":
            assert poll.cancelled()
            assert stream.attempts == 2
            case.callback.assert_not_called()
        assert timer.pending == 0
        assert api.waiting == 0
        assert stream.exits == stream.connections
        case.on_failure.assert_not_called()

    async def test_reports_failure_when_stream_ends_after_polling_failed(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        held = HeldReads()
        api.hold = held
        connection = ScriptedConnection()
        stream.script = [ConnectionError("down"), connection]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            poll = await held.next()
            await timer.fire()
            reconciliation = await held.next()
            reconciliation.set_exception(unavailable())
            poll.set_exception(unavailable())
            for _ in range(2):
                (await held.next()).set_exception(unavailable())
            await until(lambda: timer.pending == 1)
            case.on_failure.assert_not_called()

            connection.send(CLOSE)
            await until(lambda: case.on_failure.called)
            assert stream.exits == 1

        case.on_failure.assert_called_once_with({flow_run_id})

    async def test_cancelled_entry_releases_resources(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
    ):
        setup_completes = asyncio.Event()
        stream.script = [setup_completes]

        async def enter_observer() -> None:
            async with case.observer:
                pytest.fail("entry should have been cancelled")

        entering = asyncio.create_task(enter_observer())
        await until(lambda: stream.attempts == 1)
        assert api.enters == 1
        entering.cancel()
        with pytest.raises(asyncio.CancelledError):
            await entering

        assert entering.cancelled()
        assert stream.abandoned == 1
        assert api.exits == 1
        setup_completes.set()
        await asyncio.sleep(0.05)
        assert stream.attempts == 1
        case.on_failure.assert_not_called()

    @pytest.mark.parametrize(
        "stop_during", ["delay", "setup", "reconciliation", "streaming"]
    )
    async def test_shutdown_stops_recovery(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        stop_during: str,
    ):
        flow_run_id = uuid.uuid4()
        if stop_during == "streaming":
            stream.script = [ScriptedConnection()]
        elif stop_during == "setup":
            stream.script = [ConnectionError("down"), HANG]
        else:
            stream.script = [ConnectionError("down"), ScriptedConnection()]

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            if stop_during != "streaming":
                await until(lambda: timer.pending == 1)
            if stop_during == "reconciliation":
                api.gate = asyncio.Event()
                await until(lambda: api.waiting == 1)
                await timer.fire()
                await until(lambda: stream.connections == 1 and api.waiting == 2)
            elif stop_during == "setup":
                await timer.fire()
                await until(lambda: stream.attempts == 2)

        attempts = stream.attempts
        assert timer.pending == 0
        assert stream.exits == stream.connections
        if stop_during == "setup":
            assert stream.abandoned == 1

        case.signal_by_polling(flow_run_id)
        if api.gate is not None:
            api.gate.set()
        await asyncio.sleep(0.1)
        assert stream.attempts == attempts
        case.callback.assert_not_called()
        case.on_failure.assert_not_called()

    async def test_recovers_after_full_outage_via_events_stream(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        first, second = ScriptedConnection(), ScriptedConnection()
        stream.script = [first, ConnectionError("still down"), second]
        in_flight_run_id = uuid.uuid4()
        later_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(in_flight_run_id)
            await assert_not_polling(api)

            # Full outage: websocket closes and fallback polling exhausts retries.
            api.failures = [httpx2.ConnectError("down") for _ in range(3)]
            first.send(CLOSE)
            await until(lambda: case.on_failure.called)
            await until(lambda: timer.pending == 1)
            case.on_failure.assert_called_once_with({in_flight_run_id})

            # Still down on the first UNAVAILABLE retry: websocket and API probe
            # both fail transiently without firing on_failure again.
            reads_before_retry = api.reads
            api.failures = [unavailable()]
            await timer.fire()
            await until(lambda: api.reads > reads_before_retry)
            await until(lambda: timer.pending == 1)
            assert stream.attempts == 2
            assert case.on_failure.call_count == 1

            # Server recovers; cancellation/suspension requested while unavailable
            # is observed during reconciliation.
            case.signal_by_polling(in_flight_run_id)
            await timer.fire()
            await until(lambda: case.notified == [in_flight_run_id])
            await until(lambda: "reconnected to the events stream." in caplog.text)
            await assert_not_polling(api)

            # Subsequent events continue flowing over the recovered stream.
            case.observer.add_in_flight_flow_run_id(later_run_id)
            second.send(case.signal_event(later_run_id))
            await until(lambda: case.notified == [in_flight_run_id, later_run_id])

        assert stream.exits == 2
        assert case.on_failure.call_count == 1

    async def test_recovers_after_full_outage_via_http_only(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        stream.script = [ConnectionError("down"), ConnectionError("still down")]
        flow_run_id = uuid.uuid4()
        api.failures = [unavailable() for _ in range(3)]

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: case.on_failure.called)
            await until(lambda: timer.pending == 1)
            case.on_failure.assert_called_once_with({flow_run_id})

            # HTTP API recovers while the events websocket remains unavailable.
            case.signal_by_polling(flow_run_id)
            await timer.fire()
            await until(lambda: case.notified == [flow_run_id])
            await until(lambda: "API recovered; resuming polling" in caplog.text)
            await until(lambda: timer.pending == 1)

        assert case.on_failure.call_count == 1

    async def test_repeated_full_outages_report_failure_once_per_outage(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        connections = [ScriptedConnection() for _ in range(3)]
        stream.script = list(connections)
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            for cycle, connection in enumerate(connections[:-1], start=1):
                api.failures = [httpx2.ConnectError("down") for _ in range(3)]
                connection.send(CLOSE)
                await until(lambda cycle=cycle: case.on_failure.call_count == cycle)
                await until(lambda: timer.pending == 1)

                await timer.fire()
                await until(
                    lambda cycle=cycle: (
                        caplog.text.count("reconnected to the events stream.") == cycle
                    )
                )
                await assert_not_polling(api)

        assert case.on_failure.call_count == 2
        assert stream.exits == 3

    async def test_non_transient_error_during_unavailable_probe_stops_delivery(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        stream.script = [ConnectionError("down"), ConnectionError("still down")]
        flow_run_id = uuid.uuid4()
        api.failures = [httpx2.ConnectError("down") for _ in range(3)]

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: case.on_failure.called)
            await until(lambda: timer.pending == 1)

            api.failures = [ValueError("not retryable")]
            await timer.fire()
            await until(lambda: "event delivery failed permanently." in caplog.text)
            assert timer.pending == 0
            attempts = stream.attempts
            await asyncio.sleep(0.05)
            assert stream.attempts == attempts

        case.on_failure.assert_called_once_with({flow_run_id})
        case.callback.assert_not_called()

    @pytest.mark.parametrize("stop_during", ["delay", "probe"])
    async def test_shutdown_stops_unavailable_recovery(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        stop_during: str,
    ):
        stream.script = [ConnectionError("down"), ConnectionError("still down")]
        flow_run_id = uuid.uuid4()
        api.failures = [httpx2.ConnectError("down") for _ in range(3)]

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: case.on_failure.called)
            await until(lambda: timer.pending == 1)

            if stop_during == "probe":
                api.gate = asyncio.Event()
                await timer.fire()
                await until(lambda: api.waiting == 1)

        attempts = stream.attempts
        assert timer.pending == 0
        if api.gate is not None:
            api.gate.set()
        case.signal_by_polling(flow_run_id)
        await asyncio.sleep(0.1)
        assert stream.attempts == attempts
        case.callback.assert_not_called()
        case.on_failure.assert_called_once_with({flow_run_id})

    async def test_flapping_websocket_after_full_outage_resumes_polling(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        stream.script = [
            ConnectionError("down"),
            ScriptedConnection(CLOSE),
            ScriptedConnection(CLOSE),
        ]
        flow_run_id = uuid.uuid4()
        api.failures = [httpx2.ConnectError("down") for _ in range(3)]

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: case.on_failure.called)
            await until(lambda: timer.pending == 1)

            # API recovers while the events websocket connects and closes
            # immediately; delivery must transition to polling rather than
            # looping in UNAVAILABLE.
            await timer.fire()
            await until(lambda: stream.connections == 1 and stream.exits == 1)

            case.signal_by_polling(flow_run_id)
            await until(lambda: case.notified == [flow_run_id])

        case.on_failure.assert_called_once_with({flow_run_id})

    async def test_recovers_after_full_outage_via_events_stream_while_api_remains_down(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        recovered = ScriptedConnection()
        stream.script = [ConnectionError("down"), recovered]
        flow_run_id = uuid.uuid4()
        api.failures = [unavailable() for _ in range(3)]

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: case.on_failure.called)
            await until(lambda: timer.pending == 1)

            # Events stream recovers while REST state checks still fail
            # transiently. Delivery should reconnect and consume events while
            # RECONCILING retries the state check.
            held = HeldReads()
            api.hold = held
            await timer.fire()
            reconciliation = await held.next()
            assert stream.connections == 1

            reconciliation.set_exception(unavailable())
            await until(lambda: timer.pending == 1)

            recovered.send(case.signal_event(flow_run_id))
            await until(lambda: case.notified == [flow_run_id])

            # Once REST recovers, reconciliation finishes and transitions to
            # STREAMING.
            api.hold = None
            await timer.fire()
            await until(lambda: "reconnected to the events stream." in caplog.text)
            await assert_not_polling(api)

        case.on_failure.assert_called_once_with({flow_run_id})


@pytest.mark.usefixtures("timer")
class TestCancellationDispatch:
    @pytest.fixture
    def case(self, api: FakeAPI) -> RecoveryCase:
        return RecoveryCase("cancelling", api)

    async def test_rejected_event_callback_is_retried_by_polling(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
    ):
        connection = ScriptedConnection()
        stream.script = [connection]
        flow_run_id, still_running = uuid.uuid4(), uuid.uuid4()
        accepted: list[uuid.UUID] = []

        def accept(flow_run_id: uuid.UUID) -> None:
            if case.callback.call_count == 1:
                raise RuntimeError("Cancellation dispatch was not accepted")
            accepted.append(flow_run_id)

        case.callback.side_effect = accept
        case.signal_by_polling(flow_run_id)

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            # Keep polling observable after the cancellation has been accepted.
            case.observer.add_in_flight_flow_run_id(still_running)
            connection.send(cancelling_event(flow_run_id))
            await until(lambda: api.reads >= 6)

            assert case.notified == [flow_run_id, flow_run_id]
            assert accepted == [flow_run_id]
            case.on_failure.assert_not_called()

    async def test_rejected_poll_callback_reports_unavailability(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
    ):
        stream.script = [ConnectionError("down")]
        flow_run_id, still_running = uuid.uuid4(), uuid.uuid4()
        case.callback.side_effect = RuntimeError(
            "Cancellation dispatch was not accepted"
        )
        case.signal_by_polling(flow_run_id)

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            case.observer.add_in_flight_flow_run_id(still_running)
            await until(lambda: case.on_failure.called)

        case.callback.assert_called_once_with(flow_run_id)
        case.on_failure.assert_called_once_with({flow_run_id, still_running})

    async def test_replayed_event_after_poll_notifies_once(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        caplog.set_level("INFO", logger="prefect.FlowRunCancellingObserver")
        connection = ScriptedConnection()
        stream.script = [ConnectionError("down"), connection]
        flow_run_id, other_flow_run_id = uuid.uuid4(), uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            case.observer.add_in_flight_flow_run_id(other_flow_run_id)
            case.signal_by_polling(flow_run_id)
            await until(lambda: case.notified == [flow_run_id])

            await timer.fire()
            await until(lambda: restored(caplog) == 1)
            connection.send(cancelling_event(flow_run_id))
            connection.send(cancelling_event(other_flow_run_id))
            await until(lambda: len(case.notified) == 2)

        assert case.notified == [flow_run_id, other_flow_run_id]

    async def test_event_before_inflight_poll_and_reconciliation_notifies_once(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        caplog.set_level("INFO", logger="prefect.FlowRunCancellingObserver")
        first, second = ScriptedConnection(), ScriptedConnection()
        stream.script = [first, second]
        flow_run_id = uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            api.gate = asyncio.Event()
            first.send(CLOSE)
            # A poll and then the reconciliation check are waiting on reads
            await until(lambda: api.waiting == 1)
            await timer.fire()
            await until(lambda: api.waiting == 2)

            second.send(cancelling_event(flow_run_id))
            await until(lambda: case.notified == [flow_run_id])

            case.signal_by_polling(flow_run_id)
            api.gate.set()
            await until(lambda: restored(caplog) == 1)

        assert case.notified == [flow_run_id]

    async def test_removed_registration_ignores_inflight_poll(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
    ):
        flow_run_id, other_flow_run_id = uuid.uuid4(), uuid.uuid4()

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(other_flow_run_id)
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            api.gate = asyncio.Event()
            await until(lambda: api.waiting == 1)

            case.observer.remove_in_flight_flow_run_id(flow_run_id)
            case.signal_by_polling(flow_run_id)
            api.gate.set()
            # The in-flight poll and the next full poll complete
            await until(lambda: api.reads >= 4)

        case.callback.assert_not_called()

    async def test_replaced_registration_ignores_inflight_poll(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
    ):
        flow_run_id = uuid.uuid4()
        stale_poll, later_polls = asyncio.Event(), asyncio.Event()

        async def hold(read: int) -> None:
            # A poll makes two reads; only the stale poll is released at first
            await (stale_poll if read <= 2 else later_polls).wait()

        api.hold = hold

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: api.waiting == 1)

            case.observer.remove_in_flight_flow_run_id(flow_run_id)
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            case.signal_by_polling(flow_run_id)
            stale_poll.set()
            await until(lambda: api.reads == 3)
            case.callback.assert_not_called()

            later_polls.set()
            await until(lambda: case.notified == [flow_run_id])

        assert case.notified == [flow_run_id]

    async def test_readded_registration_is_notified_again(
        self,
        case: RecoveryCase,
        stream: ScriptedEventStream,
        api: FakeAPI,
    ):
        flow_run_id = uuid.uuid4()
        case.signal_by_polling(flow_run_id)

        async with case.observer:
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: case.notified == [flow_run_id])
            await asyncio.sleep(0.05)
            assert case.notified == [flow_run_id]

            case.observer.remove_in_flight_flow_run_id(flow_run_id)
            case.observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: case.notified == [flow_run_id, flow_run_id])

    async def test_replayed_cancellation_during_api_503_keeps_pending_in_runner_task_group(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Replayed cancellation over a recovered websocket while REST returns 503s
        must not take down sibling tasks in Runner._runs_task_group and must
        complete cancellation once the API lookup succeeds.
        """
        recovered = ScriptedConnection()
        stream.script = [ConnectionError("down"), recovered]
        flow_run_id = uuid.uuid4()
        api.failures = [unavailable() for _ in range(3)]

        flow_run = FlowRun(
            id=flow_run_id,
            flow_id=uuid.uuid4(),
            name="in-flight-run",
            state=State(type=StateType.CANCELLING, name="Cancelling"),
        )
        lookup_calls = 0
        api_recovered = False
        lookup_retry_gate = asyncio.Event()
        lookup_sleeping = asyncio.Event()

        async def read_flow_run(requested_id: uuid.UUID) -> FlowRun:
            nonlocal lookup_calls
            lookup_calls += 1
            if not api_recovered:
                raise unavailable()
            return flow_run

        async def controlled_lookup_sleep(_delay: float) -> None:
            lookup_sleeping.set()
            await lookup_retry_gate.wait()

        monkeypatch.setattr(
            cancellation_manager_module, "_sleep", controlled_lookup_sleep
        )

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=read_flow_run)

        process_handle = MagicMock()
        process_handle.pid = 4242
        process_manager = MagicMock()
        process_manager.get.return_value = process_handle
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock(return_value=True)

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        runner = Runner()
        runner._client = client
        runner._process_manager = process_manager
        runner._cancellation_manager = CancellationManager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
            client=client,
        )

        sibling_completed = False
        release_sibling = asyncio.Event()

        async def sibling_run() -> None:
            nonlocal sibling_completed
            await release_sibling.wait()
            sibling_completed = True

        on_failure = MagicMock()

        async with anyio.create_task_group() as runs_task_group:
            runner._runs_task_group = runs_task_group
            runs_task_group.start_soon(sibling_run)

            observer = FlowRunCancellingObserver(
                on_cancelling=lambda run_id: runs_task_group.start_soon(
                    runner._cancel_run, run_id
                ),
                on_failure=on_failure,
                polling_interval=0.01,
            )

            async with observer:
                observer.add_in_flight_flow_run_id(flow_run_id)
                await until(lambda: on_failure.called)
                await until(lambda: timer.pending == 1)

                # Websocket recovers while REST still returns 503s.
                held = HeldReads()
                api.hold = held
                await timer.fire()
                reconciliation = await held.next()
                assert stream.connections == 1
                reconciliation.set_exception(unavailable())

                # Replay cancellation over the recovered websocket while REST is
                # still returning 503s.
                recovered.send(
                    Event(
                        event="prefect.flow-run.Cancelling",
                        resource=Resource(
                            {"prefect.resource.id": f"prefect.flow-run.{flow_run_id}"}
                        ),
                    )
                )
                await asyncio.wait_for(lookup_sleeping.wait(), timeout=2.0)
                assert lookup_calls == 1
                process_manager.kill.assert_not_awaited()

                # API recovers; pending cancellation completes and sibling run
                # was never disrupted.
                api_recovered = True
                api.hold = None
                lookup_retry_gate.set()
                await until(lambda: process_manager.kill.await_count == 1)

            release_sibling.set()

        assert sibling_completed is True
        assert lookup_calls == 2
        process_manager.kill.assert_awaited_once_with(flow_run_id, grace_seconds=30.0)
        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_rest_retry_after_does_not_delay_websocket_reconnect(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """A long REST Retry-After must not postpone reconnecting to a healthy events stream."""
        recovered = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            ConnectionError("still down"),
            recovered,
        ]
        request = httpx2.Request("POST", "http://api.test/flow_runs/filter")
        throttled_probe = httpx2.HTTPStatusError(
            "503 Service Unavailable",
            request=request,
            response=httpx2.Response(
                503, headers={"Retry-After": "600"}, request=request
            ),
        )
        # 3 polling failures -> UNAVAILABLE, then 1 throttled REST probe in UNAVAILABLE
        api.failures = [unavailable(), unavailable(), unavailable(), throttled_probe]

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)

            # First UNAVAILABLE attempt: websocket still down, REST probe returns Retry-After: 600.
            await timer.fire()
            await until(lambda: timer.pending == 1)
            assert timer.delays[-1] < 600.0

            # Second UNAVAILABLE attempt: websocket recovers on normal backoff without
            # waiting 600s and immediately delivers live cancellation events.
            await timer.fire()
            await until(lambda: stream.connections == 1)
            recovered.send(cancelling_event(flow_run_id))
            await until(lambda: notified == [flow_run_id])

    async def test_pending_api_probe_does_not_block_websocket_reconnect(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """A long-running REST probe (e.g. client maintenance retries) must not block
        subsequent websocket reconnect attempts in UNAVAILABLE.
        """
        recovered = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            ConnectionError("still down"),
            recovered,
        ]
        api.failures = [unavailable() for _ in range(3)]

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)

            # Hold the REST probe open indefinitely (simulating internal client retries).
            held = HeldReads()
            api.hold = held
            await timer.fire()
            await held.next()

            # Even while the REST probe is still in flight, the next websocket
            # reconnect timer fires, connects to the recovered stream, and
            # delivers live cancellation events.
            await until(lambda: timer.pending == 1)
            await timer.fire()
            await until(lambda: stream.connections == 1)
            recovered.send(cancelling_event(flow_run_id))
            await until(lambda: notified == [flow_run_id])

    async def test_429_on_first_poll_after_api_recovery_keeps_monitoring(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """A 429 on the first poll after API recovery must not stop monitoring."""
        stream.script = [
            ConnectionError("initial down"),
            ConnectionError("still down"),
            ConnectionError("still down after 429"),
        ]
        request = httpx2.Request("POST", "http://api.test/flow_runs/filter")
        too_many_requests = httpx2.HTTPStatusError(
            "429 Too Many Requests",
            request=request,
            response=httpx2.Response(429, request=request),
        )
        # 3 polling failures -> UNAVAILABLE; next read is the recovery probe (succeeds);
        # then the first poll back in POLLING raises 429, followed by normal polling.
        api.failures = [unavailable(), unavailable(), unavailable()]

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: on_failure.call_count == 1)
            await until(lambda: timer.pending == 1)

            # Each cancellation check issues 2 read_flow_runs calls (named + typed).
            # Let the recovery probe succeed (2 reads), then inject 429 on the first
            # poll back in POLLING.
            original_read = api.read_flow_runs
            probe_reads = 0

            async def probe_then_429(flow_run_filter=None):
                nonlocal probe_reads
                result = await original_read(flow_run_filter=flow_run_filter)
                probe_reads += 1
                if probe_reads == 2:
                    api.failures.append(too_many_requests)
                return result

            api.read_flow_runs = probe_then_429  # type: ignore[method-assign]

            # Recover API -> enter POLLING -> first poll hits 429 -> UNAVAILABLE.
            await timer.fire()
            await until(lambda: on_failure.call_count == 2)
            await until(lambda: timer.pending == 1)

            # Next UNAVAILABLE retry probes API, recovers back to POLLING, and
            # catches the next cancellation.
            await timer.fire()
            api.cancelling.add(flow_run_id)
            await until(lambda: notified == [flow_run_id])

    async def test_polling_429_retry_after_gates_unavailable_probe(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """A 429 with Retry-After during polling must gate REST probes in UNAVAILABLE
        without blocking websocket reconnect attempts.
        """
        stream.script = [
            ConnectionError("initial down"),
            ConnectionError("still down"),
        ]
        request = httpx2.Request("POST", "http://api.test/flow_runs/filter")
        api.failures = [
            httpx2.HTTPStatusError(
                "429 Too Many Requests",
                request=request,
                response=httpx2.Response(
                    429, headers={"Retry-After": "600"}, request=request
                ),
            )
        ]

        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=lambda _: None,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: on_failure.called)
            reads_after_429 = api.reads

            # Fire the UNAVAILABLE reconnect timer: websocket fails, but REST must
            # NOT be probed before the 600s Retry-After deadline expires.
            await until(lambda: timer.pending == 1)
            await timer.fire()
            await until(lambda: timer.pending == 1)
            assert api.reads == reads_after_429

    async def test_flapping_websocket_does_not_cancel_inflight_recovery_probe(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """Flapping websockets that connect and close immediately must not cancel an
        in-flight REST recovery probe and starve fallback polling.
        """
        flapping_1 = ScriptedConnection()
        flapping_2 = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            ConnectionError("probe trigger"),
            flapping_1,
            flapping_2,
            ConnectionError("stay down for polling"),
        ]
        api.failures = [unavailable(), unavailable(), unavailable()]

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)

            # Hold the REST recovery probe open while two flapping sockets connect
            # and close immediately.
            held = HeldReads()
            api.hold = held
            await timer.fire()
            probe_gate = await held.next()

            for expected_conns, flap in enumerate((flapping_1, flapping_2), start=1):
                await until(lambda: timer.pending == 1)
                await timer.fire()
                await until(lambda c=expected_conns: stream.connections == c)
                flap.send(CLOSE)

            # Release the original probe (never cancelled by the flapping sockets).
            # It finishes and resumes polling immediately.
            api.hold = None
            probe_gate.set_result(None)
            api.cancelling.add(flow_run_id)
            await until(lambda: notified == [flow_run_id])

    async def test_transient_probe_failure_during_websocket_setup_does_not_cancel_handshake(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """A transient REST probe failure (e.g. 503) while a websocket handshake is
        in flight in UNAVAILABLE must not cancel the handshake.
        """
        handshake_gate = asyncio.Event()
        stream.script = [
            ConnectionError("initial down"),
            ConnectionError("probe trigger"),
            handshake_gate,
        ]
        api.failures = [unavailable(), unavailable(), unavailable()]

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)

            # Start the REST recovery probe and hold it in flight.
            held = HeldReads()
            api.hold = held
            await timer.fire()
            probe_gate = await held.next()

            # Start the next websocket handshake (blocked on handshake_gate).
            await until(lambda: timer.pending == 1)
            await timer.fire()
            await until(lambda: stream.attempts == 3)

            # Fail the in-flight REST probe with 503 while the handshake is still
            # in progress. The handshake must NOT be cancelled.
            api.hold = None
            probe_gate.set_exception(unavailable())
            await asyncio.sleep(0.02)
            assert stream.abandoned == 0

            # Complete the handshake and verify the recovered stream delivers live
            # cancellation events.
            handshake_gate.set()
            await until(lambda: stream.connections == 1)
            assert stream._connection is not None
            stream._connection.send(cancelling_event(flow_run_id))
            await until(lambda: notified == [flow_run_id])

    async def test_retry_after_from_fresh_reconcile_survives_websocket_disconnect(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """If a pre-connect REST probe finishes after websocket reconnect, the fresh
        reconciliation check gets 429 with Retry-After, and the websocket then closes,
        polling must NOT immediately make another API read before the Retry-After
        deadline expires.
        """
        reconnected = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            ConnectionError("probe trigger"),
            reconnected,
            ConnectionError("still down after disconnect"),
        ]
        request = httpx2.Request("POST", "http://test/api/flow_runs/filter")
        rate_limited_600 = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "600"}, request=request
            ),
        )
        api.failures = [unavailable(), unavailable(), unavailable()]

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)

            # Start the REST recovery probe and hold it in flight.
            held = HeldReads()
            api.hold = held
            await timer.fire()
            probe_gate = await held.next()

            # Reconnect the websocket while the pre-connect probe is still in flight.
            await until(lambda: timer.pending == 1)
            await timer.fire()
            await until(lambda: stream.connections == 1)

            # Release both reads of the pre-connect cancellation check with success,
            # then fail the fresh reconciliation check (third read) with 429 Retry-After: 600.
            probe_gate.set_result(None)
            probe_gate_second = await held.next()
            probe_gate_second.set_result(None)
            fresh_gate = await held.next()
            api.hold = None
            fresh_gate.set_exception(rate_limited_600)
            # Wait for the 600s retry sleep to be scheduled on the timer.
            await until(lambda: timer.pending == 1)

            # Close the websocket while the 600s Retry-After deadline is active.
            reconnected.send(CLOSE)
            await until(lambda: timer.pending == 1)

            # Even across subsequent polling intervals and a failed websocket
            # reconnect attempt in UNAVAILABLE, no REST API read may occur before
            # the 600s Retry-After deadline expires.
            reads_after_fresh_check = api.reads
            await asyncio.sleep(0.05)
            await timer.fire()
            await until(lambda: stream.attempts == 4)
            await asyncio.sleep(0.05)
            assert api.reads == reads_after_fresh_check

    async def test_retry_after_during_reconciling_stops_poller_and_reports_failure_on_disconnect(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """When reconnecting while fallback polling is still running, a 429 with
        Retry-After during RECONCILING must stop the fallback poller from continuing
        to hit the API while the socket is open, and closing the socket must report
        unavailability via on_failure without resuming polling before the deadline.
        """
        reconnected = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            reconnected,
            ConnectionError("still down after disconnect"),
        ]
        request = httpx2.Request("POST", "http://test/api/flow_runs/filter")
        rate_limited_600 = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "600"}, request=request
            ),
        )

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.05,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            # Initial connect fails -> POLLING with fallback poller running.
            await until(lambda: api.reads >= 2)
            await until(lambda: timer.pending == 1)
            assert not on_failure.called

            # Reconnect while the fallback poller is still running; queue 429
            # Retry-After: 600 so the reconciliation check hits it.
            api.failures = [rate_limited_600]
            await timer.fire()
            await until(lambda: stream.connections == 1)
            # Wait for the 600s retry sleep to be scheduled in RECONCILING.
            await until(lambda: timer.pending == 1)

            # With the websocket open, the fallback poller must have been stopped
            # so it does not keep making API requests during the Retry-After window.
            reads_while_open = api.reads
            await asyncio.sleep(0.15)
            assert api.reads == reads_while_open
            assert not on_failure.called

            # Close the websocket: both transports are now unavailable, so
            # on_failure must be called and no API reads may occur before the deadline.
            reconnected.send(CLOSE)
            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)
            assert on_failure.call_count == 1

            reads_after_close = api.reads
            await asyncio.sleep(0.15)
            await timer.fire()
            await until(lambda: stream.attempts == 3)
            await asyncio.sleep(0.15)
            assert api.reads == reads_after_close

    async def test_simultaneous_reconcile_429_and_websocket_close_preserves_retry_after(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """If the websocket closes in the same event-loop turn that reconciliation
        returns a 429 with Retry-After, both completed results must be collected so
        on_failure runs and polling does NOT resume before the Retry-After deadline.
        """
        reconnected = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            reconnected,
            ConnectionError("still down after disconnect"),
        ]
        request = httpx2.Request("POST", "http://test/api/flow_runs/filter")
        rate_limited_600 = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "600"}, request=request
            ),
        )

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.05,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: api.reads >= 2)
            await until(lambda: timer.pending == 1)

            # Hold the reconciliation read after reconnecting.
            held = HeldReads()
            api.hold = held
            await timer.fire()
            await until(lambda: stream.connections == 1)
            reconcile_gate = await held.next()

            # Complete reconciliation with 429 Retry-After: 600 AND close the
            # websocket in the same turn (no await between them).
            api.hold = None
            reconcile_gate.set_exception(rate_limited_600)
            reconnected.send(CLOSE)

            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)
            assert on_failure.call_count == 1

            reads_after_close = api.reads
            await asyncio.sleep(0.15)
            await timer.fire()
            await until(lambda: stream.attempts == 3)
            await asyncio.sleep(0.15)
            assert api.reads == reads_after_close

    async def test_longer_poller_retry_after_preserved_over_shorter_reconcile_retry_after(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """When the fallback poller finishes with a longer Retry-After (e.g. 600s)
        while reconciliation finishes with a shorter Retry-After (e.g. 0.05s), the
        longer deadline must be preserved across a subsequent websocket disconnect.
        """
        reconnected = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            reconnected,
            ConnectionError("still down after disconnect"),
        ]
        request = httpx2.Request("POST", "http://test/api/flow_runs/filter")
        poller_429_600 = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "600"}, request=request
            ),
        )
        reconcile_503_short = httpx2.HTTPStatusError(
            "service unavailable",
            request=request,
            response=httpx2.Response(
                503, headers={"Retry-After": "0.05"}, request=request
            ),
        )

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: api.reads >= 2)
            await until(lambda: timer.pending == 1)

            # Hold reads from both the fallback poller and reconciliation.
            held = HeldReads()
            api.hold = held
            poller_gate = await held.next()
            await timer.fire()
            await until(lambda: stream.connections == 1)
            reconcile_gate = await held.next()

            # Let the fallback poller finish first with 429 Retry-After: 600.
            api.hold = None
            poller_gate.set_exception(poller_429_600)
            await asyncio.sleep(0.02)

            # Now fail reconciliation with a much shorter Retry-After: 0.05 and
            # close the websocket.
            reconcile_gate.set_exception(reconcile_503_short)
            await until(lambda: timer.pending == 1)
            reconnected.send(CLOSE)
            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)

            # Wait past the 0.05s reconcile deadline and trigger a failed reconnect
            # attempt; the 600s poller deadline must still prevent any API probe.
            reads_after_close = api.reads
            await asyncio.sleep(0.15)
            await timer.fire()
            await until(lambda: stream.attempts == 3)
            await asyncio.sleep(0.05)
            assert api.reads == reads_after_close

    async def test_poller_retry_after_during_reconciling_sleep_gates_next_request(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
    ):
        """If the fallback poller finishes with Retry-After: 600 while
        reconciliation is sleeping after a transient error, the next loop
        iteration must consume the poller result and wait out the 600s deadline
        instead of issuing another REST request immediately.
        """
        reconnected = ScriptedConnection()
        stream.script = [ConnectionError("initial down"), reconnected]
        request = httpx2.Request("POST", "http://test/api/flow_runs/filter")
        unavailable_503 = httpx2.HTTPStatusError(
            "service unavailable",
            request=request,
            response=httpx2.Response(503, request=request),
        )
        poller_429_600 = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "600"}, request=request
            ),
        )

        notified: list[uuid.UUID] = []
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: api.reads >= 2)
            await until(lambda: timer.pending == 1)

            # Hold reads from both the fallback poller and reconciliation.
            held = HeldReads()
            api.hold = held
            poller_gate = await held.next()
            await timer.fire()
            await until(lambda: stream.connections == 1)
            reconcile_gate = await held.next()

            # Fail reconciliation with 503 (no Retry-After) so RECONCILING goes
            # to sleep on its retry timer while the poller read is still in flight.
            api.hold = None
            reconcile_gate.set_exception(unavailable_503)
            await until(lambda: timer.pending == 1)

            # While reconciliation is sleeping, the poller finishes with 429
            # Retry-After: 600.
            poller_gate.set_exception(poller_429_600)
            await asyncio.sleep(0.02)

            # Wake reconciliation's retry sleep; it must consume the poller's
            # 600s deadline and sleep for it without issuing any REST request.
            reads_before_wake = api.reads
            await timer.fire()
            await until(lambda: timer.pending == 1)
            assert api.reads == reads_before_wake
            assert timer.delays[-1] > 500

    async def test_poller_retry_after_is_consumed_once_and_not_reapplied(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A completed poller's Retry-After must be consumed once so subsequent
        reconciliation failures after the deadline expires do not re-apply the
        same delay from scratch.
        """
        monkeypatch.setattr(
            "prefect._internal._observation_delivery.reconnect_delay",
            lambda _attempt: 0.01,
        )
        reconnected = ScriptedConnection()
        stream.script = [ConnectionError("initial down"), reconnected]
        request = httpx2.Request("POST", "http://test/api/flow_runs/filter")
        unavailable_503 = httpx2.HTTPStatusError(
            "service unavailable",
            request=request,
            response=httpx2.Response(503, request=request),
        )
        poller_429_short = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "0.2"}, request=request
            ),
        )

        notified: list[uuid.UUID] = []
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: api.reads >= 2)
            await until(lambda: timer.pending == 1)

            held = HeldReads()
            api.hold = held
            poller_gate = await held.next()
            await timer.fire()
            await until(lambda: stream.connections == 1)
            reconcile_gate_1 = await held.next()

            # Poller finishes with Retry-After: 0.2, then reconciliation #1 fails
            # with 503 (no Retry-After). The first sleep must honor the 0.2s delay.
            poller_gate.set_exception(poller_429_short)
            await asyncio.sleep(0.02)
            reconcile_gate_1.set_exception(unavailable_503)
            await until(lambda: timer.pending == 1)
            assert timer.delays[-1] >= 0.1

            # Wait past the original 0.2s deadline, then let reconciliation #2
            # fail with 503 (no Retry-After). The expired poller delay must NOT
            # be re-applied.
            await asyncio.sleep(0.25)
            await timer.fire()
            reconcile_gate_2 = await held.next()
            api.hold = None
            reconcile_gate_2.set_exception(unavailable_503)
            await until(lambda: timer.pending == 1)
            assert timer.delays[-1] == pytest.approx(0.01)

    @pytest.mark.parametrize("same_turn_close", [False, True])
    async def test_poller_retry_after_preserved_through_successful_reconcile(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        same_turn_close: bool,
    ):
        """When reconciliation succeeds just as the fallback poller receives
        429 Retry-After: 600, the deadline must be preserved across reconnect so
        closing the websocket (in the same turn or immediately after entering
        STREAMING) enters UNAVAILABLE instead of restarting polling.
        """
        reconnected = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            reconnected,
            ConnectionError("still down after disconnect"),
        ]
        request = httpx2.Request("POST", "http://test/api/flow_runs/filter")
        poller_429_600 = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "600"}, request=request
            ),
        )

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: api.reads >= 2)
            await until(lambda: timer.pending == 1)

            held = HeldReads()
            api.hold = held
            poller_gate = await held.next()
            await timer.fire()
            await until(lambda: stream.connections == 1)
            reconcile_gate = await held.next()

            # Poller finishes with 429 Retry-After: 600 just as reconciliation
            # succeeds.
            api.hold = None
            poller_gate.set_exception(poller_429_600)
            await asyncio.sleep(0.02)

            if same_turn_close:
                reconcile_gate.set_result(None)
                reconnected.send(CLOSE)
            else:
                reconcile_gate.set_result(None)
                await asyncio.sleep(0.02)
                reconnected.send(CLOSE)

            await until(lambda: on_failure.called)
            await until(lambda: timer.pending == 1)

            reads_after_close = api.reads
            await asyncio.sleep(0.1)
            await timer.fire()
            await until(lambda: stream.attempts == 3)
            await asyncio.sleep(0.05)
            assert api.reads == reads_after_close

    @pytest.mark.parametrize("same_turn_close", [False, True])
    async def test_expired_poller_retry_after_before_reconcile_completes_resumes_polling(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        same_turn_close: bool,
    ):
        """When the fallback poller's Retry-After deadline expires while
        reconciliation is still in flight, completing reconciliation and
        closing the websocket must resume polling without restarting the delay
        or reporting a failure.
        """
        reconnected = ScriptedConnection()
        stream.script = [
            ConnectionError("initial down"),
            reconnected,
            ConnectionError("still down after disconnect"),
        ]
        request = httpx2.Request("POST", "http://test/api/flow_runs/filter")
        poller_429_short = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "0.05"}, request=request
            ),
        )

        notified: list[uuid.UUID] = []
        on_failure = MagicMock()
        observer = FlowRunCancellingObserver(
            on_cancelling=notified.append,
            on_failure=on_failure,
            polling_interval=0.01,
        )
        flow_run_id = uuid.uuid4()

        async with observer:
            observer.add_in_flight_flow_run_id(flow_run_id)
            await until(lambda: api.reads >= 2)
            await until(lambda: timer.pending == 1)

            held = HeldReads()
            api.hold = held
            poller_gate = await held.next()
            await timer.fire()
            await until(lambda: stream.connections == 1)
            reconcile_gate = await held.next()

            # Poller finishes with Retry-After: 0.05, then reconciliation stays
            # open longer than the Retry-After window so the deadline expires
            # before reconciliation finishes.
            api.hold = None
            poller_gate.set_exception(poller_429_short)
            await asyncio.sleep(0.15)

            reads_before_reconcile_end = api.reads
            if same_turn_close:
                reconcile_gate.set_result(None)
                reconnected.send(CLOSE)
            else:
                reconcile_gate.set_result(None)
                await asyncio.sleep(0.02)
                reconnected.send(CLOSE)

            # Because the poller's Retry-After already expired while
            # reconciliation was in flight, closing the websocket should
            # immediately resume polling without reporting a failure.
            await until(lambda: api.reads > reads_before_reconcile_end)
            assert not on_failure.called


@pytest.mark.usefixtures("timer")
class TestSuspensionRecovery:
    async def test_replay_after_resume_still_notifies(
        self,
        stream: ScriptedEventStream,
        api: FakeAPI,
        timer: ReconnectTimer,
        caplog: pytest.LogCaptureFixture,
    ):
        caplog.set_level("INFO", logger="prefect.FlowRunSuspendingObserver")
        callback = MagicMock()
        observer = FlowRunSuspendingObserver(
            on_suspended=callback, polling_interval=0.01
        )
        connection = ScriptedConnection()
        stream.script = [ConnectionError("down"), connection]
        flow_run_id = uuid.uuid4()
        started = cast(DateTime, now("UTC"))
        api.states[flow_run_id] = Running(timestamp=started)

        async with observer:
            await observer.watch_flow_run_id(flow_run_id)

            # Suspended and resumed between polls; the run is scheduled again
            suspended_at = started + timedelta(seconds=1)
            suspended_state_id = uuid.uuid4()
            api.states[flow_run_id] = Scheduled(
                timestamp=started + timedelta(seconds=2)
            )

            await timer.fire()
            await until(lambda: restored(caplog) == 1)
            # A replayed event from before the watch started is still ignored
            connection.send(
                suspension_event(
                    flow_run_id, uuid.uuid4(), started - timedelta(seconds=1)
                )
            )
            connection.send(
                suspension_event(flow_run_id, suspended_state_id, suspended_at)
            )
            await until(lambda: callback.called)

        callback.assert_called_once()
        notified_flow_run_id, state = callback.call_args.args
        assert notified_flow_run_id == flow_run_id
        assert state.id == suspended_state_id
        assert is_suspended_flow_run_state(state)
