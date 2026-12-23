import asyncio
import json
from datetime import timedelta
from typing import Optional, Type
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import (
    ConnectionClosed,
    ConnectionClosedError,
    ConnectionClosedOK,
)
from websockets.headers import build_authorization_basic
from websockets.protocol import State as WebsocketState

from prefect.events import Event, get_events_subscriber
from prefect.events.clients import (
    PrefectCloudAccountEventSubscriber,
    PrefectCloudEventSubscriber,
    PrefectEventSubscriber,
)
from prefect.events.filters import EventFilter, EventNameFilter
from prefect.settings import (
    PREFECT_API_AUTH_STRING,
    PREFECT_API_KEY,
    PREFECT_API_URL,
    PREFECT_CLIENT_CUSTOM_HEADERS,
    PREFECT_CLIENT_SERVER_VERSION_CHECK_ENABLED,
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


@pytest.fixture
def server_settings():
    with temporary_settings(
        {
            PREFECT_API_URL: "https://locally/api",
            PREFECT_CLOUD_API_URL: "https://cloudy/api",
        }
    ):
        yield


async def test_constructs_server_client(server_settings):
    assert isinstance(get_events_subscriber(), PrefectEventSubscriber)


async def test_constructs_client_when_ephemeral_enabled(ephemeral_settings):
    assert isinstance(get_events_subscriber(), PrefectEventSubscriber)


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
            get_events_subscriber()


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


async def test_constructs_cloud_client(cloud_settings):
    assert isinstance(get_events_subscriber(), PrefectCloudEventSubscriber)


def pytest_generate_tests(metafunc: pytest.Metafunc):
    fixtures = set(metafunc.fixturenames)

    cloud_subscribers = [
        (
            PrefectCloudEventSubscriber,
            "/accounts/A/workspaces/W/events/out",
            "my-token",
        ),
        (PrefectCloudAccountEventSubscriber, "/accounts/A/events/out", "my-token"),
    ]
    subscribers = [
        # The base subscriber for OSS will just use the API URL, which is set to a
        # Cloud URL here, but it would usually be just /events/out
        (PrefectEventSubscriber, "/accounts/A/workspaces/W/events/out", None),
    ] + cloud_subscribers

    if "Subscriber" in fixtures:
        metafunc.parametrize("Subscriber,socket_path,token", subscribers)
    elif "CloudSubscriber" in fixtures:
        metafunc.parametrize("CloudSubscriber,socket_path,token", cloud_subscribers)


@pytest.fixture(autouse=True)
def api_setup(events_cloud_api_url: str):
    with temporary_settings(
        updates={
            PREFECT_API_URL: events_cloud_api_url,
            PREFECT_API_KEY: "my-token",
        }
    ):
        yield


async def test_subscriber_can_connect_with_defaults(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_2]

    async with Subscriber() as subscriber:
        for _ in range(2):
            recorder.events.append(await anext(subscriber))

    assert recorder.connections == 1
    assert recorder.path == socket_path
    assert recorder.events == [example_event_1, example_event_2]
    assert recorder.token == puppeteer.token
    assert subscriber._filter
    assert recorder.filter == subscriber._filter


async def test_cloud_subscriber_complains_without_api_url_and_key(
    CloudSubscriber: Type[PrefectCloudEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    with temporary_settings(updates={PREFECT_API_KEY: "", PREFECT_API_URL: ""}):
        with pytest.raises(ValueError, match="must be provided or set"):
            CloudSubscriber()


async def test_subscriber_can_connect_and_receive_one_event(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_2]

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    async with Subscriber(
        filter=filter,
        reconnection_attempts=0,
    ) as subscriber:
        for _ in range(2):
            recorder.events.append(await anext(subscriber))

    assert recorder.connections == 1
    assert recorder.path == socket_path
    assert recorder.events == [example_event_1, example_event_2]
    assert recorder.token == puppeteer.token
    assert recorder.filter == filter


async def test_subscriber_specifying_negative_reconnects_gets_error(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_2]

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    with pytest.raises(ValueError, match="non-negative"):
        Subscriber(
            filter=filter,
            reconnection_attempts=-1,
        )

    assert recorder.connections == 0


async def test_subscriber_raises_on_invalid_auth_with_soft_denial(
    CloudSubscriber: Type[PrefectCloudEventSubscriber],
    socket_path: str,
    token: Optional[str],
    events_cloud_api_url: str,
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    puppeteer.token = "my-token"
    puppeteer.outgoing_events = [example_event_1, example_event_2]

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    with pytest.raises(Exception, match="Unable to authenticate"):
        subscriber = CloudSubscriber(
            events_cloud_api_url,
            "bogus",
            filter=filter,
            reconnection_attempts=0,
        )
        await subscriber.__aenter__()

    assert recorder.connections == 1
    assert recorder.path == socket_path
    assert recorder.token == "bogus"
    assert recorder.events == []


async def test_cloud_subscriber_raises_on_invalid_auth_with_hard_denial(
    CloudSubscriber: Type[PrefectCloudEventSubscriber],
    socket_path: str,
    token: Optional[str],
    events_cloud_api_url: str,
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    puppeteer.hard_auth_failure = True
    puppeteer.token = "my-token"
    puppeteer.outgoing_events = [example_event_1, example_event_2]

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    with pytest.raises(Exception, match="Unable to authenticate"):
        subscriber = CloudSubscriber(
            events_cloud_api_url,
            "bogus",
            filter=filter,
            reconnection_attempts=0,
        )
        await subscriber.__aenter__()

    assert recorder.connections == 1
    assert recorder.path == socket_path
    assert recorder.token == "bogus"
    assert recorder.events == []


async def test_subscriber_reconnects_on_hard_disconnects(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_2]
    puppeteer.hard_disconnect_after = example_event_1.id

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    async with Subscriber(
        filter=filter,
        reconnection_attempts=2,
    ) as subscriber:
        for _ in range(2):
            recorder.events.append(await anext(subscriber))

    assert recorder.connections == 2
    assert recorder.events == [example_event_1, example_event_2]


async def test_subscriber_retains_replay_cursor_across_long_reconnect(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
    monkeypatch: pytest.MonkeyPatch,
):
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_2]
    puppeteer.hard_disconnect_after = example_event_1.id

    current_time = example_event_1.occurred + timedelta(seconds=10)
    monkeypatch.setattr(
        "prefect.types._datetime.now",
        lambda tz: current_time,
    )

    async with Subscriber(
        filter=EventFilter(event=EventNameFilter(name=["example.event"])),
        reconnection_attempts=2,
    ) as subscriber:
        assert await anext(subscriber) == example_event_1

        current_time += timedelta(minutes=2)

        assert await anext(subscriber) == example_event_2

    assert recorder.connections == 2
    assert recorder.filter is not None
    assert recorder.filter.occurred.since <= example_event_1.occurred


async def test_subscriber_stops_on_clean_disconnect_by_default(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
):
    subscriber = Subscriber()
    subscriber._websocket = AsyncMock()
    subscriber._websocket.recv.side_effect = ConnectionClosedOK(None, None, None)
    subscriber._reconnect = AsyncMock()

    with pytest.raises(StopAsyncIteration):
        await subscriber.__anext__()

    subscriber._reconnect.assert_not_awaited()


async def test_subscriber_reconnects_on_clean_disconnect_when_configured(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
):
    subscriber = Subscriber(reconnection_attempts=1, reconnect_on_clean_close=True)
    subscriber._websocket = AsyncMock()
    subscriber._websocket.recv.side_effect = ConnectionClosedOK(None, None, None)

    reconnected_websocket = AsyncMock()
    reconnected_websocket.recv.return_value = json.dumps(
        {"type": "event", "event": example_event_1.model_dump(mode="json")}
    ).encode()

    async def reconnect() -> None:
        subscriber._websocket = reconnected_websocket

    subscriber._reconnect = reconnect

    assert await subscriber.__anext__() == example_event_1


async def test_subscriber_limits_consecutive_clean_disconnects(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
):
    subscriber = Subscriber(reconnection_attempts=1, reconnect_on_clean_close=True)
    subscriber._websocket = AsyncMock()
    subscriber._websocket.recv.side_effect = ConnectionClosedOK(None, None, None)

    async def reconnect() -> None:
        subscriber._websocket = AsyncMock()
        subscriber._websocket.recv.side_effect = ConnectionClosedOK(None, None, None)

    subscriber._reconnect = reconnect

    with pytest.raises(ConnectionClosedOK):
        await subscriber.__anext__()


async def test_subscriber_raises_when_clean_close_during_reconnect_exhausts_retries():
    subscriber = PrefectEventSubscriber(
        "http://example.com",
        reconnection_attempts=1,
        reconnect_on_clean_close=True,
    )
    subscriber._websocket = AsyncMock(spec=ClientConnection)
    subscriber._websocket.recv.side_effect = ConnectionClosedError(None, None)

    reconnect_error = ConnectionClosedOK(None, None, None)
    reconnect_socket = AsyncMock(spec=ClientConnection)
    reconnect_socket.ping.side_effect = reconnect_error
    subscriber._connect = AsyncMock()
    subscriber._connect.__aenter__.return_value = reconnect_socket

    with pytest.raises(ConnectionClosedOK) as exc_info:
        await anext(subscriber)

    assert exc_info.value is reconnect_error


async def test_subscriber_gives_up_after_so_many_attempts(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_2]
    puppeteer.hard_disconnect_after = example_event_1.id

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    with pytest.raises(ConnectionClosedError):
        async with Subscriber(
            filter=filter,
            reconnection_attempts=4,
        ) as subscriber:
            recorder.events.append(await anext(subscriber))
            puppeteer.refuse_any_further_connections = True
            await anext(subscriber)

    assert recorder.connections == 1 + 4


async def test_subscriber_skips_duplicate_events(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_1, example_event_2]

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    async with Subscriber(filter=filter) as subscriber:
        for _ in range(2):
            recorder.events.append(await anext(subscriber))

    assert recorder.events == [example_event_1, example_event_2]


async def test_subscriber_retries_on_connection_closed_during_initial_connection(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """Test that __aenter__ retries on ConnectionClosed during initial connection."""
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_2]

    # Start with refusing connections, then allow after first attempt
    puppeteer.refuse_any_further_connections = True

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    subscriber = Subscriber(
        filter=filter,
        reconnection_attempts=3,
    )

    # Mock _reconnect to fail twice then succeed
    original_reconnect = subscriber._reconnect
    call_count = 0

    async def mock_reconnect():
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            raise ConnectionClosed(None, None)
        puppeteer.refuse_any_further_connections = False
        return await original_reconnect()

    subscriber._reconnect = mock_reconnect

    async with subscriber:
        for _ in range(2):
            recorder.events.append(await anext(subscriber))

    assert call_count == 3  # Failed twice, succeeded on third attempt
    assert recorder.events == [example_event_1, example_event_2]


async def test_subscriber_retries_on_timeout_error_during_initial_connection(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    example_event_2: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """Test that __aenter__ retries on TimeoutError during initial connection."""
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1, example_event_2]

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    subscriber = Subscriber(
        filter=filter,
        reconnection_attempts=3,
    )

    # Mock _reconnect to fail with TimeoutError twice then succeed
    original_reconnect = subscriber._reconnect
    call_count = 0

    async def mock_reconnect():
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            raise TimeoutError("Connection timed out")
        return await original_reconnect()

    subscriber._reconnect = mock_reconnect

    async with subscriber:
        for _ in range(2):
            recorder.events.append(await anext(subscriber))

    assert call_count == 3  # Failed twice, succeeded on third attempt
    assert recorder.events == [example_event_1, example_event_2]


async def test_subscriber_gives_up_after_exhausting_retries_during_initial_connection(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """Test that __aenter__ propagates error after exhausting all retry attempts."""
    puppeteer.token = token

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    subscriber = Subscriber(
        filter=filter,
        reconnection_attempts=2,
    )

    # Mock _reconnect to always fail
    call_count = 0

    async def mock_reconnect():
        nonlocal call_count
        call_count += 1
        raise ConnectionClosed(None, None)

    subscriber._reconnect = mock_reconnect

    with pytest.raises(ConnectionClosed):
        await subscriber.__aenter__()

    # Should have tried initial attempt + 2 retries = 3 total attempts
    assert call_count == 3


async def test_subscriber_initial_connection_does_not_retry_on_other_exceptions(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """Test that __aenter__ does not retry on exceptions other than ConnectionClosed/TimeoutError."""
    puppeteer.token = token

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    subscriber = Subscriber(
        filter=filter,
        reconnection_attempts=5,
    )

    # Mock _reconnect to fail with a different exception type
    call_count = 0

    async def mock_reconnect():
        nonlocal call_count
        call_count += 1
        raise ValueError("Configuration error")

    subscriber._reconnect = mock_reconnect

    with pytest.raises(ValueError, match="Configuration error"):
        await subscriber.__aenter__()

    # Should have only tried once since ValueError is not retried
    assert call_count == 1


async def test_subscriber_resets_retry_counter_after_successful_reconnect(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    example_event_1: Event,
    recorder: Recorder,
    puppeteer: Puppeteer,
):
    """Test that the retry counter resets after each successful reconnection,
    allowing the subscriber to survive more total disconnections than
    reconnection_attempts.

    Regression test for https://github.com/PrefectHQ/prefect/issues/18428
    """
    puppeteer.token = token
    puppeteer.outgoing_events = [example_event_1]

    filter = EventFilter(event=EventNameFilter(name=["example.event"]))

    async with Subscriber(
        filter=filter,
        reconnection_attempts=2,
    ) as subscriber:
        reconnect_count = 0
        event_json = json.dumps(
            {"type": "event", "event": example_event_1.model_dump(mode="json")}
        ).encode()

        async def mock_reconnect():
            nonlocal reconnect_count
            reconnect_count += 1
            mock_ws = AsyncMock()
            if reconnect_count <= 3:
                mock_ws.recv = AsyncMock(side_effect=ConnectionClosedError(None, None))
            else:
                mock_ws.recv = AsyncMock(return_value=event_json)
            subscriber._websocket = mock_ws

        subscriber._reconnect = mock_reconnect
        subscriber._websocket = AsyncMock()
        subscriber._websocket.recv = AsyncMock(
            side_effect=ConnectionClosedError(None, None)
        )

        event = await subscriber.__anext__()
        recorder.events.append(event)

    assert reconnect_count == 4
    assert recorder.events == [example_event_1]


async def test_subscriber_backs_off_when_reconnects_keep_dropping(
    example_event_1: Event, monkeypatch: pytest.MonkeyPatch
):
    """A server that accepts the connection and then drops it right away must
    not make the client reconnect in a tight loop: a successful reconnect
    resets the retry limit, but not the backoff."""
    subscriber = PrefectEventSubscriber(
        "http://example.com",
        reconnection_attempts=2,
    )
    subscriber._websocket = AsyncMock()
    subscriber._websocket.recv.side_effect = ConnectionClosedError(None, None)

    reconnect_count = 0

    async def reconnect() -> None:
        nonlocal reconnect_count
        reconnect_count += 1
        subscriber._websocket = AsyncMock()
        if reconnect_count < 6:
            subscriber._websocket.recv.side_effect = ConnectionClosedError(None, None)
        else:
            subscriber._websocket.recv.return_value = orjson.dumps(
                {"type": "event", "event": example_event_1.model_dump(mode="json")}
            )

    subscriber._reconnect = reconnect
    sleep = AsyncMock()
    monkeypatch.setattr("prefect.events.clients.asyncio.sleep", sleep)

    assert await anext(subscriber) == example_event_1
    assert reconnect_count == 6
    # The first two retries are quick; every one after that waits.
    assert sleep.await_count == 4


async def test_subscriber_backoff_resets_on_new_event_not_on_replayed_event(
    example_event_1: Event, example_event_2: Event, monkeypatch: pytest.MonkeyPatch
):
    """A replayed event the client has already seen is not progress, so the
    backoff keeps counting through it; a newly delivered event starts it over."""
    example_event_3 = example_event_2.model_copy(update={"id": uuid4()})
    subscriber = PrefectEventSubscriber(
        "http://example.com",
        reconnection_attempts=2,
    )
    subscriber._seen_events[example_event_1.id] = True
    subscriber._websocket = AsyncMock()
    subscriber._websocket.recv.side_effect = ConnectionClosedError(None, None)

    def frame(event: Event) -> bytes:
        return orjson.dumps({"type": "event", "event": event.model_dump(mode="json")})

    sockets = [
        [ConnectionClosedError(None, None)],
        [ConnectionClosedError(None, None)],
        # the already-seen event is replayed, then the connection drops again
        [frame(example_event_1), ConnectionClosedError(None, None)],
        [frame(example_event_2), ConnectionClosedError(None, None)],
        [frame(example_event_3)],
    ]

    async def reconnect() -> None:
        subscriber._websocket = AsyncMock()
        subscriber._websocket.recv.side_effect = sockets.pop(0)

    subscriber._reconnect = reconnect
    sleep = AsyncMock()
    monkeypatch.setattr("prefect.events.clients.asyncio.sleep", sleep)

    # four drops before a new event: the first two retries are quick, and the
    # replayed event between the third and fourth does not reset the backoff
    assert await anext(subscriber) == example_event_2
    assert sleep.await_count == 2

    # the new event started the backoff over: the next drop retries at once
    assert await anext(subscriber) == example_event_3
    assert sleep.await_count == 2
    assert not sockets


async def test_subscriber_closes_socket_when_setup_is_cancelled(
    Subscriber: Type[PrefectEventSubscriber],
    socket_path: str,
    token: Optional[str],
    recorder: Recorder,
    puppeteer: Puppeteer,
    monkeypatch: pytest.MonkeyPatch,
):
    """A setup abandoned mid-handshake must not leak its open socket, since a
    context that fails to enter is never exited by its caller."""
    puppeteer.token = token

    awaiting_auth_response = asyncio.Event()
    websocket: ClientConnection | None = None

    async def never_respond(self: ClientConnection, *args: object, **kwargs: object):
        nonlocal websocket
        websocket = self
        awaiting_auth_response.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ClientConnection, "recv", never_respond)

    subscriber = Subscriber(
        filter=EventFilter(event=EventNameFilter(name=["example.event"])),
        reconnection_attempts=0,
    )
    # Cancel only once the handshake is actually in flight, rather than after a
    # fixed timeout that can elapse before the socket is even opened under load
    setup = asyncio.create_task(subscriber.__aenter__())
    handshake = asyncio.create_task(awaiting_auth_response.wait())
    await asyncio.wait({setup, handshake}, return_when=asyncio.FIRST_COMPLETED)
    handshake.cancel()
    if setup.done():
        setup.result()  # surface an early setup failure
        pytest.fail("setup completed without waiting on the auth response")
    setup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await setup

    assert recorder.connections == 1
    assert websocket is not None
    assert websocket.state is WebsocketState.CLOSED


@pytest.mark.parametrize(
    "userinfo,custom_headers,expected_authorization",
    [
        pytest.param("", {}, [build_authorization_basic("admin", "pass")], id="basic"),
        pytest.param(
            "gateway:secret@",
            {},
            [build_authorization_basic("gateway", "secret")],
            id="url-credentials",
        ),
        pytest.param(
            "", {"authorization": "Bearer custom"}, ["Bearer custom"], id="bearer"
        ),
        pytest.param("", {"Cookie": "session=custom"}, [], id="cookie"),
        pytest.param("", {"X-Gateway-Key": "custom"}, [], id="gateway-key"),
        pytest.param(
            "",
            {
                "X-Trace": "trace",
                "Authorization": build_authorization_basic("gw", "pw"),
            },
            [build_authorization_basic("gw", "pw")],
            id="trace-and-explicit-basic",
        ),
    ],
)
async def test_subscriber_gateway_credentials_and_prefect_auth_frame(
    userinfo: str, custom_headers: dict[str, str], expected_authorization: list[str]
):
    handshakes: list[tuple[Headers, dict[str, str]]] = []

    async def handler(socket: ServerConnection) -> None:
        assert socket.request is not None
        handshakes.append((socket.request.headers, json.loads(await socket.recv())))
        await socket.send('{"type":"auth_success"}')
        await socket.wait_closed()

    async with serve(handler, "127.0.0.1", 0, subprotocols=["prefect"]) as server:
        port = server.sockets[0].getsockname()[1]
        with temporary_settings(
            {
                PREFECT_API_URL: f"http://{userinfo}127.0.0.1:{port}/api",
                PREFECT_API_AUTH_STRING: "admin:pass",
                PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers,
                PREFECT_CLIENT_SERVER_VERSION_CHECK_ENABLED: False,
            }
        ):
            async with PrefectEventSubscriber():
                headers, auth_frame = handshakes[0]
                assert headers.get_all("Authorization") == expected_authorization
                for name, value in custom_headers.items():
                    assert headers.get_all(name) == [value]
                assert auth_frame == {"type": "auth", "token": "admin:pass"}


def test_subscriber_omits_basic_auth_header_without_auth_string():
    with temporary_settings(
        {
            PREFECT_API_URL: "http://localhost:4200/api",
            PREFECT_API_AUTH_STRING: None,
        }
    ):
        subscriber = PrefectEventSubscriber()

    assert not subscriber._connect.additional_headers


@pytest.mark.parametrize(
    "subscriber_class",
    [PrefectCloudEventSubscriber, PrefectCloudAccountEventSubscriber],
)
def test_cloud_subscribers_omit_basic_auth_header(
    subscriber_class: Type[PrefectEventSubscriber],
):
    with temporary_settings(
        {
            PREFECT_API_URL: "https://cloudy/api/accounts/1/workspaces/2",
            PREFECT_API_KEY: "my-token",
            PREFECT_API_AUTH_STRING: "admin:pass",
        }
    ):
        subscriber = subscriber_class()

    assert not subscriber._connect.additional_headers
