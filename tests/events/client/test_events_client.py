import asyncio
import base64
import contextlib
import logging
import ssl
from typing import Type
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosedError

from prefect.events import Event, get_events_client
from prefect.events.clients import (
    PrefectCloudEventsClient,
    PrefectEventsClient,
    get_events_subscriber,
)
from prefect.settings import (
    PREFECT_API_AUTH_STRING,
    PREFECT_API_KEY,
    PREFECT_API_TLS_INSECURE_SKIP_VERIFY,
    PREFECT_API_URL,
    PREFECT_CLOUD_API_URL,
    PREFECT_SERVER_ALLOW_EPHEMERAL_MODE,
    temporary_settings,
)
from prefect.testing.fixtures import Puppeteer, Recorder


@pytest.fixture
def ephemeral_settings():
    with temporary_settings(
        {
            PREFECT_API_URL: None,
            PREFECT_API_KEY: None,
            PREFECT_CLOUD_API_URL: "https://cloudy/api",
            PREFECT_SERVER_ALLOW_EPHEMERAL_MODE: True,
        }
    ):
        yield


def assert_recorded_events_in_order(recorder: Recorder, events: list[Event]):
    seen_ids: set[UUID] = set()
    unique_events: list[Event] = []
    for event in recorder.events:
        if event.id not in seen_ids:
            seen_ids.add(event.id)
            unique_events.append(event)

    assert unique_events == events


async def wait_for_events_to_be_confirmed(
    client: PrefectEventsClient, timeout: float = 5
) -> None:
    """Wait until the client holds no unconfirmed events, or until `timeout`
    seconds pass, so the caller's own assertion reports a failure."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(timeout):
            while client._unconfirmed_events:
                await asyncio.sleep(0.01)


@pytest.mark.usefixtures("ephemeral_settings")
async def test_constructs_client_when_ephemeral_enabled():
    assert isinstance(get_events_client(), PrefectEventsClient)


def test_errors_when_missing_api_url_and_ephemeral_disabled():
    with temporary_settings(
        {
            PREFECT_API_URL: None,
            PREFECT_API_KEY: None,
            PREFECT_CLOUD_API_URL: "https://cloudy/api",
            PREFECT_SERVER_ALLOW_EPHEMERAL_MODE: False,
        }
    ):
        with pytest.raises(ValueError, match="PREFECT_API_URL"):
            get_events_client()


@pytest.mark.usefixtures("ephemeral_settings")
async def test_prefect_api_tls_insecure_skip_verify_setting_set_to_true():
    with (
        temporary_settings(
            updates={
                PREFECT_API_TLS_INSECURE_SKIP_VERIFY: True,
                PREFECT_API_URL: "https://my-self-hosted-thing",
                PREFECT_SERVER_ALLOW_EPHEMERAL_MODE: False,
            }
        ),
        patch("prefect._internal.websockets.connect", wraps=connect) as mock_connect,
    ):
        get_events_client()

    ssl_ctx = mock_connect.call_args.kwargs["ssl"]

    # Verify it's an SSL context with the correct insecure settings
    assert isinstance(ssl_ctx, ssl.SSLContext)
    assert ssl_ctx.verify_mode == ssl.CERT_NONE
    assert ssl_ctx.check_hostname is False


@pytest.fixture
def server_settings():
    with temporary_settings(
        {
            PREFECT_API_URL: "https://locally/api",
            PREFECT_API_KEY: None,
            PREFECT_CLOUD_API_URL: "https://cloudy/api",
        }
    ):
        yield


@pytest.mark.usefixtures("server_settings")
async def test_constructs_server_client():
    assert isinstance(get_events_client(), PrefectEventsClient)


@pytest.fixture
def cloud_settings():
    with temporary_settings(
        {
            PREFECT_API_URL: "https://cloudy/api/accounts/1/workspaces/2",
            PREFECT_CLOUD_API_URL: "https://cloudy/api",
            PREFECT_API_KEY: "howdy-doody",
        }
    ):
        yield


@pytest.mark.usefixtures("cloud_settings")
async def test_constructs_cloud_client():
    assert isinstance(get_events_client(), PrefectCloudEventsClient)


@pytest.mark.usefixtures("ephemeral_settings")
async def test_events_client_can_emit_when_ephemeral_enabled(example_event_1: Event):
    assert not PREFECT_API_URL.value()
    assert not PREFECT_API_KEY.value()

    async with get_events_subscriber() as events_subscriber:
        async with get_events_client() as events_client:
            await events_client.emit(example_event_1)

            async for event in events_subscriber:
                if event.id == example_event_1.id:
                    assert event == example_event_1
                    break


def pytest_generate_tests(metafunc: pytest.Metafunc):
    fixtures = set(metafunc.fixturenames)

    if "Client" in fixtures:
        metafunc.parametrize(
            "Client",
            [PrefectEventsClient, PrefectCloudEventsClient],
        )


@pytest.fixture(autouse=True)
def api_setup(events_cloud_api_url: str):
    with temporary_settings(
        updates={
            PREFECT_API_URL: events_cloud_api_url,
            PREFECT_API_KEY: "my-token",
        }
    ):
        yield


async def test_events_client_can_connect_and_emit(
    events_api_url: str, example_event_1: Event, recorder: Recorder
):
    async with PrefectEventsClient(events_api_url) as client:
        await client.emit(example_event_1)

    assert recorder.connections == 1
    assert recorder.path == "/events/in"
    assert recorder.events == [example_event_1]


async def test_cloud_client_can_connect_and_emit(
    events_cloud_api_url: str, example_event_1: Event, recorder: Recorder
):
    async with PrefectCloudEventsClient(events_cloud_api_url, "my-token") as client:
        await client.emit(example_event_1)

    assert recorder.connections == 1
    assert recorder.path == "/accounts/A/workspaces/W/events/in"
    assert recorder.events == [example_event_1]


async def test_cloud_client_does_not_send_auth_handshake(
    events_cloud_api_url: str, example_event_1: Event, recorder: Recorder
):
    """Regression test: PrefectCloudEventsClient authenticates via the
    Authorization HTTP header, not the "prefect" subprotocol auth handshake.
    If the client sends an auth handshake message, Prefect Cloud will close
    the connection because it doesn't expect it."""
    async with PrefectCloudEventsClient(events_cloud_api_url, "my-token") as client:
        await client.emit(example_event_1)

    # The recorder only sets the token attribute when the "prefect" subprotocol
    # auth handshake occurs. If the Cloud client correctly skips the handshake,
    # the token should never be set.
    assert not hasattr(recorder, "token")
    assert recorder.events == [example_event_1]


async def test_reconnects_and_resends_after_hard_disconnect(
    Client: Type[PrefectEventsClient],
    example_event_1: Event,
    example_event_2: Event,
    example_event_3: Event,
    example_event_4: Event,
    example_event_5: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    client = Client(checkpoint_every=1)
    async with client:
        assert recorder.connections == 1

        await client.emit(example_event_1)

        puppeteer.hard_disconnect_after = example_event_2.id
        await client.emit(example_event_2)

        await client.emit(example_event_3)
        await client.emit(example_event_4)
        await client.emit(example_event_5)

    assert recorder.connections == 2
    assert_recorded_events_in_order(
        recorder,
        [
            example_event_1,
            example_event_2,
            example_event_3,
            example_event_4,
            example_event_5,
        ],
    )


@pytest.mark.parametrize("attempts", [4, 1, 0])
async def test_gives_up_after_a_certain_amount_of_tries(
    example_event_1: Event,
    example_event_2: Event,
    example_event_3: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
    attempts: int,
):
    client = PrefectEventsClient(
        checkpoint_every=1,
        reconnection_attempts=attempts,
    )
    async with client:
        assert recorder.connections == 1

        await client.emit(example_event_1)

        puppeteer.hard_disconnect_after = example_event_2.id
        puppeteer.refuse_any_further_connections = True

        with pytest.raises(ConnectionClosedError):
            await client.emit(example_event_2)
            await client.emit(example_event_3)

    assert recorder.connections == 1 + attempts
    assert recorder.events == [
        example_event_1,
        example_event_2,
    ]


async def test_giving_up_after_negative_one_tries_is_a_noop(
    Client: Type[PrefectEventsClient],
    example_event_1: Event,
    example_event_2: Event,
    example_event_3: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """This is a nonsensical configuration, but covers a branch of client.emit where
    the primary reconnection loop does nothing (not even sending events)"""
    client = Client(checkpoint_every=1, reconnection_attempts=-1)
    async with client:
        assert recorder.connections == 1

        await client.emit(example_event_1)

        puppeteer.hard_disconnect_after = example_event_2.id
        puppeteer.refuse_any_further_connections = True
        await client.emit(example_event_2)

        await client.emit(example_event_3)

    assert recorder.connections == 1
    assert recorder.events == []


async def test_handles_api_url_with_trailing_slash(
    events_cloud_api_url: str, example_event_1: Event, recorder: Recorder
):
    # Regression test for https://github.com/PrefectHQ/prefect/issues/9662
    # where a configuration that has a trailing slash on the PREFECT_API_URL
    # would cause the client to fail to connect with a 403 as the path would
    # contain a double slash, ie: `wss:api.prefect.cloud/...//events/in`

    events_cloud_api_url += "/"
    async with PrefectEventsClient(events_cloud_api_url) as client:
        await client.emit(example_event_1)

    assert recorder.connections == 1
    assert recorder.path == "/accounts/A/workspaces/W/events/in"
    assert recorder.events == [example_event_1]


async def test_recovers_from_temporary_error_reconnecting(
    example_event_1: Event,
    example_event_2: Event,
    example_event_3: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """Regression test for an error where the client encountered assertion errors in
    PrefectEventsClient._emit because the websocket was None"""
    client = PrefectEventsClient(checkpoint_every=1, reconnection_attempts=3)
    async with client:
        assert recorder.connections == 1

        puppeteer.hard_disconnect_after = example_event_1.id
        await client.emit(example_event_1)

        # Set the websocket to None. This may not be the exact situation that
        # the client saw, but it emulates the same condition
        client._websocket = None

        # We're not going to make the server refuse connections, so we should expect the
        # client to automatically reconnect and continue emitting events
        await client.emit(example_event_2)

        assert recorder.connections > 1

        await client.emit(example_event_3)

    assert_recorded_events_in_order(
        recorder,
        [
            example_event_1,
            example_event_2,
            example_event_3,
        ],
    )


async def test_recovers_from_long_lasting_error_reconnecting(
    example_event_1: Event,
    example_event_2: Event,
    example_event_3: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """Regression test for an error where the client encountered assertion errors in
    PrefectEventsClient._emit because the websocket was None"""
    client = PrefectEventsClient(checkpoint_every=1, reconnection_attempts=3)
    async with client:
        assert recorder.connections == 1

        puppeteer.hard_disconnect_after = example_event_1.id
        await client.emit(example_event_1)

        # Set the websocket to None. This may not be the exact situation that
        # the client saw, but it emulates the same condition
        client._websocket = None

        # This is what makes it "long-lasting", that the server will start refusing any
        # further connections, so we should expect up to N attempts to reconnect before
        # raising the underlying error
        puppeteer.refuse_any_further_connections = True

        with pytest.raises(ConnectionClosedError):
            await client.emit(example_event_2)
            await client.emit(example_event_3)

    min_connections = 1 + 1 + 3  # initial, reconnect, three more attempts
    assert (
        recorder.connections >= min_connections < min_connections + 1
    )  # There's some non-determinism in the number of connections
    assert_recorded_events_in_order(
        recorder,
        [
            example_event_1,
            # event 2 never made it because we cause that error during reconnection
            # event 3 never made it because we cause that error during reconnection
        ],
    )


async def test_events_client_warn_if_connect_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    class MockConnect:
        async def __aenter__(self):
            raise Exception("Connection failed")

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    def mock_connect(*args, **kwargs):
        return MockConnect()

    monkeypatch.setattr("prefect.events.clients.websocket_connect", mock_connect)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(Exception, match="Connection failed"):
            async with PrefectEventsClient("ws://localhost"):
                pass

    assert any(
        "Unable to connect to 'ws" in record.message for record in caplog.records
    )


async def test_events_subscriber_auth_string(puppeteer: Puppeteer, events_api_url: str):
    """Tests that the PrefectEventSubscriber sends the correct auth token based on
    PREFECT_API_AUTH_STRING, using the puppeteer fixture to simulate server responses.

    Sets PREFECT_API_URL via temporary_settings to events_api_url to ensure
    get_events_subscriber targets the puppeteer test server.
    """

    secret = "server-secret"

    puppeteer.token = secret

    with temporary_settings(
        {
            PREFECT_API_URL: events_api_url,
            PREFECT_CLOUD_API_URL: "http://different-cloud/api",
        }
    ):
        # Scenario 1: Client string matches server secret - Should succeed
        with temporary_settings({PREFECT_API_AUTH_STRING: secret}):
            try:
                # Call without api_url - it uses PREFECT_API_URL from outer context
                async with get_events_subscriber():
                    pass
            except Exception as e:
                pytest.fail(f"Connection failed unexpectedly: {e}")

        # Scenario 2: Client string does NOT match server secret - Should fail
        with temporary_settings({PREFECT_API_AUTH_STRING: "wrong"}):
            # Match the client's formatted error message, including the reason sent by puppeteer
            with pytest.raises(
                Exception, match=r"Unable to authenticate.*Reason: nope"
            ):
                async with get_events_subscriber():
                    pass

        # Scenario 3: Client string is missing - Should fail (Auth required but no token provided)
        with temporary_settings({PREFECT_API_AUTH_STRING: None}):
            # Match the client's formatted error message, including the reason sent by puppeteer
            with pytest.raises(
                Exception, match=r"Unable to authenticate.*Reason: nope"
            ):
                async with get_events_subscriber():
                    pass  # Connection should fail during __aenter__


def test_events_client_sends_basic_auth_header():
    """The handshake carries the auth string as a basic auth header so that servers
    and proxies that authenticate the upgrade request accept the connection"""
    with temporary_settings(
        {
            PREFECT_API_URL: "http://localhost:4200/api",
            PREFECT_API_AUTH_STRING: "admin:pass",
        }
    ):
        client = PrefectEventsClient()

    token = base64.b64encode(b"admin:pass").decode()
    assert client._connect.additional_headers == {"Authorization": f"Basic {token}"}


def test_events_client_omits_basic_auth_header_without_auth_string():
    with temporary_settings(
        {
            PREFECT_API_URL: "http://localhost:4200/api",
            PREFECT_API_AUTH_STRING: None,
        }
    ):
        client = PrefectEventsClient()

    assert not client._connect.additional_headers


def test_cloud_events_client_sends_bearer_auth_header():
    with temporary_settings(
        {
            PREFECT_API_URL: "https://cloudy/api",
            PREFECT_API_KEY: "my-token",
            PREFECT_API_AUTH_STRING: "admin:pass",
        }
    ):
        client = PrefectCloudEventsClient()

    assert client._connect.additional_headers == {"Authorization": "bearer my-token"}


@pytest.mark.parametrize(
    ("cancel", "close_raises"),
    [
        pytest.param(False, False, id="rejected"),
        pytest.param(True, False, id="cancelled"),
        pytest.param(False, True, id="rejected-with-cleanup-error"),
    ],
)
async def test_events_client_closes_socket_when_context_fails_to_enter(
    monkeypatch: pytest.MonkeyPatch, cancel: bool, close_raises: bool
):
    monkeypatch.setattr("prefect.events.clients.check_server_version", AsyncMock())
    auth_started = asyncio.Event()
    disconnected = asyncio.Event()

    async def handle_connection(websocket: ServerConnection) -> None:
        await websocket.recv()
        auth_started.set()
        if not cancel:
            await websocket.send('{"type": "auth_failure", "reason": "denied"}')
        await websocket.wait_closed()
        disconnected.set()

    async with serve(
        handle_connection, "127.0.0.1", 0, subprotocols=["prefect"]
    ) as server:
        port = server.sockets[0].getsockname()[1]
        client = PrefectEventsClient(f"http://127.0.0.1:{port}/api")
        if close_raises:
            close = client._connect.__aexit__

            async def close_with_error(exc_type, exc_val, exc_tb):
                await close(exc_type, exc_val, exc_tb)
                raise OSError("WebSocket cleanup failed")

            monkeypatch.setattr(client._connect, "__aexit__", close_with_error)

        async def use_client() -> None:
            async with client:
                pytest.fail("the context should fail to enter")

        async with asyncio.timeout(5):
            if cancel:
                task = asyncio.create_task(use_client())
                await auth_started.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(Exception, match="Unable to authenticate"):
                    await use_client()

            await disconnected.wait()


async def test_events_client_aexit_handles_failed_connection(
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that PrefectEventsClient.__aexit__ doesn't raise AttributeError when
    the websocket connection was never successfully established.

    This guards against regression of the bug where __aexit__ would unconditionally
    call self._connect.__aexit__() even when the connection failed during __aenter__,
    causing an AttributeError because the websockets library only sets the "connection"
    attribute after a successful connection.
    """

    class MockConnectFailsOnEnter:
        async def __aenter__(self):
            raise ConnectionError("Connection failed")

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            raise AttributeError("'connect' object has no attribute 'connection'")

    def mock_connect(*args, **kwargs):
        return MockConnectFailsOnEnter()

    monkeypatch.setattr("prefect.events.clients.websocket_connect", mock_connect)

    with pytest.raises(ConnectionError, match="Connection failed"):
        async with PrefectEventsClient("ws://localhost"):
            pass


async def test_events_subscriber_aexit_handles_failed_connection(
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that PrefectEventSubscriber.__aexit__ doesn't raise AttributeError when
    the websocket connection was never successfully established.

    This guards against regression of the bug where __aexit__ would unconditionally
    call self._connect.__aexit__() even when the connection failed during __aenter__,
    causing an AttributeError because the websockets library only sets the "connection"
    attribute after a successful connection.
    """
    from prefect.events.clients import PrefectEventSubscriber

    class MockConnectFailsOnEnter:
        async def __aenter__(self):
            raise ConnectionError("Connection failed")

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            raise AttributeError("'connect' object has no attribute 'connection'")

    def mock_connect(*args, **kwargs):
        return MockConnectFailsOnEnter()

    monkeypatch.setattr("prefect.events.clients.subscriber_connect", mock_connect)

    with pytest.raises(ConnectionError, match="Connection failed"):
        async with PrefectEventSubscriber(api_url="http://localhost/api"):
            pass


async def test_initial_connection_retries_and_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    example_event_1: Event,
):
    """Test that initial connection in __aenter__ retries on ConnectionClosed errors
    and eventually succeeds after a few failures."""
    attempt_count = [0]
    max_failures = 2

    class MockPong:
        def __await__(self):
            return iter([])

    class MockWebSocket:
        async def ping(self):
            return MockPong()

        async def send(self, data):
            pass

        async def recv(self):
            return '{"type": "auth_success"}'

    class MockConnect:
        def __init__(self):
            self.connection = None

        async def __aenter__(self):
            attempt_count[0] += 1
            if attempt_count[0] <= max_failures:
                raise ConnectionClosedError(None, None)
            self.connection = MockWebSocket()
            return self.connection

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    def mock_connect(*args, **kwargs):
        return MockConnect()

    monkeypatch.setattr("prefect.events.clients.websocket_connect", mock_connect)

    async with PrefectEventsClient("ws://localhost") as client:
        assert client._websocket is not None

    # Verify we attempted the expected number of times
    assert attempt_count[0] == max_failures + 1


@pytest.mark.parametrize("attempts", [4, 1, 0])
async def test_initial_connection_exhausts_all_retry_attempts(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    attempts: int,
):
    """Test that initial connection in __aenter__ attempts exactly
    reconnection_attempts + 1 times before giving up."""
    attempt_count = [0]

    class MockConnect:
        async def __aenter__(self):
            attempt_count[0] += 1
            raise ConnectionClosedError(None, None)

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    def mock_connect(*args, **kwargs):
        return MockConnect()

    monkeypatch.setattr("prefect.events.clients.websocket_connect", mock_connect)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(ConnectionClosedError):
            async with PrefectEventsClient(
                "ws://localhost", reconnection_attempts=attempts
            ):
                pass

    # Should have attempted exactly reconnection_attempts + 1 times
    assert attempt_count[0] == attempts + 1

    # Should have logged a warning on the final failure
    assert any(
        "Unable to connect to 'ws" in record.message for record in caplog.records
    )


async def test_initial_connection_non_retryable_exception_propagates_immediately(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Test that non-retryable exceptions (not ConnectionClosed or TimeoutError)
    propagate immediately without retry."""
    attempt_count = [0]

    class MockConnect:
        async def __aenter__(self):
            attempt_count[0] += 1
            raise ValueError("Configuration error")

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    def mock_connect(*args, **kwargs):
        return MockConnect()

    monkeypatch.setattr("prefect.events.clients.websocket_connect", mock_connect)

    with pytest.raises(ValueError, match="Configuration error"):
        async with PrefectEventsClient("ws://localhost", reconnection_attempts=5):
            pass

    # Should have only attempted once - no retries for non-retryable exceptions
    assert attempt_count[0] == 1


async def test_initial_connection_retries_on_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that initial connection in __aenter__ retries on TimeoutError."""
    attempt_count = [0]
    max_failures = 2

    class MockPong:
        def __await__(self):
            return iter([])

    class MockWebSocket:
        async def ping(self):
            return MockPong()

        async def send(self, data):
            pass

        async def recv(self):
            return '{"type": "auth_success"}'

    class MockConnect:
        def __init__(self):
            self.connection = None

        async def __aenter__(self):
            attempt_count[0] += 1
            if attempt_count[0] <= max_failures:
                raise TimeoutError("Connection timed out")
            self.connection = MockWebSocket()
            return self.connection

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    def mock_connect(*args, **kwargs):
        return MockConnect()

    monkeypatch.setattr("prefect.events.clients.websocket_connect", mock_connect)

    async with PrefectEventsClient("ws://localhost") as client:
        assert client._websocket is not None

    assert attempt_count[0] == max_failures + 1


async def test_initial_connection_backoff_timing(
    monkeypatch: pytest.MonkeyPatch,
):
    """Test that initial connection retries follow the correct backoff pattern:
    no sleep for first 3 attempts (indices 0, 1, 2), 1 second sleep thereafter."""
    attempt_count = [0]
    sleep_calls = []

    async def mock_sleep(seconds):
        sleep_calls.append(seconds)
        # Don't actually sleep in tests

    class MockConnect:
        async def __aenter__(self):
            attempt_count[0] += 1
            raise ConnectionClosedError(None, None)

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            pass

    def mock_connect(*args, **kwargs):
        return MockConnect()

    monkeypatch.setattr("prefect.events.clients.websocket_connect", mock_connect)

    # Use 5 reconnection attempts (6 total attempts: indices 0-5)
    # Sleep happens after failed attempts where i > 2, but before the next attempt.
    # So sleep is called after i=3 and i=4 (before attempts 5 and 6).
    # The final attempt (i=5) fails and raises, so no sleep after it.
    # Patch `asyncio.sleep` only as seen by `prefect.events.clients`. Patching
    # `asyncio.sleep` globally also intercepts sleeps from unrelated background
    # tasks on the shared event loop (e.g. WebSocket keepalive pings).
    with (
        patch("prefect.events.clients.asyncio", wraps=asyncio, sleep=mock_sleep),
        pytest.raises(ConnectionClosedError),
    ):
        async with PrefectEventsClient("ws://localhost", reconnection_attempts=5):
            pass

    assert attempt_count[0] == 6

    # Sleep should be called for attempts where i > 2 (indices 3, 4)
    # That's 2 sleep calls, each for 1 second
    assert len(sleep_calls) == 2
    assert all(s == 1 for s in sleep_calls)


async def test_background_checkpoint_clears_unconfirmed_events(
    Client: Type[PrefectEventsClient],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """The background checkpoint task should periodically confirm events even
    when the count threshold hasn't been reached. This prevents unbounded growth
    of the unconfirmed events buffer for low-throughput connections."""
    client = Client(
        checkpoint_every=1000,  # high count threshold, won't be reached
        checkpoint_interval=0.1,  # short interval so test completes quickly
    )
    async with client:
        await client.emit(example_event_1)
        await client.emit(example_event_2)
        assert len(client._unconfirmed_events) == 2

        await wait_for_events_to_be_confirmed(client)
        assert len(client._unconfirmed_events) == 0

    assert recorder.events == [example_event_1, example_event_2]


async def test_reconnect_only_resends_events_after_interval_checkpoint(
    example_event_1: Event,
    example_event_2: Event,
    example_event_3: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """After a background checkpoint clears confirmed events, a reconnect should
    only resend events emitted after the checkpoint, not the full history."""
    client = PrefectEventsClient(
        checkpoint_every=1000,
        checkpoint_interval=0.1,
    )
    async with client:
        await client.emit(example_event_1)
        await client.emit(example_event_2)

        await wait_for_events_to_be_confirmed(client)
        assert len(client._unconfirmed_events) == 0

        # Now disconnect; only event_3 (emitted after the checkpoint) should be resent
        puppeteer.hard_disconnect_after = example_event_3.id
        await client.emit(example_event_3)

        # The background checkpoint pings the dead connection, reconnects, and
        # resends the events still unconfirmed
        await wait_for_events_to_be_confirmed(client)
        assert len(client._unconfirmed_events) == 0

    assert_recorded_events_in_order(
        recorder,
        [example_event_1, example_event_2, example_event_3],
    )
    assert recorder.events == [
        example_event_1,
        example_event_2,
        example_event_3,
        example_event_3,
    ]
    assert recorder.connections == 2


async def test_background_checkpoint_reconnects_after_connection_loss(
    example_event_1: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """If the connection dies while events are unconfirmed (e.g. a server
    restart) and nothing else is emitted, the background checkpoint task should
    reconnect and resend them instead of pinging the dead connection forever."""
    client = PrefectEventsClient(
        checkpoint_every=1000,
        checkpoint_interval=0.1,
    )
    async with client:
        # Sever the connection server-side as soon as the event is received,
        # before any checkpoint can confirm it
        puppeteer.hard_disconnect_after = example_event_1.id
        await client.emit(example_event_1)
        assert client._unconfirmed_events == [example_event_1]

        # Wait for the background checkpoint to notice the dead connection,
        # reconnect, resend, and confirm
        await wait_for_events_to_be_confirmed(client)
        assert len(client._unconfirmed_events) == 0

    # The event was received once before the disconnect and once as a resend
    assert recorder.events == [example_event_1, example_event_1]
    assert recorder.connections == 2


async def test_background_checkpoint_retries_reconnect_until_server_available(
    example_event_1: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """If the server is unavailable when the background checkpoint tries to
    reconnect, it should keep retrying each interval and deliver the
    unconfirmed events once the server comes back."""
    client = PrefectEventsClient(
        checkpoint_every=1000,
        checkpoint_interval=0.1,
    )
    async with client:
        puppeteer.hard_disconnect_after = example_event_1.id
        puppeteer.refuse_any_further_connections = True
        await client.emit(example_event_1)

        # Several intervals of failed reconnects: the event is still held and
        # the checkpoint task is still alive
        await asyncio.sleep(0.35)
        assert client._unconfirmed_events == [example_event_1]

        puppeteer.refuse_any_further_connections = False
        await wait_for_events_to_be_confirmed(client)
        assert len(client._unconfirmed_events) == 0

    assert recorder.events[-1] == example_event_1


async def test_failed_resend_keeps_unconfirmed_events(
    example_event_1: Event,
    example_event_2: Event,
    example_event_3: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
    monkeypatch: pytest.MonkeyPatch,
):
    """If the connection dies again partway through resending unconfirmed
    events, the events not yet confirmed stay in the buffer so a later
    reconnect can retry them."""
    client = PrefectEventsClient(
        checkpoint_every=1,
        checkpoint_interval=60,  # keep the background loop out of the way
    )
    async with client:
        # Fail the second resend, as if the connection died mid-batch
        real_send = ClientConnection.send

        async def flaky_send(self: ClientConnection, message: str) -> None:
            if str(example_event_2.id) in message:
                raise ConnectionClosedError(None, None)
            await real_send(self, message)

        monkeypatch.setattr(ClientConnection, "send", flaky_send)
        client._unconfirmed_events = [
            example_event_1,
            example_event_2,
            example_event_3,
        ]

        with pytest.raises(ConnectionClosedError):
            await client._reconnect()

        assert client._unconfirmed_events == [example_event_2, example_event_3]


async def test_concurrent_emits_reconnect_once_after_disconnect(
    Client: Type[PrefectEventsClient],
    example_event_1: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """When tasks sharing a client all find the connection closed, one of
    them reconnects and the rest send on its connection."""
    client = Client(checkpoint_every=1000)
    async with client:
        puppeteer.hard_disconnect_after = example_event_1.id
        await client.emit(example_event_1)
        assert client._websocket
        await client._websocket.wait_closed()

        events = [
            Event(
                event="concurrent.event",
                resource={"prefect.resource.id": f"concurrent.{i}"},
            )
            for i in range(50)
        ]
        async with asyncio.TaskGroup() as tg:
            for event in events:
                tg.create_task(client.emit(event))

    assert recorder.connections == 2
    assert_recorded_events_in_order(recorder, [example_event_1, *events])


async def test_exit_waits_for_emit_in_flight(
    Client: Type[PrefectEventsClient],
    example_event_1: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
    monkeypatch: pytest.MonkeyPatch,
):
    """Closing the client while an emit is in flight leaves no connection or
    checkpoint task behind."""
    pinging = asyncio.Event()
    real_ping = ClientConnection.ping

    async def slow_ping(self: ClientConnection, data: None = None):
        pinging.set()
        await asyncio.sleep(0.1)
        return await real_ping(self, data)

    client = Client(checkpoint_every=1)
    async with client:
        monkeypatch.setattr(ClientConnection, "ping", slow_ping)
        emit = asyncio.create_task(client.emit(example_event_1))
        await pinging.wait()
    await emit

    assert client._websocket is None
    assert client._checkpoint_task is None
    assert recorder.connections == 1
