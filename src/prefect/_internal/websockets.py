"""
Internal WebSocket proxy utilities for Prefect client connections.

This module provides shared WebSocket proxy connection logic and SSL configuration
to avoid duplication between events and logs clients.
"""

import base64
import ssl
import warnings
from functools import wraps
from typing import Any, Optional
from urllib.parse import urlparse

import certifi
import httpx2
from websockets import Subprotocol
from websockets.asyncio.client import connect
from websockets.datastructures import Headers
from websockets.uri import parse_uri

import prefect
from prefect.client.constants import SERVER_API_VERSION
from prefect.settings import get_current_settings


class _SubscriberBasicAuthConnect(connect):
    """Strip the generated subscriber Basic header on cross-origin redirects."""

    def process_redirect(self, exc: Exception) -> Exception | str:
        redirect = super().process_redirect(exc)
        if isinstance(redirect, str) and self.additional_headers:
            current = parse_uri(self.uri)
            target = parse_uri(redirect)
            if (current.secure, current.host, current.port) != (
                target.secure,
                target.host,
                target.port,
            ):
                headers = Headers(self.additional_headers)
                headers.pop("Authorization", None)
                self.additional_headers = headers
        return redirect


def create_ssl_context_for_websocket(uri: str) -> Optional[ssl.SSLContext]:
    """Create SSL context for WebSocket connections based on URI scheme."""
    u = urlparse(uri)

    if u.scheme != "wss":
        return None

    if get_current_settings().api.tls_insecure_skip_verify:
        # Create an unverified context for insecure connections
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    else:
        # Create a verified context with the certificate file
        cert_file = get_current_settings().api.ssl_cert_file
        if not cert_file:
            cert_file = certifi.where()
        return ssl.create_default_context(cafile=cert_file)


def basic_auth_token(auth_string: str) -> str:
    """Encode an auth string of the form 'user:password' for basic authentication"""
    return base64.b64encode(auth_string.encode("utf-8")).decode("utf-8")


def subscriber_connect(uri: str, *, cloud: bool = False) -> connect:
    """Use self-hosted Basic auth as a fallback for the subscriber upgrade."""
    settings = get_current_settings()
    kwargs = _websocket_connect_kwargs(uri, subprotocols=[Subprotocol("prefect")])
    if settings.api.auth_string and not cloud:
        destination = httpx2.URL(uri)
        cloud_api = httpx2.URL(settings.cloud.api_url)
        cloud_path = cloud_api.path.rstrip("/") + "/"
        is_cloud_api = destination.netloc == cloud_api.netloc and (
            destination.path.rstrip("/") + "/"
        ).startswith(cloud_path)
        # URL credentials or custom headers may authenticate the gateway separately.
        if not (is_cloud_api or destination.userinfo or settings.client.custom_headers):
            token = basic_auth_token(settings.api.auth_string.get_secret_value())
            kwargs["additional_headers"] = {"Authorization": f"Basic {token}"}
            return _SubscriberBasicAuthConnect(uri, **kwargs)

    return connect(uri, **kwargs)


@wraps(connect)
def websocket_connect(uri: str, **kwargs: Any) -> connect:
    """
    Create a WebSocket connection with proxy and SSL support.

    Proxy support is automatic via HTTP_PROXY/HTTPS_PROXY environment variables.
    The websockets library handles proxy detection and connection automatically.
    """
    return connect(uri, **_websocket_connect_kwargs(uri, **kwargs))


def _websocket_connect_kwargs(uri: str, **kwargs: Any) -> dict[str, Any]:
    """Apply shared TLS, user agent, and custom header settings."""
    # Configure SSL context for HTTPS connections
    ssl_context = create_ssl_context_for_websocket(uri)
    if ssl_context:
        kwargs.setdefault("ssl", ssl_context)

    # Identify ourselves to the server the same way the HTTP client does so that
    # the client version can be parsed from the handshake
    kwargs.setdefault(
        "user_agent_header",
        f"prefect/{prefect.__version__} (API {SERVER_API_VERSION})",
    )

    # Add custom headers from settings
    custom_headers = get_current_settings().client.custom_headers
    if custom_headers:
        # Get existing additional_headers or create new dict
        additional_headers = kwargs.get("additional_headers", {})
        if not isinstance(additional_headers, dict):
            additional_headers = {}

        for header_name, header_value in custom_headers.items():
            # Check for protected headers that shouldn't be overridden
            if header_name.lower() in {
                "user-agent",
                "sec-websocket-key",
                "sec-websocket-version",
                "sec-websocket-extensions",
                "sec-websocket-protocol",
                "connection",
                "upgrade",
                "host",
            }:
                warnings.warn(
                    f"Custom header '{header_name}' is ignored because it conflicts with "
                    f"a protected WebSocket header. Protected headers include: "
                    f"User-Agent, Sec-WebSocket-Key, Sec-WebSocket-Version, "
                    f"Sec-WebSocket-Extensions, Sec-WebSocket-Protocol, Connection, "
                    f"Upgrade, Host",
                    UserWarning,
                    stacklevel=2,
                )
            else:
                # Header names are case-insensitive, so replace any existing
                # header with the same name instead of sending both
                for existing_name in list(additional_headers):
                    if existing_name.lower() == header_name.lower():
                        del additional_headers[existing_name]
                additional_headers[header_name] = header_value

        kwargs["additional_headers"] = additional_headers

    return kwargs
