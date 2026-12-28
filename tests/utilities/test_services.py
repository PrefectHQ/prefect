import statistics
from typing import Generator
from unittest.mock import AsyncMock

import httpx2
import pytest

from prefect.settings import (
    PREFECT_CLIENT_METRICS_ENABLED,
    PREFECT_CLIENT_METRICS_PORT,
    temporary_settings,
)
from prefect.utilities.services import (
    ServiceErrorThresholdExceeded,
    critical_service_loop,
    is_transient_http_error,
    start_client_metrics_server,
    stop_client_metrics_server,
)


class UncapturedException(BaseException):
    pass


async def test_critical_service_loop_operates_normally():
    workload = AsyncMock(
        side_effect=[
            None,
            None,
            None,
            None,
            None,
            UncapturedException,
        ]
    )

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 0.0)

    assert workload.await_count == 6


async def test_critical_service_loop_does_not_capture_keyboard_interrupt():
    workload = AsyncMock(side_effect=KeyboardInterrupt)

    with pytest.raises(KeyboardInterrupt):
        await critical_service_loop(workload, 0.0)

    assert workload.await_count == 1


async def test_tolerates_single_intermittent_error():
    workload = AsyncMock(
        side_effect=[
            None,
            httpx2.ConnectError("woops"),
            None,
            None,
            None,
            UncapturedException,
        ]
    )

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 0.0)

    assert workload.await_count == 6


async def test_tolerates_two_consecutive_errors():
    workload = AsyncMock(
        side_effect=[
            None,
            httpx2.ConnectError("woops"),
            httpx2.TimeoutException("oofta"),
            None,
            None,
            UncapturedException,
        ]
    )

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 0.0)

    assert workload.await_count == 6


async def test_tolerates_majority_errors():
    workload = AsyncMock(
        side_effect=[
            httpx2.ConnectError("woops"),
            None,
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            None,
            UncapturedException,
        ]
    )

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 0.0)

    assert workload.await_count == 6


async def test_quits_after_3_consecutive_errors(capsys: pytest.CaptureFixture):
    workload = AsyncMock(
        side_effect=[
            None,
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            httpx2.ConnectError("woops"),
            None,
            None,
        ]
    )

    with pytest.raises(
        ServiceErrorThresholdExceeded, match="Service exceeded error threshold"
    ):
        await critical_service_loop(workload, 0.0, consecutive=3)

    assert workload.await_count == 4
    result = capsys.readouterr()
    assert "Failed the last 3 attempts" in result.out
    assert "Examples of recent errors" in result.out
    assert "httpx2.ConnectError: woops" in result.out
    assert "httpx2.TimeoutException: boo" in result.out


def test_is_transient_http_error():
    request = httpx2.Request("GET", "http://api.test/health")
    assert is_transient_http_error(httpx2.ConnectError("down"))
    assert is_transient_http_error(httpx2.TimeoutException("timed out"))
    assert is_transient_http_error(
        httpx2.HTTPStatusError(
            "unavailable",
            request=request,
            response=httpx2.Response(503, request=request),
        )
    )
    assert is_transient_http_error(
        httpx2.HTTPStatusError(
            "request timeout",
            request=request,
            response=httpx2.Response(408, request=request),
        )
    )
    assert is_transient_http_error(
        httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(429, request=request),
        )
    )
    assert is_transient_http_error(
        httpx2.HTTPStatusError(
            "internal error",
            request=request,
            response=httpx2.Response(500, request=request),
        )
    )
    assert not is_transient_http_error(
        httpx2.HTTPStatusError(
            "bad request",
            request=request,
            response=httpx2.Response(400, request=request),
        )
    )
    assert not is_transient_http_error(ValueError("not retryable"))


async def test_critical_service_loop_run_once_propagates_429():
    request = httpx2.Request("POST", "http://test/api")
    too_many_requests = httpx2.HTTPStatusError(
        "too many requests",
        request=request,
        response=httpx2.Response(429, request=request),
    )
    workload = AsyncMock(side_effect=too_many_requests)

    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        await critical_service_loop(workload, 0.0, run_once=True)

    assert exc_info.value.response.status_code == 429
    assert workload.await_count == 1


async def test_critical_service_loop_500_retry_after_keeps_interval_sleep(monkeypatch):
    request = httpx2.Request("POST", "http://test/api")
    server_error = httpx2.HTTPStatusError(
        "server error",
        request=request,
        response=httpx2.Response(500, headers={"Retry-After": "600"}, request=request),
    )
    workload = AsyncMock(side_effect=[server_error, server_error, server_error])
    sleeper = AsyncMock()
    monkeypatch.setattr("prefect.utilities.services.anyio.sleep", sleeper)

    with pytest.raises(ServiceErrorThresholdExceeded) as exc_info:
        await critical_service_loop(
            workload, interval=2.0, consecutive=3, backoff=1, jitter_range=None
        )

    assert exc_info.value.retry_after == 600.0
    assert [call.args[0] for call in sleeper.await_args_list] == [2.0, 2.0]


async def test_consistent_sleeps_between_loops(monkeypatch):
    workload = AsyncMock(
        side_effect=[
            None,
            None,
            None,
            None,
            None,
            UncapturedException,
        ]
    )
    sleeper = AsyncMock()

    monkeypatch.setattr("prefect.utilities.services.anyio.sleep", sleeper)

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 0.0)

    assert workload.await_count == 6

    sleep_times = [call.args[0] for call in sleeper.await_args_list]
    assert sleep_times == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    ]


async def test_jittered_sleeps_between_loops(monkeypatch):
    workload = AsyncMock(
        side_effect=[
            None,
            None,
            None,
            None,
            None,
            UncapturedException,
        ]
    )
    sleeper = AsyncMock()

    monkeypatch.setattr("prefect.utilities.services.anyio.sleep", sleeper)

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 42, jitter_range=0.3)

    assert workload.await_count == 6

    sleep_times = [call.args[0] for call in sleeper.await_args_list]
    assert statistics.variance(sleep_times) > 0
    assert min(sleep_times) > 42 * (1 - 0.3)
    assert max(sleep_times) < 42 * (1 + 0.3)


async def test_captures_all_http_500_errors():
    workload = AsyncMock(
        side_effect=[
            None,
            httpx2.HTTPStatusError(
                "foo", request=None, response=httpx2.Response(status_code=500)
            ),
            None,
            httpx2.HTTPStatusError(
                "foo", request=None, response=httpx2.Response(status_code=501)
            ),
            None,
            httpx2.HTTPStatusError(
                "foo", request=None, response=httpx2.Response(status_code=502)
            ),
            httpx2.HTTPStatusError(
                "foo", request=None, response=httpx2.Response(status_code=503)
            ),
            UncapturedException,
        ]
    )

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 0.0)

    assert workload.await_count == 8


async def test_does_not_capture_other_http_status_errors():
    workload = AsyncMock(
        side_effect=[
            None,
            httpx2.HTTPStatusError(
                "foo", request=None, response=httpx2.Response(status_code=403)
            ),
            None,
            UncapturedException,
        ]
    )

    with pytest.raises(httpx2.HTTPStatusError):
        await critical_service_loop(workload, 0.0)

    assert workload.await_count == 2


async def test_backoff_quits_after_6_consecutive_errors_twice(
    capsys: pytest.CaptureFixture,
):
    workload = AsyncMock(
        side_effect=[
            None,
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            httpx2.ConnectError("woops"),
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            httpx2.ConnectError("woops"),
            None,
        ]
    )

    with pytest.raises(RuntimeError, match="Service exceeded error threshold"):
        await critical_service_loop(workload, 0.0, consecutive=3, backoff=2)

    assert workload.await_count == 7
    result = capsys.readouterr()
    assert "Failed the last 3 attempts" in result.out
    assert "Examples of recent errors" in result.out
    assert "httpx2.ConnectError: woops" in result.out
    assert "httpx2.TimeoutException: boo" in result.out


async def test_backoff_does_not_exit_after_5_consecutive_errors(
    capsys: pytest.CaptureFixture,
):
    workload = AsyncMock(
        side_effect=[
            None,
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            httpx2.ConnectError("woops"),
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            None,
            UncapturedException,
        ]
    )

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 0.0, consecutive=3, backoff=2)

    assert workload.await_count == 8
    result = capsys.readouterr()
    assert "Failed the last 3 attempts" in result.out
    assert "Examples of recent errors" in result.out
    assert "httpx2.ConnectError: woops" in result.out
    assert "httpx2.TimeoutException: boo" in result.out


async def test_backoff_reset_on_success(
    capsys: pytest.CaptureFixture,
):
    workload = AsyncMock(
        side_effect=[
            None,
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            httpx2.ConnectError("woops"),
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            None,  # Reset on success so another 5 should run
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            httpx2.ConnectError("woops"),
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            None,
            UncapturedException,
        ]
    )

    with pytest.raises(UncapturedException):
        await critical_service_loop(workload, 0.0, consecutive=3, backoff=2)

    assert workload.await_count == 14
    result = capsys.readouterr()
    assert "Failed the last 3 attempts" in result.out
    assert "Examples of recent errors" in result.out
    assert "httpx2.ConnectError: woops" in result.out
    assert "httpx2.TimeoutException: boo" in result.out


async def test_backoff_increases_interval_on_each_consecutive_group(
    capsys: pytest.CaptureFixture, mock_anyio_sleep
):
    workload = AsyncMock(
        side_effect=[
            # 1s
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            # 2s
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            httpx2.TimeoutException("oofta"),
            # 4s
            httpx2.TimeoutException("boo"),
            httpx2.ConnectError("woops"),
            httpx2.TimeoutException("oofta"),
            # 8s
            httpx2.TimeoutException("boo"),
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            # 16s
            httpx2.ConnectError("woops"),
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            # 32s
            httpx2.ConnectError("woops"),
            # exit
            UncapturedException,
        ]
    )

    with mock_anyio_sleep.assert_sleeps_for(
        1 * 2 + 2 * 3 + 4 * 3 + 8 * 3 + 16 * 3 + 32
    ):
        with pytest.raises(UncapturedException):
            await critical_service_loop(workload, 1, consecutive=3, backoff=6)

    assert workload.await_count == 16


async def test_backoff_increases_interval_when_jittered(monkeypatch):
    workload = AsyncMock(
        side_effect=[httpx2.TimeoutException("boo")] * 15 + [UncapturedException]
    )
    sleeper = AsyncMock()

    monkeypatch.setattr("prefect.utilities.services.anyio.sleep", sleeper)

    with pytest.raises(UncapturedException):
        await critical_service_loop(
            workload, 1, consecutive=3, backoff=6, jitter_range=0.3
        )

    assert workload.await_count == 16

    # Jitter is drawn around the backed off interval, not around the base interval
    expected_intervals = [1] * 2 + [2] * 3 + [4] * 3 + [8] * 3 + [16] * 3 + [32]
    sleep_times = [call.args[0] for call in sleeper.await_args_list]
    assert len(sleep_times) == len(expected_intervals)
    for sleep_time, expected in zip(sleep_times, expected_intervals):
        assert expected * (1 - 0.3) < sleep_time < expected * (1 + 0.3)


async def test_sleeps_for_interval(capsys: pytest.CaptureFixture, mock_anyio_sleep):
    workload = AsyncMock(
        side_effect=[
            httpx2.TimeoutException("oofta"),
            httpx2.TimeoutException("boo"),
            None,
            UncapturedException,
        ]
    )

    with mock_anyio_sleep.assert_sleeps_for(1 * 3):
        with pytest.raises(UncapturedException):
            await critical_service_loop(workload, 1, consecutive=3)

    assert workload.await_count == 4


@pytest.fixture
def metrics_server_url(unused_tcp_port: int) -> Generator[str, None, None]:
    with temporary_settings(
        updates={
            PREFECT_CLIENT_METRICS_ENABLED: True,
            PREFECT_CLIENT_METRICS_PORT: unused_tcp_port,
        }
    ):
        stop_client_metrics_server()
        start_client_metrics_server()

        url = f"http://localhost:{unused_tcp_port}/metrics"

        while True:
            try:
                httpx2.get(url)
            except httpx2.ConnectError:
                pass
            else:
                break

        yield url

        stop_client_metrics_server()


def test_metrics_server(metrics_server_url: str):
    response = httpx2.get(metrics_server_url)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/plain")
    assert response.content.startswith(b"# HELP")


def test_stopping_metrics_server(metrics_server_url: str):
    response = httpx2.get(metrics_server_url)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/plain")
    assert response.content.startswith(b"# HELP")

    stop_client_metrics_server()

    with pytest.raises(httpx2.ConnectError):
        httpx2.get(metrics_server_url, timeout=0.1)


def test_starting_metrics_server_is_idempotent(metrics_server_url: str):
    response = httpx2.get(metrics_server_url)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/plain")
    assert response.content.startswith(b"# HELP")

    start_client_metrics_server()
    start_client_metrics_server()


def test_stopping_metrics_server_is_idempotent(metrics_server_url: str):
    response = httpx2.get(metrics_server_url)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/plain")
    assert response.content.startswith(b"# HELP")

    stop_client_metrics_server()
    stop_client_metrics_server()


async def test_stopping_and_starting_from_async(metrics_server_url: str):
    async with httpx2.AsyncClient() as client:
        response = await client.get(metrics_server_url)
        assert response.status_code == 200
        assert response.headers["Content-Type"].startswith("text/plain")
        assert response.content.startswith(b"# HELP")

        stop_client_metrics_server()

        with pytest.raises(httpx2.ConnectError):
            httpx2.get(metrics_server_url, timeout=0.1)

        start_client_metrics_server()

        response = await client.get(metrics_server_url)
        assert response.status_code == 200
        assert response.headers["Content-Type"].startswith("text/plain")
        assert response.content.startswith(b"# HELP")
