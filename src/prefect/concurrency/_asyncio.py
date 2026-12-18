from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, AsyncGenerator, Literal, Optional
from uuid import UUID

import anyio
import httpx

from prefect.client.orchestration import get_client
from prefect.client.schemas.responses import (
    ConcurrencyLimitWithLeaseResponse,
    MinimalConcurrencyLimitResponse,
)
from prefect.concurrency._events import (
    emit_concurrency_acquisition_events,
    emit_concurrency_release_events,
)
from prefect.concurrency._leases import amaintain_concurrency_lease
from prefect.concurrency.context import ConcurrencyContext
from prefect.logging import get_logger
from prefect.logging.loggers import get_run_logger

from .services import (
    ConcurrencySlotAcquisitionService,
    ConcurrencySlotAcquisitionWithLeaseService,
    notify_concurrency_slot_released,
)

if TYPE_CHECKING:
    from prefect.client.schemas.objects import ConcurrencyLeaseHolder


class ConcurrencySlotAcquisitionError(Exception):
    """Raised when an unhandlable occurs while acquiring concurrency slots."""


class AcquireConcurrencySlotTimeoutError(TimeoutError):
    """Raised when acquiring a concurrency slot times out."""


logger: logging.Logger = get_logger("concurrency")


def _format_http_status_error(exc: httpx.HTTPStatusError) -> str:
    """Format an HTTP status error from the server into a compact string.

    Handles both Prefect API payloads (`exception_detail`) and raw FastAPI
    payloads (`detail`), extracting Pydantic-style validation errors and
    dropping the leading `body` location component.
    """
    status_code = exc.response.status_code
    reason = exc.response.reason_phrase
    status_text = f"{status_code} {reason}" if reason else str(status_code)

    try:
        body = exc.response.json()
    except Exception:
        body = None

    messages: list[str] = []
    if isinstance(body, dict):
        errors = body.get("exception_detail") or body.get("detail")
        if isinstance(errors, list):
            for error in errors:
                if not isinstance(error, dict):
                    continue
                msg = error.get("msg")
                if not isinstance(msg, str):
                    continue
                loc = error.get("loc")
                if isinstance(loc, (list, tuple)) and loc:
                    if loc[0] == "body":
                        loc = loc[1:]
                    field = ".".join(str(part) for part in loc)
                else:
                    field = ""
                if field:
                    messages.append(f"{field}: {msg}")
                else:
                    messages.append(msg)
        elif isinstance(errors, str):
            messages.append(errors)

    if messages:
        return f"{status_text}: {'; '.join(messages)}"
    return status_text


async def aacquire_concurrency_slots(
    names: list[str],
    slots: int,
    mode: Literal["concurrency", "rate_limit"] = "concurrency",
    timeout_seconds: Optional[float] = None,
    max_retries: Optional[int] = None,
    strict: bool = False,
) -> list[MinimalConcurrencyLimitResponse]:
    service = ConcurrencySlotAcquisitionService.instance(frozenset(names))
    future = service.send((slots, mode, timeout_seconds, max_retries))
    try:
        response = await asyncio.wrap_future(future)
    except TimeoutError as timeout:
        raise AcquireConcurrencySlotTimeoutError(
            f"Attempt to acquire concurrency slots timed out after {timeout_seconds} second(s)"
        ) from timeout
    except httpx.HTTPStatusError as exc:
        raise ConcurrencySlotAcquisitionError(
            f"Unable to acquire concurrency slots on {names!r}: "
            f"{_format_http_status_error(exc)}"
        ) from exc
    except Exception as exc:
        raise ConcurrencySlotAcquisitionError(
            f"Unable to acquire concurrency slots on {names!r}"
        ) from exc

    retval = _response_to_minimal_concurrency_limit_response(response)

    if not retval:
        if strict:
            raise ConcurrencySlotAcquisitionError(
                f"Concurrency limits {names!r} must be created before acquiring slots"
            )
        try:
            logger = get_run_logger()
        except Exception:
            pass
        else:
            logger.warning(
                f"Concurrency limits {names!r} do not exist - skipping acquisition."
            )

    return retval


async def aacquire_concurrency_slots_with_lease(
    names: list[str],
    slots: int,
    mode: Literal["concurrency", "rate_limit"] = "concurrency",
    timeout_seconds: Optional[float] = None,
    max_retries: Optional[int] = None,
    lease_duration: float = 300,
    strict: bool = False,
    holder: "Optional[ConcurrencyLeaseHolder]" = None,
    suppress_warnings: bool = False,
) -> ConcurrencyLimitWithLeaseResponse:
    service = ConcurrencySlotAcquisitionWithLeaseService.instance(frozenset(names))
    future = service.send(
        (slots, mode, timeout_seconds, max_retries, lease_duration, strict, holder)
    )
    try:
        response = await asyncio.wrap_future(future)
    except asyncio.CancelledError:
        _release_lease_when_granted(service, future)
        raise
    except TimeoutError as timeout:
        raise AcquireConcurrencySlotTimeoutError(
            f"Attempt to acquire concurrency slots timed out after {timeout_seconds} second(s)"
        ) from timeout
    except httpx.HTTPStatusError as exc:
        raise ConcurrencySlotAcquisitionError(
            f"Unable to acquire concurrency slots on {names!r}: "
            f"{_format_http_status_error(exc)}"
        ) from exc
    except Exception as exc:
        raise ConcurrencySlotAcquisitionError(
            f"Unable to acquire concurrency slots on {names!r}"
        ) from exc

    retval = ConcurrencyLimitWithLeaseResponse.model_validate(response.json())

    if not retval.limits:
        if strict:
            raise ConcurrencySlotAcquisitionError(
                f"Concurrency limits {names!r} must be created before acquiring slots"
            )
        else:
            try:
                # Use a run logger if available
                task_logger = get_run_logger()
            except Exception:
                task_logger = get_logger("concurrency")

            log_level = logging.DEBUG if suppress_warnings else logging.WARNING
            task_logger.log(
                log_level,
                f"Concurrency limits {names!r} do not exist - skipping acquisition.",
            )
    elif ctx := ConcurrencyContext.get():
        # Record the lease for cleanup the moment it is granted. In the sync
        # path this coroutine runs to completion on a separate event loop thread
        # that the caller's timeout/cancellation cannot reach, so a cancellation
        # firing in the calling thread the instant the lease is granted can no
        # longer lose the lease id and leak the slot. The normal release path
        # removes it again; anything left over is released idempotently when the
        # ConcurrencyContext exits.
        ctx.cleanup_lease_ids.append(retval.lease_id)
        ctx.cleanup_lease_names[retval.lease_id] = list(names)

    return retval


async def arelease_concurrency_slots(
    names: list[str], slots: int, occupancy_seconds: float
) -> list[MinimalConcurrencyLimitResponse]:
    async with get_client() as client:
        response = await client.release_concurrency_slots(
            names=names, slots=slots, occupancy_seconds=occupancy_seconds
        )
        notify_concurrency_slot_released(names)
        return _response_to_minimal_concurrency_limit_response(response)


async def arelease_concurrency_slots_with_lease(
    lease_id: UUID,
) -> None:
    async with get_client() as client:
        await client.release_concurrency_slots_with_lease(lease_id=lease_id)


def _discard_cleanup_lease(lease_id: UUID) -> None:
    """Drop a lease id recorded for cleanup once it has been released normally.

    Leases are recorded on the active `ConcurrencyContext` the moment they are
    acquired; this removes one after a successful release so the context does not
    re-release it on exit.
    """
    ctx = ConcurrencyContext.get()
    if ctx is not None:
        if lease_id in ctx.cleanup_lease_ids:
            ctx.cleanup_lease_ids.remove(lease_id)
        ctx.cleanup_lease_names.pop(lease_id, None)


async def _release_inactive_concurrency_lease(lease_id: UUID) -> None:
    """Attempt to release an empty lease with a one-second cleanup deadline."""
    try:
        with anyio.fail_after(1):
            await arelease_concurrency_slots_with_lease(lease_id=lease_id)
    except Exception:
        logger.debug(
            "Failed to release lease %s for inactive concurrency limits",
            lease_id,
            exc_info=True,
        )
    else:
        _discard_cleanup_lease(lease_id)


def _release_lease_when_granted(
    service: ConcurrencySlotAcquisitionWithLeaseService,
    future: "concurrent.futures.Future[httpx.Response]",
) -> None:
    """Release the lease for an acquisition whose caller has been cancelled.

    The acquisition may still be granted after the caller is gone, and the lease
    id never reaches the `ConcurrencyContext`, so the slots would stay occupied
    until the lease expires. The cancelled caller cannot do the release itself, so
    the service that acquired the slots is asked to release them.
    """

    def _release(completed: "concurrent.futures.Future[httpx.Response]") -> None:
        if completed.cancelled() or completed.exception() is not None:
            # Nothing was granted, so there is nothing to release.
            return

        service.release_orphaned_lease(completed.result())

    future.add_done_callback(_release)


def _response_to_minimal_concurrency_limit_response(
    response: httpx.Response,
) -> list[MinimalConcurrencyLimitResponse]:
    return [
        MinimalConcurrencyLimitResponse.model_validate(obj_) for obj_ in response.json()
    ]


@asynccontextmanager
async def concurrency(
    names: str | list[str],
    occupy: int = 1,
    timeout_seconds: Optional[float] = None,
    max_retries: Optional[int] = None,
    lease_duration: float = 300,
    strict: bool = False,
    holder: "Optional[ConcurrencyLeaseHolder]" = None,
    suppress_warnings: bool = False,
    raise_on_lease_renewal_failure: Optional[bool] = None,
) -> AsyncGenerator[None, None]:
    """
    Internal version of the `concurrency` context manager. The public version is located in `prefect.concurrency.asyncio`.

    Args:
        names: The names of the concurrency limits to acquire slots from.
        occupy: The number of slots to acquire and hold from each limit.
        timeout_seconds: The number of seconds to wait for the slots to be acquired before
            raising a `TimeoutError`. A timeout of `None` will wait indefinitely.
        max_retries: The maximum number of retries to acquire the concurrency slots.
        lease_duration: The duration of the lease for the acquired slots in seconds.
        strict: A boolean specifying whether to raise an error if the concurrency limit does not exist.
            Defaults to `False`.
        holder: A dictionary containing information about the holder of the concurrency slots.
            Typically includes 'type' and 'id' keys.
        raise_on_lease_renewal_failure: Controls whether to terminate execution when lease
            renewal fails. When `None` (default), follows the `strict` parameter for
            backward compatibility. Set to `False` to allow long-running tasks to continue
            even if a transient lease renewal error occurs. Set to `True` to terminate
            execution immediately on renewal failure.

    Raises:
        TimeoutError: If the slots are not acquired within the given timeout.
        ConcurrencySlotAcquisitionError: If the concurrency limit does not exist and `strict` is `True`.

    Example:
    A simple example of using the async `concurrency` context manager:
    ```python
    from prefect.concurrency.asyncio import concurrency

    async def resource_heavy():
        async with concurrency("test", occupy=1):
            print("Resource heavy task")

    async def main():
        await resource_heavy()
    ```
    """
    if not names:
        yield
        return

    names = names if isinstance(names, list) else [names]

    response = await aacquire_concurrency_slots_with_lease(
        names=names,
        slots=occupy,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
        lease_duration=lease_duration,
        strict=strict,
        holder=holder,
        suppress_warnings=suppress_warnings,
    )

    if not response.limits:
        yield
        return

    if not any(limit.active for limit in response.limits):
        await _release_inactive_concurrency_lease(response.lease_id)
        yield
        return

    emitted_events = emit_concurrency_acquisition_events(response.limits, occupy)

    try:
        async with amaintain_concurrency_lease(
            response.lease_id,
            lease_duration,
            raise_on_lease_renewal_failure=raise_on_lease_renewal_failure
            if raise_on_lease_renewal_failure is not None
            else strict,
            suppress_warnings=suppress_warnings,
        ):
            yield
    finally:
        try:
            await arelease_concurrency_slots_with_lease(
                lease_id=response.lease_id,
            )
        except anyio.get_cancelled_exc_class():
            # The task was cancelled before it could release the lease. Leave the
            # lease ID in the cleanup list (recorded at acquisition) so it is
            # released when the concurrency context is exited.
            pass
        else:
            _discard_cleanup_lease(response.lease_id)
            notify_concurrency_slot_released(names)

        emit_concurrency_release_events(response.limits, occupy, emitted_events)
