from starlette.types import Message
from starlette.websockets import WebSocket, WebSocketState

from prefect.server.utilities.subscriptions import (
    _close_reason_within_limit,
    still_connected,
)


def connected_websocket(message: Message) -> WebSocket:
    async def receive() -> Message:
        return message

    async def send(message: Message) -> None:
        raise AssertionError("still_connected should not send")

    websocket = WebSocket(
        {"type": "websocket", "path": "/", "headers": []}, receive, send
    )
    websocket.client_state = WebSocketState.CONNECTED
    return websocket


class TestStillConnected:
    async def test_false_after_disconnect_message(self):
        websocket = connected_websocket({"type": "websocket.disconnect", "code": 1001})

        assert not await still_connected(websocket)

    async def test_true_after_client_message(self):
        websocket = connected_websocket({"type": "websocket.receive", "text": "hi"})

        assert await still_connected(websocket)


class TestCloseReasonWithinLimit:
    def test_short_reason_is_unchanged(self):
        assert (
            _close_reason_within_limit("Invalid filter: bad") == "Invalid filter: bad"
        )

    def test_reason_of_exactly_123_bytes_is_unchanged(self):
        reason = "a" * 121 + "é"
        assert len(reason.encode()) == 123

        assert _close_reason_within_limit(reason) == reason

    def test_long_reason_keeps_its_first_123_bytes(self):
        reason = "Invalid filter: " + "x" * 200

        assert _close_reason_within_limit(reason) == reason[:123]

    def test_character_straddling_the_limit_is_dropped_whole(self):
        reason = "a" * 122 + "é" + "tail"

        assert _close_reason_within_limit(reason) == "a" * 122

    def test_multibyte_reason_stays_within_123_bytes(self):
        reason = "Invalid filter: " + "日本" * 100

        shortened = _close_reason_within_limit(reason)

        assert shortened == "Invalid filter: " + "日本" * 17 + "日"
        assert len(shortened.encode()) == 121
