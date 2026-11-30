import asyncio
import hmac
from asyncio import IncompleteReadError as IOError
from logging import Logger
from typing import Optional

from fastapi import WebSocket
from starlette.status import WS_1002_PROTOCOL_ERROR, WS_1008_POLICY_VIOLATION
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed

from prefect.logging import get_logger
from prefect.settings import get_current_settings

NORMAL_DISCONNECT_EXCEPTIONS = (IOError, ConnectionClosed, WebSocketDisconnect)

logger: Logger = get_logger("prefect.server.utilities.subscriptions")

# RFC 6455 section 5.5: a close frame's payload is at most 125 bytes, two of
# which carry the status code.
_MAX_CLOSE_REASON_BYTES = 123


def _close_reason_within_limit(reason: str) -> str:  # pyright: ignore[reportUnusedFunction]
    """
    Shorten a WebSocket close reason to the longest prefix that fits in a close
    frame, at most 123 bytes of UTF-8, without splitting a character.

    Args:
        reason: the close reason to send to the client

    Returns:
        `reason` unchanged if it fits, otherwise its longest fitting prefix
    """
    encoded = reason.encode("utf-8")
    if len(encoded) <= _MAX_CLOSE_REASON_BYTES:
        return reason
    return encoded[:_MAX_CLOSE_REASON_BYTES].decode("utf-8", errors="ignore")


async def accept_prefect_socket(
    websocket: WebSocket,
    *,
    require_prefect_subprotocol: bool = False,
    authentication_failed_reason: str | None = None,
) -> Optional[WebSocket]:
    subprotocols = [
        subprotocol.strip()
        for header in websocket.headers.getlist("Sec-WebSocket-Protocol")
        for subprotocol in header.split(",")
    ]
    has_prefect_subprotocol = "prefect" in subprotocols

    auth_setting = (
        auth_setting_secret.get_secret_value()
        if (auth_setting_secret := get_current_settings().server.api.auth_string)
        else None
    )

    # If client doesn't send "prefect" subprotocol:
    # - Reject if auth is configured (security requirement)
    # - Accept in legacy mode if auth is not configured (backward compatibility)
    if not has_prefect_subprotocol:
        if auth_setting or require_prefect_subprotocol:
            reason = (
                "'prefect' subprotocol required"
                if require_prefect_subprotocol
                else "'prefect' subprotocol required when auth is configured"
            )
            logger.warning("WebSocket connection rejected: %s", reason)
            return await websocket.close(
                WS_1002_PROTOCOL_ERROR
                if not require_prefect_subprotocol
                else WS_1008_POLICY_VIOLATION,
                reason=authentication_failed_reason,
            )
        else:
            # Legacy mode: accept without auth handshake for old clients
            logger.debug(
                "Accepting WebSocket in legacy mode (no 'prefect' subprotocol)"
            )
            await websocket.accept()
            return websocket

    # New protocol: client sent "prefect" subprotocol, perform auth handshake
    await websocket.accept(subprotocol="prefect")

    try:
        # Websocket connections are authenticated via messages. The first
        # message is expected to be an auth message, and if any other type of
        # message is received then the connection will be closed.
        #
        # The protocol requires receiving an auth message for compatibility
        # with Prefect Cloud, even if server-side auth is not configured.
        message = await websocket.receive_json()
        logger.debug(
            f"PREFECT_SERVER_API_AUTH_STRING setting: {'*' * len(auth_setting) if auth_setting else 'Not set'}"
        )

        if message.get("type") != "auth":
            logger.warning(
                "WebSocket connection closed: Expected 'auth' message first."
            )
            return await websocket.close(
                WS_1008_POLICY_VIOLATION,
                reason=authentication_failed_reason or "Expected 'auth' message",
            )

        # Check authentication if PREFECT_SERVER_API_AUTH_STRING is set
        if auth_setting:
            received_token = message.get("token")
            logger.debug(
                f"Auth required. Received token: {'*' * len(received_token) if received_token else 'None'}"
            )
            if not received_token:
                logger.warning(
                    "WebSocket connection closed: Auth required but no token received."
                )
                return await websocket.close(
                    WS_1008_POLICY_VIOLATION,
                    reason=(
                        authentication_failed_reason
                        or "Auth required but no token provided"
                    ),
                )

            if not hmac.compare_digest(received_token, auth_setting):
                logger.warning("WebSocket connection closed: Invalid token.")
                return await websocket.close(
                    WS_1008_POLICY_VIOLATION,
                    reason=authentication_failed_reason or "Invalid token",
                )
            logger.debug("WebSocket token authentication successful.")
        else:
            logger.debug("No server auth string set, skipping token check.")

        await websocket.send_json({"type": "auth_success"})
        logger.debug("Sent auth_success to WebSocket.")
        return websocket

    except NORMAL_DISCONNECT_EXCEPTIONS:
        # it's fine if a client disconnects either normally or abnormally
        return None


async def still_connected(websocket: WebSocket) -> bool:
    """Checks that a client websocket still seems to be connected during a period where
    the server is expected to be sending messages."""
    try:
        message = await asyncio.wait_for(websocket.receive(), timeout=0.1)
        return message["type"] != "websocket.disconnect"
    except asyncio.TimeoutError:
        # The fact that we timed out rather than getting another kind of error
        # here means we're still connected to our client, so we can continue to send
        # events.
        return True
    except RuntimeError:
        # starlette raises this if we test a client that's disconnected
        return False
    except NORMAL_DISCONNECT_EXCEPTIONS:
        return False
