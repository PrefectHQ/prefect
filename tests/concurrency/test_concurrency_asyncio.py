from typing import Any
from unittest import mock
from uuid import UUID

import anyio
import pytest
from httpx2 import HTTPStatusError, Request, Response
from starlette import status

from prefect import flow, task
from prefect._internal.concurrency.cancellation import CancelledError
from prefect.client.orchestration import PrefectClient
from prefect.concurrency._asyncio import (
    aacquire_concurrency_slots,
    aacquire_concurrency_slots_with_lease,
    arelease_concurrency_slots_with_lease,
)
from prefect.concurrency.asyncio import (
    ConcurrencySlotAcquisitionError,
    concurrency,
    rate_limit,
)
from prefect.concurrency.context import ConcurrencyContext
from prefect.events.clients import AssertingEventsClient
from prefect.events.worker import EventsWorker
from prefect.server.schemas.core import ConcurrencyLimitV2

pytestmark = pytest.mark.clear_db


async def test_concurrency_orchestrates_api(concurrency_limit: ConcurrencyLimitV2):
    executed = False

    async def resource_heavy():
        nonlocal executed
        async with concurrency("test", occupy=1):
            executed = True

    assert not executed

    with mock.patch(
        "prefect.concurrency._asyncio.aacquire_concurrency_slots_with_lease",
        wraps=aacquire_concurrency_slots_with_lease,
    ) as acquire_spy:
        with mock.patch(
            "prefect.concurrency._asyncio.arelease_concurrency_slots_with_lease",
            wraps=arelease_concurrency_slots_with_lease,
        ) as release_spy:
            await resource_heavy()

            acquire_spy.assert_called_once_with(
                names=["test"],
                slots=1,
                timeout_seconds=None,
                max_retries=None,
                lease_duration=300,
                strict=False,
                holder=None,
                suppress_warnings=False,
            )

            lease_id = release_spy.call_args[1]["lease_id"]

            assert isinstance(lease_id, UUID)

    assert executed


async def test_concurrency_can_be_used_within_a_flow(
    concurrency_limit: ConcurrencyLimitV2,
):
    executed = False

    @task
    async def resource_heavy():
        nonlocal executed
        async with concurrency("test", occupy=1):
            executed = True

    @flow
    async def my_flow():
        await resource_heavy()

    assert not executed

    await my_flow()

    assert executed


async def test_concurrency_can_be_used_within_a_flow_strictly():
    @task
    async def resource_heavy():
        async with concurrency("santa-clause", occupy=1, strict=True):
            return

    @flow
    async def my_flow():
        await resource_heavy()

    state = await my_flow(return_state=True)
    assert state.is_failed()
    with pytest.raises(ConcurrencySlotAcquisitionError):
        await state.result()  # type: ignore[reportGeneralTypeIssues]


async def test_concurrency_emits_events(
    concurrency_limit: ConcurrencyLimitV2,
    other_concurrency_limit: ConcurrencyLimitV2,
    asserting_events_worker: EventsWorker,
    mock_should_emit_events,
    reset_worker_events,
):
    executed = False

    async def resource_heavy():
        nonlocal executed
        async with concurrency(["test", "other"], occupy=1):
            executed = True

    await resource_heavy()

    await asserting_events_worker.drain()  # type: ignore[reportGeneralTypeIssues]
    assert isinstance(asserting_events_worker._client, AssertingEventsClient)
    assert len(asserting_events_worker._client.events) == 4  # 2 acquire, 2 release

    # Check the events for the `test` concurrency_limit.
    for phase in ["acquired", "released"]:
        event = next(
            filter(
                lambda e: (
                    e.event == f"prefect.concurrency-limit.{phase}"
                    and e.resource.id
                    == f"prefect.concurrency-limit.{concurrency_limit.id}"
                ),
                asserting_events_worker._client.events,
            )
        )

        assert dict(event.resource) == {
            "prefect.resource.id": f"prefect.concurrency-limit.{concurrency_limit.id}",
            "prefect.resource.name": concurrency_limit.name,
            "slots-acquired": "1",
            "limit": str(concurrency_limit.limit),
        }

        # Since they were used together we expect that the `test` limit events
        # should also include the `other` limit as a related resource.

        assert len(event.related) == 1
        assert dict(event.related[0]) == {
            "prefect.resource.id": (
                f"prefect.concurrency-limit.{other_concurrency_limit.id}"
            ),
            "prefect.resource.role": "concurrency-limit",
        }

    # Check the events for the `other` concurrency_limit.
    for phase in ["acquired", "released"]:
        event = next(
            filter(
                lambda e: (
                    e.event == f"prefect.concurrency-limit.{phase}"
                    and e.resource.id
                    == f"prefect.concurrency-limit.{other_concurrency_limit.id}"
                ),
                asserting_events_worker._client.events,
            )
        )

        assert dict(event.resource) == {
            "prefect.resource.id": (
                f"prefect.concurrency-limit.{other_concurrency_limit.id}"
            ),
            "prefect.resource.name": other_concurrency_limit.name,
            "slots-acquired": "1",
            "limit": str(other_concurrency_limit.limit),
        }

        # Since they were used together we expect that the `other` limit events
        # should also include the `test` limit as a related resource.

        assert len(event.related) == 1
        assert dict(event.related[0]) == {
            "prefect.resource.id": f"prefect.concurrency-limit.{concurrency_limit.id}",
            "prefect.resource.role": "concurrency-limit",
        }


@pytest.fixture
def mock_increment_concurrency_slots(monkeypatch: pytest.MonkeyPatch):
    async def mocked_increment_concurrency_slots(*args: Any, **kwargs: Any):
        response = Response(
            status_code=status.HTTP_423_LOCKED,
            headers={"Retry-After": "0.01"},
        )
        raise HTTPStatusError(
            message="Locked",
            request=Request("GET", "http://test.com"),
            response=response,
        )

    monkeypatch.setattr(
        "prefect.client.orchestration.PrefectClient.increment_concurrency_slots_with_lease",
        mocked_increment_concurrency_slots,
    )


@pytest.mark.usefixtures("concurrency_limit", "mock_increment_concurrency_slots")
async def test_concurrency_respects_timeout():
    with pytest.raises(TimeoutError, match=".*timed out after 0.01 second(s)*"):
        async with concurrency("test", occupy=1, timeout_seconds=0.01):
            print("should not be executed")


@pytest.mark.usefixtures("mock_increment_concurrency_slots")
async def test_concurrency_respects_max_retries():
    with pytest.raises(ConcurrencySlotAcquisitionError):
        async with concurrency("test", occupy=1, max_retries=0, timeout_seconds=5):
            print("should not be executed")


async def test_rate_limit_orchestrates_api(
    concurrency_limit_with_decay: ConcurrencyLimitV2,
):
    executed = False

    async def resource_heavy():
        nonlocal executed
        await rate_limit("test", 1)
        executed = True

    assert not executed

    with mock.patch(
        "prefect.concurrency.asyncio.aacquire_concurrency_slots",
        wraps=aacquire_concurrency_slots,
    ) as acquire_spy:
        await resource_heavy()

        acquire_spy.assert_called_once_with(
            names=["test"],
            slots=1,
            mode="rate_limit",
            timeout_seconds=None,
            strict=False,
        )

    assert executed


async def test_rate_limit_can_be_used_within_a_flow(
    concurrency_limit_with_decay: ConcurrencyLimitV2,
):
    executed = False

    @task
    async def resource_heavy():
        nonlocal executed
        await rate_limit("test", occupy=1)
        executed = True

    @flow
    async def my_flow():
        await resource_heavy()

    assert not executed

    await my_flow()

    assert executed


async def test_rate_limit_can_be_used_within_a_flow_with_strict():
    @task
    async def resource_heavy():
        await rate_limit("easter-bunny", occupy=1, strict=True)
        return

    @flow
    async def my_flow():
        await resource_heavy()

    state = await my_flow(return_state=True)
    assert state.is_failed()
    with pytest.raises(ConcurrencySlotAcquisitionError):
        await state.result()  # type: ignore[reportGeneralTypeIssues]


async def test_rate_limit_emits_events(
    concurrency_limit_with_decay: ConcurrencyLimitV2,
    other_concurrency_limit_with_decay: ConcurrencyLimitV2,
    asserting_events_worker: EventsWorker,
    mock_should_emit_events,
    reset_worker_events,
):
    async def resource_heavy():
        await rate_limit(["test", "other"], occupy=1)

    await resource_heavy()

    await asserting_events_worker.drain()  # type: ignore[reportGeneralTypeIssues]
    assert isinstance(asserting_events_worker._client, AssertingEventsClient)
    assert len(asserting_events_worker._client.events) == 2

    # Check the event for the `test` concurrency_limit.
    event = next(
        filter(
            lambda e: (
                e.resource.id
                == f"prefect.concurrency-limit.{concurrency_limit_with_decay.id}"
            ),
            asserting_events_worker._client.events,
        )
    )

    assert event.event == "prefect.concurrency-limit.acquired"
    assert dict(event.resource) == {
        "prefect.resource.id": (
            f"prefect.concurrency-limit.{concurrency_limit_with_decay.id}"
        ),
        "prefect.resource.name": concurrency_limit_with_decay.name,
        "slots-acquired": "1",
        "limit": str(concurrency_limit_with_decay.limit),
    }

    # Since they were used together we expect that the `test` limit events
    # should also include the `other` limit as a related resource.

    assert len(event.related) == 1
    assert dict(event.related[0]) == {
        "prefect.resource.id": (
            f"prefect.concurrency-limit.{other_concurrency_limit_with_decay.id}"
        ),
        "prefect.resource.role": "concurrency-limit",
    }

    # Check the event for the `other` concurrency_limit.
    event = next(
        filter(
            lambda e: (
                e.resource.id
                == f"prefect.concurrency-limit.{other_concurrency_limit_with_decay.id}"
            ),
            asserting_events_worker._client.events,
        )
    )

    assert event.event == "prefect.concurrency-limit.acquired"
    assert dict(event.resource) == {
        "prefect.resource.id": (
            f"prefect.concurrency-limit.{other_concurrency_limit_with_decay.id}"
        ),
        "prefect.resource.name": other_concurrency_limit_with_decay.name,
        "slots-acquired": "1",
        "limit": str(other_concurrency_limit_with_decay.limit),
    }

    # Since they were used together we expect that the `other` limit events
    # should also include the `test` limit as a related resource.

    assert len(event.related) == 1
    assert dict(event.related[0]) == {
        "prefect.resource.id": (
            f"prefect.concurrency-limit.{concurrency_limit_with_decay.id}"
        ),
        "prefect.resource.role": "concurrency-limit",
    }


async def test_concurrency_releases_lease_without_renewal_when_limits_are_inactive(
    inactive_concurrency_limit: ConcurrencyLimitV2,
):
    """Inactive limits are not enforced, so the lease is handed back right away
    and no renewal thread is started for it.
    """
    executed = False

    with mock.patch(
        "prefect.concurrency._asyncio.arelease_concurrency_slots_with_lease",
        wraps=arelease_concurrency_slots_with_lease,
    ) as release_spy:
        with mock.patch(
            "prefect.concurrency._asyncio.amaintain_concurrency_lease",
        ) as renew_spy:
            async with concurrency(inactive_concurrency_limit.name, occupy=1):
                release_spy.assert_called_once()
                executed = True

            renew_spy.assert_not_called()
            release_spy.assert_called_once()

    assert executed


async def test_concurrency_proceeds_when_inactive_lease_release_fails(
    inactive_concurrency_limit: ConcurrencyLimitV2,
):
    executed = False

    with mock.patch(
        "prefect.concurrency._asyncio.arelease_concurrency_slots_with_lease",
        side_effect=RuntimeError("server unavailable"),
    ) as release_spy:
        async with concurrency(inactive_concurrency_limit.name, occupy=1):
            executed = True

    release_spy.assert_called_once()
    assert executed


async def test_concurrency_proceeds_when_inactive_lease_release_is_slow(
    inactive_concurrency_limit: ConcurrencyLimitV2,
):
    release_completed = False
    release_finished = False

    async def slow_release(*args: Any, **kwargs: Any) -> None:
        nonlocal release_completed, release_finished
        try:
            await anyio.sleep(1.5)
            release_completed = True
        finally:
            release_finished = True

    with ConcurrencyContext() as ctx:
        with mock.patch.object(
            PrefectClient,
            "release_concurrency_slots_with_lease",
            side_effect=slow_release,
        ) as release_spy:
            async with concurrency(inactive_concurrency_limit.name, strict=True):
                assert release_finished
                assert not release_completed
                assert len(ctx.cleanup_lease_ids) == 1

            release_spy.assert_called_once()


async def test_concurrency_propagates_cancellation_during_inactive_lease_release(
    inactive_concurrency_limit: ConcurrencyLimitV2,
):
    with ConcurrencyContext() as ctx:
        with mock.patch.object(
            PrefectClient,
            "release_concurrency_slots_with_lease",
            side_effect=CancelledError,
        ):
            with pytest.raises(CancelledError):
                async with concurrency(inactive_concurrency_limit.name, strict=True):
                    pytest.fail("Caller cancellation must prevent context entry")

        assert len(ctx.cleanup_lease_ids) == 1


async def test_concurrency_maintains_lease_when_any_limit_is_active(
    concurrency_limit: ConcurrencyLimitV2,
    inactive_concurrency_limit: ConcurrencyLimitV2,
):
    with mock.patch(
        "prefect.concurrency._asyncio.arelease_concurrency_slots_with_lease",
        wraps=arelease_concurrency_slots_with_lease,
    ) as release_spy:
        with mock.patch(
            "prefect.concurrency._asyncio.amaintain_concurrency_lease",
        ) as renew_spy:
            async with concurrency(
                [concurrency_limit.name, inactive_concurrency_limit.name], occupy=1
            ):
                release_spy.assert_not_called()

            renew_spy.assert_called_once()
            release_spy.assert_called_once()


@pytest.mark.parametrize("names", [[], None])
async def test_rate_limit_without_limit_names(names):
    executed = False

    async def resource_heavy():
        nonlocal executed
        await rate_limit(names=names, occupy=1)
        executed = True

    assert not executed

    with mock.patch(
        "prefect.concurrency.asyncio.aacquire_concurrency_slots",
        wraps=lambda *args, **kwargs: None,
    ) as acquire_spy:
        await resource_heavy()

        acquire_spy.assert_not_called()

    assert executed


async def test_concurrency_skips_release_and_renewal_when_no_limits_exist():
    """When no concurrency limits exist for the given names, the context manager
    should skip lease renewal and release to avoid unnecessary API calls.

    Regression test for https://github.com/PrefectHQ/prefect/issues/19367
    """
    executed = False

    async def resource_heavy():
        nonlocal executed
        async with concurrency("nonexistent-limit", occupy=1):
            executed = True

    assert not executed

    with mock.patch(
        "prefect.concurrency._asyncio.arelease_concurrency_slots_with_lease",
    ) as release_spy:
        with mock.patch(
            "prefect.concurrency._asyncio.amaintain_concurrency_lease",
        ) as renew_spy:
            await resource_heavy()

            release_spy.assert_not_called()
            renew_spy.assert_not_called()

    assert executed


@pytest.mark.parametrize("names", [[], None])
async def test_concurrency_without_limit_names(names):
    executed = False

    async def resource_heavy():
        nonlocal executed
        async with concurrency(names=names, occupy=1):
            executed = True

    assert not executed

    with mock.patch(
        "prefect.concurrency._asyncio.aacquire_concurrency_slots_with_lease",
        wraps=lambda *args, **kwargs: None,
    ) as acquire_spy:
        with mock.patch(
            "prefect.concurrency._asyncio.arelease_concurrency_slots_with_lease",
            wraps=lambda *args, **kwargs: None,
        ) as release_spy:
            await resource_heavy()

            acquire_spy.assert_not_called()
            release_spy.assert_not_called()

    assert executed


@pytest.mark.parametrize("payload_key", ["exception_detail", "detail"])
@pytest.mark.parametrize("endpoint", ["increment", "increment_with_lease"])
async def test_acquire_concurrency_slots_formats_server_validation_error(
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    payload_key: str,
):
    async def mocked_increment(*args: Any, **kwargs: Any) -> None:
        raise HTTPStatusError(
            "Unprocessable Content",
            request=Request("POST", "http://test.com"),
            response=Response(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                json={
                    payload_key: [
                        {
                            "loc": ["body", "slots"],
                            "msg": "Input should be greater than 0",
                            "type": "greater_than",
                        },
                        {
                            "loc": ["body", "lease_duration"],
                            "msg": "Input should be greater than or equal to 60",
                            "type": "greater_than_equal",
                        },
                    ]
                },
            ),
        )

    if endpoint == "increment":
        monkeypatch.setattr(
            "prefect.client.orchestration.PrefectClient.increment_concurrency_slots",
            mocked_increment,
        )
        call = aacquire_concurrency_slots(["test"], slots=0, max_retries=0)
    else:
        monkeypatch.setattr(
            "prefect.client.orchestration.PrefectClient.increment_concurrency_slots_with_lease",
            mocked_increment,
        )
        call = aacquire_concurrency_slots_with_lease(
            ["test"], slots=0, max_retries=0, lease_duration=30
        )

    with pytest.raises(ConcurrencySlotAcquisitionError) as exc_info:
        await call

    assert str(exc_info.value) == (
        "Unable to acquire concurrency slots on ['test']: 422 Unprocessable Content: "
        "slots: Input should be greater than 0; "
        "lease_duration: Input should be greater than or equal to 60"
    )
