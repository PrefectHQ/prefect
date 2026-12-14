import asyncio
import concurrent.futures
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from threading import Lock
from typing import TYPE_CHECKING, Literal, Optional
from uuid import UUID, uuid4

import cachetools
import httpx2
from starlette import status
from typing_extensions import TypeAlias, Unpack

from prefect._internal.concurrency import logger
from prefect._internal.concurrency.services import FutureQueueService
from prefect.client.base import _parse_retry_after
from prefect.client.orchestration import get_client
from prefect.utilities.timeout import timeout_async

if TYPE_CHECKING:
    from prefect.client.orchestration import PrefectClient
    from prefect.client.schemas.objects import ConcurrencyLeaseHolder

# Shared cache for tags with no concurrency limits.
# When a set of tags is known to have no limits, we cache that result
# to avoid unnecessary API calls.
_no_limits_cache: cachetools.TTLCache[frozenset[str], bool] = cachetools.TTLCache(
    maxsize=1000, ttl=5.0
)
_cache_lock = Lock()

# Wait used when a 423 response has no usable `Retry-After` value.
_DEFAULT_RETRY_AFTER_SECONDS = 1.0

_Item: TypeAlias = tuple[
    int, Literal["concurrency", "rate_limit"], Optional[float], Optional[int]
]

_ItemWithLease: TypeAlias = tuple[
    int,
    Literal["concurrency", "rate_limit"],
    Optional[float],
    Optional[int],
    float,
    bool,
    Optional["ConcurrencyLeaseHolder"],
]


def _get_retry_after_seconds(response: httpx2.Response) -> float:
    """
    Return the number of seconds to wait before retrying a 423 response.

    Falls back to `_DEFAULT_RETRY_AFTER_SECONDS` if the `Retry-After` header is
    missing or cannot be parsed.
    """
    value = response.headers.get("Retry-After")
    seconds = _parse_retry_after(value) if value is not None else None
    return _DEFAULT_RETRY_AFTER_SECONDS if seconds is None else seconds


class ConcurrencySlotAcquisitionService(
    FutureQueueService[Unpack[_Item], httpx2.Response]
):
    def __init__(self, concurrency_limit_names: frozenset[str]):
        super().__init__(concurrency_limit_names)
        self._client: PrefectClient
        self.concurrency_limit_names: list[str] = sorted(list(concurrency_limit_names))

    @asynccontextmanager
    async def _lifespan(self) -> AsyncGenerator[None, None]:
        async with get_client() as client:
            self._client = client
            yield

    async def acquire(
        self,
        slots: int,
        mode: Literal["concurrency", "rate_limit"],
        timeout_seconds: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> httpx2.Response:
        with timeout_async(seconds=timeout_seconds):
            while True:
                try:
                    return await self._client.increment_concurrency_slots(
                        names=self.concurrency_limit_names,
                        slots=slots,
                        mode=mode,
                    )
                except httpx2.HTTPStatusError as exc:
                    if not exc.response.status_code == status.HTTP_423_LOCKED:
                        raise

                    if max_retries is not None and max_retries <= 0:
                        raise exc
                    retry_after = _get_retry_after_seconds(exc.response)
                    logger.debug(
                        f"Unable to acquire concurrency slot. Retrying in {retry_after} second(s)."
                    )
                    await asyncio.sleep(retry_after)
                    if max_retries is not None:
                        max_retries -= 1


class ConcurrencySlotAcquisitionWithLeaseService(
    FutureQueueService[Unpack[_ItemWithLease], httpx2.Response]
):
    """A service that acquires concurrency slots with leases.

    This service serializes acquisition attempts for a given set of limit names,
    preventing thundering herd issues when many tasks try to acquire slots simultaneously.
    Each unique set of limit names gets its own singleton service instance.

    Args:
        concurrency_limit_names: A frozenset of concurrency limit names to acquire slots from.
    """

    def __init__(self, concurrency_limit_names: frozenset[str]):
        super().__init__(concurrency_limit_names)
        self._client: PrefectClient
        self.concurrency_limit_names: list[str] = sorted(list(concurrency_limit_names))
        self._pending_releases: set[concurrent.futures.Future[None]] = set()

    @asynccontextmanager
    async def _lifespan(self) -> AsyncGenerator[None, None]:
        async with get_client() as client:
            self._client = client
            try:
                yield
            finally:
                # The client closes when this exits, so releases scheduled by
                # cancelled callers have to finish first or their slots leak.
                if self._pending_releases:
                    await asyncio.gather(
                        *(
                            asyncio.wrap_future(release)
                            for release in tuple(self._pending_releases)
                        ),
                        return_exceptions=True,
                    )

    async def acquire(
        self,
        slots: int,
        mode: Literal["concurrency", "rate_limit"],
        timeout_seconds: Optional[float] = None,
        max_retries: Optional[int] = None,
        lease_duration: float = 300,
        strict: bool = False,
        holder: Optional["ConcurrencyLeaseHolder"] = None,
    ) -> httpx2.Response:
        """Acquire concurrency slots with a lease, with retry logic for 423 responses.

        Args:
            slots: Number of slots to acquire
            mode: Either "concurrency" or "rate_limit"
            timeout_seconds: Optional timeout for the entire acquisition attempt
            max_retries: Maximum number of retries on 423 LOCKED responses
            lease_duration: Duration of the lease in seconds
            strict: Whether to raise errors for missing limits
            holder: Optional holder information for the lease

        Returns:
            HTTP response from the server

        Raises:
            httpx2.HTTPStatusError: If the server returns an error other than 423 LOCKED
            TimeoutError: If acquisition times out
        """
        use_cache = _should_use_cache(self.concurrency_limit_names, holder)
        cache_key = frozenset(self.concurrency_limit_names)

        with timeout_async(seconds=timeout_seconds):
            while True:
                try:
                    if use_cache:
                        with _cache_lock:
                            if _no_limits_cache.get(cache_key, False):
                                return _create_empty_limits_response()

                    response = (
                        await self._client.increment_concurrency_slots_with_lease(
                            names=self.concurrency_limit_names,
                            slots=slots,
                            mode=mode,
                            lease_duration=lease_duration,
                            holder=holder,
                        )
                    )

                    if use_cache:
                        try:
                            response_data = response.json()
                            if not response_data.get("limits"):
                                with _cache_lock:
                                    _no_limits_cache[cache_key] = True
                        except Exception:
                            pass

                    return response
                except httpx2.HTTPStatusError as exc:
                    if exc.response.status_code != status.HTTP_423_LOCKED:
                        raise

                    if max_retries is not None and max_retries <= 0:
                        raise exc

                    retry_after = _get_retry_after_seconds(exc.response)
                    logger.debug(
                        f"Unable to acquire concurrency slot with lease for {self.concurrency_limit_names}. Retrying in {retry_after} second(s)."
                    )
                    await asyncio.sleep(retry_after)
                    if max_retries is not None:
                        max_retries -= 1

    async def _discard(self, response: httpx2.Response) -> None:
        """Release a lease granted to a caller that was cancelled while waiting.

        Without this the slots stay occupied until the lease expires, because the
        caller never learns the lease id and so cannot record it for cleanup.
        """
        lease_id = self._lease_id_from_response(response)
        if lease_id is None:
            return

        try:
            await self._client.release_concurrency_slots_with_lease(lease_id=lease_id)
        except Exception:
            logger.warning(
                f"Failed to release concurrency lease {lease_id} for "
                f"{self.concurrency_limit_names} after the acquiring caller was cancelled",
                exc_info=True,
            )

    def release_orphaned_lease(
        self, response: httpx2.Response
    ) -> "concurrent.futures.Future[None]":
        """Release a lease that was delivered to a caller which is already gone.

        The release is scheduled on the service's own loop so it reuses the client
        that acquired the slots, keeping acquisition and cleanup on the same API, and
        is tracked so that draining the service waits for it.
        """
        with self._lock:
            loop = self._loop
            if self._stopped or loop is None or loop.is_closed():
                logger.warning(
                    f"Unable to release concurrency lease for {self.concurrency_limit_names} "
                    "after the acquiring caller was cancelled: the acquisition service is "
                    "no longer running. The slots remain occupied until the lease expires."
                )
                stopped: concurrent.futures.Future[None] = concurrent.futures.Future()
                stopped.set_result(None)
                return stopped

            # Registering under the lock `_stop` uses keeps the service from
            # finishing its lifespan, and closing its client, before this release.
            release = asyncio.run_coroutine_threadsafe(self._discard(response), loop)
            self._pending_releases.add(release)

        release.add_done_callback(self._pending_releases.discard)
        return release

    def _lease_id_from_response(self, response: httpx2.Response) -> Optional[UUID]:
        """Read the lease id out of a successful acquisition response.

        Returns `None` when no slots were acquired, and logs when the response is
        malformed, since that leaves a possibly active lease we cannot release.
        """
        try:
            data = response.json()
            if not data.get("limits"):
                return None
            return UUID(data["lease_id"])
        except Exception:
            logger.warning(
                f"Unable to read the lease id from the acquisition response for "
                f"{self.concurrency_limit_names}; if a lease was granted its slots "
                "remain occupied until it expires.",
                exc_info=True,
            )
            return None


def _should_use_cache(
    names: list[str], holder: Optional["ConcurrencyLeaseHolder"]
) -> bool:
    """Determine if caching should be used for this concurrency acquisition.

    Caching is only enabled for task-run tag-based concurrency checks to avoid
    unnecessary API calls when no limits exist for those tags. This specifically
    targets the task engine path that uses names like "tag:..." with a task_run holder.
    """
    if holder is None:
        return False
    if getattr(holder, "type", None) != "task_run":
        return False
    if not names:
        return False
    return all(name.startswith("tag:") for name in names)


def _create_empty_limits_response() -> httpx2.Response:
    """Create a synthetic httpx2.Response indicating no concurrency limits exist.

    This is used when we've cached that a set of tags has no limits,
    allowing us to skip the API call entirely.
    """
    response_data = {"lease_id": str(uuid4()), "limits": []}
    return httpx2.Response(
        status_code=200,
        content=json.dumps(response_data).encode(),
        headers={"content-type": "application/json"},
    )
