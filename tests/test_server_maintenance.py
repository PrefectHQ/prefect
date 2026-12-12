from datetime import UTC, datetime, timedelta

import pytest

import prefect.types._datetime
from prefect._internal.server_maintenance import (
    _maintenance_backoff_seconds,
    record_maintenance_backoff,
    reset_maintenance_backoff,
)


def test_backoff_allowance_counts_overlapping_and_separate_waits_once(
    monkeypatch: pytest.MonkeyPatch,
):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    for elapsed, retry_seconds, expected in (
        (0, 10, 10),
        (2, 3, 10),
        (8, 10, 18),
        (20, 4, 22),
    ):
        instant = start + timedelta(seconds=elapsed)
        monkeypatch.setattr(
            prefect.types._datetime, "now", lambda *_, instant=instant: instant
        )
        record_maintenance_backoff(retry_seconds)
        assert _maintenance_backoff_seconds() == expected

    reset_maintenance_backoff()
    assert _maintenance_backoff_seconds() == 0
