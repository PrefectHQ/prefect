import asyncio
import sys
import threading
import time
import uuid
from concurrent.futures import Future

import pytest

from prefect._internal.concurrency.cancellation import CancelledError
from prefect.futures import PrefectConcurrentFuture, wait
from prefect.utilities.timeout import timeout, timeout_async


class CustomTimeoutError(TimeoutError): ...


class OuterTimeoutError(TimeoutError): ...


class InnerTimeoutError(TimeoutError): ...


def test_timeout_raises_custom_error_type_sync():
    with pytest.raises(CustomTimeoutError):
        with timeout(seconds=0.1, timeout_exc_type=CustomTimeoutError):
            time.sleep(1)


async def test_timeout_raises_custom_error_type_async():
    with pytest.raises(CustomTimeoutError):
        with timeout_async(seconds=0.1, timeout_exc_type=CustomTimeoutError):
            await asyncio.sleep(1)


@pytest.mark.parametrize("timeout_context", [timeout, timeout_async])
def test_timeout_raises_if_non_timeout_exception_type_passed(timeout_context):
    with pytest.raises(ValueError, match="must be a subclass of `TimeoutError`"):
        with timeout_context(timeout_exc_type=Exception):
            pass


@pytest.mark.skipif(
    sys.platform == "win32", reason="sync cancellation is not supported on Windows"
)
@pytest.mark.timeout(method="thread")
def test_nested_timeout_preserves_outer_timeout_sync():
    with pytest.raises(OuterTimeoutError, match="0.1 second"):
        with timeout(seconds=0.1, timeout_exc_type=OuterTimeoutError):
            with timeout(seconds=10, timeout_exc_type=InnerTimeoutError):
                time.sleep(1)


@pytest.mark.skipif(
    sys.platform == "win32", reason="sync cancellation is not supported on Windows"
)
@pytest.mark.timeout(method="thread")
def test_nested_timeout_preserves_outer_timeout_in_worker_thread():
    caught: list[BaseException] = []

    def run_nested():
        try:
            with timeout(seconds=0.1, timeout_exc_type=OuterTimeoutError):
                with timeout(seconds=10, timeout_exc_type=InnerTimeoutError):
                    for _ in range(40):
                        time.sleep(0.05)
        except BaseException as exc:
            caught.append(exc)

    worker = threading.Thread(target=run_nested, daemon=True)
    worker.start()
    worker.join(timeout=10.0)

    assert not worker.is_alive()
    assert len(caught) == 1
    assert isinstance(caught[0], OuterTimeoutError)
    assert "0.1 second" in str(caught[0])


@pytest.mark.skipif(
    sys.platform == "win32", reason="sync cancellation is not supported on Windows"
)
@pytest.mark.timeout(method="thread")
def test_nested_timeout_preserves_inner_timeout_sync():
    with pytest.raises(InnerTimeoutError, match="0.1 second"):
        with timeout(seconds=10, timeout_exc_type=OuterTimeoutError):
            with timeout(seconds=0.1, timeout_exc_type=InnerTimeoutError):
                for _ in range(40):
                    time.sleep(0.05)


async def test_nested_timeout_preserves_outer_timeout_async():
    with pytest.raises(OuterTimeoutError, match="0.1 second"):
        with timeout_async(seconds=0.1, timeout_exc_type=OuterTimeoutError):
            with timeout_async(seconds=10, timeout_exc_type=InnerTimeoutError):
                await asyncio.sleep(1)


def test_timeout_does_not_convert_external_cancelled_error_sync():
    with pytest.raises(CancelledError):
        with timeout(seconds=10, timeout_exc_type=CustomTimeoutError):
            raise CancelledError("external cancellation")


async def test_timeout_async_does_not_convert_external_cancelled_error():
    with pytest.raises(CancelledError):
        with timeout_async(seconds=10, timeout_exc_type=CustomTimeoutError):
            raise CancelledError("external cancellation")


@pytest.mark.skipif(
    sys.platform == "win32", reason="sync cancellation is not supported on Windows"
)
@pytest.mark.timeout(method="thread")
def test_zero_timeout_in_worker_thread_converts_cancellation_to_timeout_error():
    errors: list[BaseException] = []

    def run_zero_timeouts():
        try:
            for _ in range(20):
                with pytest.raises(CustomTimeoutError):
                    with timeout(seconds=0, timeout_exc_type=CustomTimeoutError):
                        for _ in range(40):
                            time.sleep(0.05)

                pending_future: PrefectConcurrentFuture[object] = (
                    PrefectConcurrentFuture(uuid.uuid4(), Future())
                )
                done, not_done = wait([pending_future], timeout=0)
                assert done == set()
                assert not_done == {pending_future}
                assert pending_future._prefect_done_callbacks == []
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_zero_timeouts, daemon=True)
    worker.start()
    worker.join(timeout=10.0)

    assert not worker.is_alive()
    assert errors == []
