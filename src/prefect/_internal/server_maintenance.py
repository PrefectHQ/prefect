"""
Process-wide record of requests waiting out Prefect API maintenance.

When the API answers with a `Prefect-Maintenance: true` header, the HTTP clients
retry indefinitely, sleeping for the `Retry-After` they were given. Health checks
read this record so that a process deliberately waiting is not reported as stuck.
"""

import datetime
import threading

import prefect.types._datetime

_backoff_ends_at: datetime.datetime | None = None
_backoff_seconds = 0.0
_backoff_lock = threading.Lock()


def record_maintenance_backoff(retry_seconds: float) -> None:
    """
    Record that a request is sleeping for `retry_seconds` before retrying a
    maintenance response.
    """
    global _backoff_ends_at, _backoff_seconds
    starts_at = prefect.types._datetime.now("UTC")
    ends_at = starts_at + datetime.timedelta(seconds=retry_seconds)
    with _backoff_lock:
        # Concurrent requests each back off; the latest end wins.
        if _backoff_ends_at is None or ends_at > _backoff_ends_at:
            _backoff_seconds += max(
                0.0,
                (
                    ends_at - max(starts_at, _backoff_ends_at or starts_at)
                ).total_seconds(),
            )
            _backoff_ends_at = ends_at


def _maintenance_backoff_seconds() -> float:
    """Total maintenance backoff allowance, counting overlapping waits only once."""
    with _backoff_lock:
        return _backoff_seconds


def maintenance_backoff_ends_at() -> datetime.datetime | None:
    """
    When the latest maintenance back-off in this process ends, or `None` if no
    request has backed off for maintenance.
    """
    with _backoff_lock:
        return _backoff_ends_at


def polling_window_start(last_polled: datetime.datetime) -> datetime.datetime:
    """
    When the polling window of a process that last polled at `last_polled`
    starts: the later of `last_polled` and the end of the latest maintenance
    back-off, since a poll cannot complete while it waits out maintenance.
    """
    backoff_ends_at = maintenance_backoff_ends_at()
    if backoff_ends_at is not None and backoff_ends_at > last_polled:
        return backoff_ends_at
    return last_polled


def reset_maintenance_backoff() -> None:
    """Forget any recorded maintenance back-off (for tests)."""
    global _backoff_ends_at, _backoff_seconds
    with _backoff_lock:
        _backoff_ends_at = None
        _backoff_seconds = 0.0
