import base64
import ssl
from unittest.mock import patch

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.headers import build_authorization_basic

from prefect.client.schemas import TaskRun
from prefect.client.subscriptions import Subscription
from prefect.events.clients import PrefectEventsClient, PrefectEventSubscriber
from prefect.logging.clients import PrefectLogsSubscriber
from prefect.settings import (
    PREFECT_API_AUTH_STRING,
    PREFECT_API_TLS_INSECURE_SKIP_VERIFY,
    PREFECT_CLIENT_CUSTOM_HEADERS,
    PREFECT_CLOUD_API_URL,
    temporary_settings,
)

pytestmark = pytest.mark.clear_db


def test_subscription_uses_websocket_connect_with_ssl_for_wss():
    """Test that Subscription creates a connector with SSL context for wss:// URLs"""
    with patch("prefect._internal.websockets.connect", wraps=connect) as mock_connect:
        subscription = Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url="https://api.example.com",
        )

    # Verify the connection is configured
    assert subscription._connect is not None
    # Verify SSL context is configured for wss:// URL
    ssl_context = mock_connect.call_args.kwargs["ssl"]
    assert isinstance(ssl_context, ssl.SSLContext)
    assert ssl_context.check_hostname is True
    assert ssl_context.verify_mode == ssl.CERT_REQUIRED


def test_subscription_uses_websocket_connect_with_insecure_ssl():
    """Test that Subscription respects insecure SSL mode setting"""
    with (
        temporary_settings({PREFECT_API_TLS_INSECURE_SKIP_VERIFY: True}),
        patch("prefect._internal.websockets.connect", wraps=connect) as mock_connect,
    ):
        Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url="https://api.example.com",
        )

        # Verify SSL context is configured with insecure mode
        ssl_context = mock_connect.call_args.kwargs["ssl"]
        assert not ssl_context.check_hostname
        assert ssl_context.verify_mode == ssl.CERT_NONE


def test_subscription_no_ssl_for_http():
    """Test that Subscription doesn't add SSL for http:// URLs"""
    with patch("prefect._internal.websockets.connect", wraps=connect) as mock_connect:
        Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url="http://localhost:4200",
        )

    # Verify SSL is not configured for http:// URLs
    assert "ssl" not in mock_connect.call_args.kwargs


def test_subscription_uses_custom_headers_from_settings():
    """Test that Subscription respects custom headers from settings"""
    custom_headers = {"X-Custom-Header": "test-value", "Authorization": "Bearer token"}

    with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers}):
        subscription = Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url="https://api.example.com",
        )

        # Verify custom headers are added
        assert subscription._connect.additional_headers is not None
        assert (
            subscription._connect.additional_headers["X-Custom-Header"] == "test-value"
        )
        assert (
            subscription._connect.additional_headers["Authorization"] == "Bearer token"
        )


def test_subscription_sends_basic_auth_header():
    """The handshake carries the auth string as a basic auth header so that servers
    and proxies that authenticate the upgrade request accept the connection"""
    with temporary_settings({PREFECT_API_AUTH_STRING: "admin:pass"}):
        subscription = Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url="http://localhost:4200",
        )

    token = base64.b64encode(b"admin:pass").decode()
    assert subscription._connect.additional_headers == {
        "Authorization": f"Basic {token}"
    }


def test_subscription_omits_basic_auth_header_without_auth_string():
    with temporary_settings({PREFECT_API_AUTH_STRING: None}):
        subscription = Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url="http://localhost:4200",
        )

    assert not subscription._connect.additional_headers


@pytest.mark.parametrize(
    "api_url,expect_basic",
    [
        ("https://API.example.test:443/cloud/accounts/a/workspaces/b", False),
        ("https://api.example.test/cloud-local", True),
        ("https://other.example.test/cloud", True),
    ],
)
def test_subscriber_basic_auth_depends_on_destination(api_url: str, expect_basic: bool):
    with temporary_settings(
        {
            PREFECT_CLOUD_API_URL: "https://api.example.test/cloud/",
            PREFECT_API_AUTH_STRING: "test:password",
        }
    ):
        subscribers = (
            Subscription(
                TaskRun, "/task_runs/subscriptions/scheduled", [], base_url=api_url
            ),
            PrefectEventSubscriber(api_url=api_url),
            PrefectLogsSubscriber(api_url=api_url),
        )

    for subscriber in subscribers:
        headers = subscriber._connect.additional_headers or {}
        assert ("Authorization" in headers) is expect_basic


def test_subscription_custom_authorization_header_overrides_basic_auth_header():
    with temporary_settings(
        {
            PREFECT_API_AUTH_STRING: "admin:pass",
            PREFECT_CLIENT_CUSTOM_HEADERS: {"authorization": "Bearer token"},
        }
    ):
        subscription = Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url="http://localhost:4200",
        )

    assert subscription._connect.additional_headers == {"authorization": "Bearer token"}


async def test_tracing_header_on_self_hosted_websocket_upgrades():
    upgrades: dict[str, Headers] = {}

    async def record_upgrade(socket: ServerConnection) -> None:
        assert socket.request is not None
        upgrades[socket.request.path] = socket.request.headers
        await socket.wait_closed()

    async with serve(
        record_upgrade, "127.0.0.1", 0, subprotocols=["prefect"]
    ) as server:
        api_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/api"
        with temporary_settings(
            {
                PREFECT_API_AUTH_STRING: "example:example",
                PREFECT_CLIENT_CUSTOM_HEADERS: {"X-Trace": "trace"},
            }
        ):
            clients = (
                PrefectEventsClient(api_url),
                PrefectEventSubscriber(api_url),
                PrefectLogsSubscriber(api_url),
                Subscription(
                    TaskRun, "/task_runs/subscriptions/scheduled", [], base_url=api_url
                ),
            )
            for client in clients:
                async with client._connect:
                    pass

    assert {
        path: headers.get_all("Authorization") for path, headers in upgrades.items()
    } == {
        "/api/events/in": [build_authorization_basic("example", "example")],
        "/api/events/out": [],
        "/api/logs/out": [],
        "/api/task_runs/subscriptions/scheduled": [],
    }
    assert all(headers.get_all("X-Trace") == ["trace"] for headers in upgrades.values())


def test_subscription_empty_custom_headers_doesnt_break():
    """Test that empty custom headers don't cause issues"""
    with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: {}}):
        subscription = Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url="https://api.example.com",
        )

        # Should create successfully without errors
        assert subscription._connect is not None


def test_subscription_url_conversion_http_to_ws():
    """Test that Subscription properly converts HTTP URL to WebSocket URL"""
    subscription = Subscription(
        model=TaskRun,
        path="/api/task_runs/subscriptions/scheduled",
        keys=["test.task"],
        base_url="http://localhost:4200",
    )

    assert (
        subscription.subscription_url
        == "ws://localhost:4200/api/task_runs/subscriptions/scheduled"
    )


def test_subscription_url_conversion_https_to_wss():
    """Test that Subscription properly converts HTTPS URL to WSS URL"""
    subscription = Subscription(
        model=TaskRun,
        path="/api/task_runs/subscriptions/scheduled",
        keys=["test.task"],
        base_url="https://api.example.com",
    )

    assert (
        subscription.subscription_url
        == "wss://api.example.com/api/task_runs/subscriptions/scheduled"
    )


@pytest.mark.usefixtures("hosted_api_server")
async def test_subscription_integration_with_custom_headers(hosted_api_server: str):
    """Integration test verifying Subscription works with custom headers"""
    custom_headers = {"X-Test-Header": "integration-test"}

    with temporary_settings({PREFECT_CLIENT_CUSTOM_HEADERS: custom_headers}):
        subscription = Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url=hosted_api_server,
        )

        # Verify the subscription can be created with custom headers
        # The actual connection happens in _ensure_connected, which we're not testing here
        # but we verify the connector is properly configured
        assert subscription._connect is not None
        assert (
            subscription._connect.additional_headers["X-Test-Header"]
            == "integration-test"
        )


async def test_subscription_reconnects_after_server_disconnect():
    task_run = TaskRun(task_key="test.task", dynamic_key="0")
    connections = 0

    async def handler(websocket: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        await websocket.recv()  # auth
        await websocket.send('{"type":"auth_success"}')
        await websocket.recv()  # subscribe
        if connections == 1:
            await websocket.close(code=1011)
        else:
            await websocket.send(task_run.model_dump_json())
            await websocket.recv()  # ack

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        subscription = Subscription(
            model=TaskRun,
            path="/api/task_runs/subscriptions/scheduled",
            keys=["test.task"],
            base_url=f"http://127.0.0.1:{port}",
        )
        try:
            assert await anext(subscription) == task_run
            assert connections == 2
        finally:
            await subscription._connect.__aexit__(None, None, None)
