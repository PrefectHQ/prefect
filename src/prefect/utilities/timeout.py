from contextlib import contextmanager
from typing import Optional

from prefect._internal.concurrency.cancellation import (
    AsyncCancelScope,
    CancelledError,
    NullCancelScope,
    _create_sync_cancel_scope,
)


def fail_if_not_timeout_error(timeout_exc_type: type[Exception]) -> None:
    if not issubclass(timeout_exc_type, TimeoutError):
        raise ValueError(
            "The `timeout_exc_type` argument must be a subclass of `TimeoutError`."
        )


@contextmanager
def timeout_async(
    seconds: Optional[float] = None, timeout_exc_type: type[TimeoutError] = TimeoutError
):
    fail_if_not_timeout_error(timeout_exc_type)

    if seconds is None:
        yield
        return

    scope = AsyncCancelScope(timeout=seconds)
    try:
        with scope:
            yield
    except CancelledError:
        if not scope.cancelled():
            raise
        raise timeout_exc_type(f"Scope timed out after {seconds} second(s).")


@contextmanager
def timeout(
    seconds: Optional[float] = None, timeout_exc_type: type[TimeoutError] = TimeoutError
):
    fail_if_not_timeout_error(timeout_exc_type)

    if seconds is None:
        yield
        return

    scope = _create_sync_cancel_scope(timeout=seconds)
    if isinstance(scope, NullCancelScope):
        yield
        return

    try:
        with scope:
            yield
    except CancelledError:
        if not scope.cancelled():
            raise
        raise timeout_exc_type(f"Scope timed out after {seconds} second(s).")
