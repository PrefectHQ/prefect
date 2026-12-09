import json
import ssl
import warnings
from typing import Any, Optional
from unittest.mock import patch

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.headers import build_authorization_basic
from websockets.http11 import Response
from websockets.protocol import Subprotocol

import prefect
from prefect._internal.websockets import (
    create_ssl_context_for_websocket,
    subscriber_connect,
    websocket_connect,
)
from prefect.client.constants import SERVER_API_VERSION
from prefect.events.clients import PrefectEventsClient, events_in_socket_from_api_url
from prefect.settings import (
    PREFECT_API_AUTH_STRING,
    PREFECT_API_TLS_INSECURE_SKIP_VERIFY,
    PREFECT_CLIENT_CUSTOM_HEADERS,
    temporary_settings,
)


def test_websocket_connect_factory():
    """Test that websocket_connect returns a connect instance"""
    connector = websocket_connect("wss://example.com")
    assert isinstance(connector, connect)


@pytest.mark.parametrize(
    "location, same_origin",
    [
        ("ws://FIRST.example.invalid:80/stream", True),
        ("ws://second.example.invalid/stream", False),
        ("ws://first.example.invalid:8080/stream", False),
        ("wss://first.example.invalid:80/stream", False),
    ],
)
def test_subscriber_sends_generated_basic_only_on_same_origin_redirects(
    location: str, same_origin: bool
):
    with temporary_settings(
        {PREFECT_API_AUTH_STRING: "example:example", PREFECT_CLIENT_CUSTOM_HEADERS: {}}
    ):
        connector = subscriber_connect("ws://first.example.invalid/events/out")

    basic = build_authorization_basic("example", "example")
    assert Headers(connector.additional_headers or {}).get_all("Authorization") == [
        basic
    ]
    response = Response(307, "Temporary Redirect", Headers({"Location": location}))
    assert connector.process_redirect(InvalidStatus(response)) == location
    headers = Headers(connector.additional_headers or {})
    assert headers.get_all("Authorization") == ([basic] if same_origin else [])


@pytest.mark.parametrize(
    "custom_headers",
    [
        {"Authorization": build_authorization_basic("example", "example")},
        {"authorization": "Bearer custom"},
        {"Cookie": "session=custom"},
    ],
    ids=["explicit-basic-matches-generated", "bearer", "cookie"],
)
def test_subscriber_uses_native_redirect_policy_for_custom_headers(
    custom_headers: dict[str, str],
):
    with temporary_settings(
        {
            PREFECT_API_AUTH_STRING: "example:example",
            PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers,
        }
    ):
        connector = subscriber_connect("ws://first.example.invalid/events/out")

    assert type(connector).process_redirect is connect.process_redirect


def test_event_publisher_uses_native_redirect_policy_for_basic_auth():
    with temporary_settings(
        {PREFECT_API_AUTH_STRING: "example:example", PREFECT_CLIENT_CUSTOM_HEADERS: {}}
    ):
        publisher = PrefectEventsClient(api_url="http://first.example.invalid/api")

    assert type(publisher._connect).process_redirect is connect.process_redirect


def test_create_ssl_context_for_websocket_ws_scheme():
    """Test SSL context creation returns None for ws:// URLs"""
    ssl_context = create_ssl_context_for_websocket("ws://example.com")
    assert ssl_context is None


def test_create_ssl_context_for_websocket_wss_insecure():
    """Test SSL context creation for insecure connections"""
    with temporary_settings({PREFECT_API_TLS_INSECURE_SKIP_VERIFY: True}):
        ssl_context = create_ssl_context_for_websocket("wss://example.com")
        assert ssl_context is not None
        assert not ssl_context.check_hostname
        assert ssl_context.verify_mode == ssl.CERT_NONE


def test_create_ssl_context_for_websocket_wss_secure():
    """Test SSL context creation for secure connections"""
    with temporary_settings({PREFECT_API_TLS_INSECURE_SKIP_VERIFY: False}):
        ssl_context = create_ssl_context_for_websocket("wss://example.com")
        assert ssl_context is not None
        assert ssl_context.check_hostname is True
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED


def test_websocket_connect_ssl_integration():
    """Test that websocket_connect integrates with SSL context creation"""
    with (
        temporary_settings({PREFECT_API_TLS_INSECURE_SKIP_VERIFY: True}),
        patch("prefect._internal.websockets.connect", wraps=connect) as mock_connect,
    ):
        connector = websocket_connect("wss://example.com")
        assert isinstance(connector, connect)
        # Verify SSL context is configured
        ssl_context = mock_connect.call_args.kwargs["ssl"]
        assert not ssl_context.check_hostname
        assert ssl_context.verify_mode == ssl.CERT_NONE


def test_websocket_connect_no_ssl_for_ws():
    """Test that websocket_connect doesn't add SSL for ws:// URLs"""
    with patch("prefect._internal.websockets.connect", wraps=connect) as mock_connect:
        connector = websocket_connect("ws://example.com")
    assert isinstance(connector, connect)
    # Verify SSL is not configured for ws:// URLs
    assert "ssl" not in mock_connect.call_args.kwargs


def test_websocket_connect_kwargs_preservation():
    """Test that additional kwargs are preserved"""
    additional_headers = {"Authorization": "Bearer token"}
    connector = websocket_connect(
        "wss://example.com", additional_headers=additional_headers
    )
    assert isinstance(connector, connect)
    # Verify headers are preserved
    assert connector.additional_headers == additional_headers


async def handshake_user_agent(**kwargs: Any) -> Optional[str]:
    """Connect to a local WebSocket server and return the handshake's User-Agent"""
    captured: list[Optional[str]] = []

    async def handler(websocket: ServerConnection) -> None:
        captured.append(websocket.request.headers.get("User-Agent"))
        await websocket.wait_closed()

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with websocket_connect(f"ws://127.0.0.1:{port}/", **kwargs) as websocket:
            pong = await websocket.ping()
            await pong

    return captured[0]


async def test_websocket_connect_sends_prefect_user_agent():
    """Test that the handshake carries Prefect's User-Agent so servers can parse
    the client version"""
    user_agent = await handshake_user_agent()
    assert user_agent == f"prefect/{prefect.__version__} (API {SERVER_API_VERSION})"


async def test_websocket_connect_user_agent_override():
    """Test that an explicitly provided user agent is preserved"""
    user_agent = await handshake_user_agent(user_agent_header="custom-agent")
    assert user_agent == "custom-agent"


def test_create_ssl_context_with_custom_cert_file():
    """Test SSL context creation with custom certificate file"""
    from prefect.settings import PREFECT_API_SSL_CERT_FILE

    with temporary_settings(
        {
            PREFECT_API_TLS_INSECURE_SKIP_VERIFY: False,
            PREFECT_API_SSL_CERT_FILE: "/custom/cert.pem",
        }
    ):
        with patch("ssl.create_default_context") as mock_ssl_context:
            create_ssl_context_for_websocket("wss://example.com")
            mock_ssl_context.assert_called_once_with(cafile="/custom/cert.pem")


def test_websocket_custom_headers():
    """Test that custom headers from settings are added to additional_headers"""
    custom_headers = {"X-Custom-Header": "test-value", "Authorization": "Bearer token"}

    with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers}):
        connector = websocket_connect("wss://example.com")
        assert isinstance(connector, connect)
        # Verify custom headers are added
        assert connector.additional_headers["X-Custom-Header"] == "test-value"
        assert connector.additional_headers["Authorization"] == "Bearer token"


def test_websocket_custom_headers_merge_with_existing():
    """Test that custom headers merge with existing additional_headers"""

    custom_headers = {"X-Custom-Header": "test-value"}
    existing_headers = {"X-Existing-Header": "existing-value"}

    with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers}):
        connector = websocket_connect(
            "wss://example.com", additional_headers=existing_headers
        )
        assert isinstance(connector, connect)
        # Verify both custom and existing headers are present
        assert connector.additional_headers["X-Custom-Header"] == "test-value"
        assert connector.additional_headers["X-Existing-Header"] == "existing-value"


def test_websocket_custom_headers_replace_existing_case_insensitively():
    with temporary_settings(
        {PREFECT_CLIENT_CUSTOM_HEADERS: {"authorization": "Bearer custom"}}
    ):
        connector = websocket_connect(
            "wss://example.com",
            additional_headers={"Authorization": "Basic generated"},
        )

    assert connector.additional_headers == {"authorization": "Bearer custom"}


def test_websocket_custom_headers_protected_headers_warning():
    """Test that protected headers generate warnings and are ignored"""

    custom_headers = {
        "User-Agent": "custom-agent",
        "Sec-WebSocket-Key": "custom-key",
        "X-Custom-Header": "test-value",
    }

    with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers}):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            connector = websocket_connect("wss://example.com")

            # Should have warnings for protected headers
            assert len(w) == 2
            assert "User-Agent" in str(w[0].message)
            assert "Sec-WebSocket-Key" in str(w[1].message)
            assert "protected WebSocket header" in str(w[0].message)

            # Verify only non-protected headers are in additional_headers
            assert connector.additional_headers["X-Custom-Header"] == "test-value"
            assert "User-Agent" not in connector.additional_headers
            assert "Sec-WebSocket-Key" not in connector.additional_headers


def test_websocket_custom_headers_empty_settings():
    """Test that empty custom headers don't cause issues"""

    with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: {}}):
        connector = websocket_connect("wss://example.com")
        assert isinstance(connector, connect)
        # Verify no additional headers when settings are empty (should be None or empty dict)
        assert (
            connector.additional_headers is None or connector.additional_headers == {}
        )


async def test_websocket_custom_headers_with_websocket_connect(hosted_api_server: str):
    """Test that custom headers work with the websocket_connect utility function"""

    custom_headers = {"X-Custom-Header": "test-value"}

    with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers}):
        connector = websocket_connect(
            events_in_socket_from_api_url(hosted_api_server),
            subprotocols=[Subprotocol("prefect")],
        )
        # Make sure we can connect to the websocket successfully with the custom headers
        # The /events/in endpoint requires the "prefect" subprotocol and auth handshake
        async with connector as websocket:
            pong = await websocket.ping()
            await pong

            # Send auth message (required by the server)
            await websocket.send(json.dumps({"type": "auth", "token": None}))
            auth_response = json.loads(await websocket.recv())
            assert auth_response["type"] == "auth_success"
            # If we get here, the connection worked with custom headers
