"""
Keep observer notifications flowing while the events stream comes and goes.

`ObservationDelivery` owns the transport lifecycle shared by the flow run
observers: it consumes the events stream while it is healthy, polls the current
state while it is not, and periodically tries to restore the stream. Observers
supply what to do with an event, how to check the current state, and how to
report that neither mechanism is working; interpreting flow run state remains
their responsibility.

Lifecycle state machine (`_DeliveryState` selects the active phase in `_run`;
`start`, `stop`, and `_supervise` own startup and terminal transitions):

    STARTING ---- setup succeeds -----------------------> STREAMING
        |                                                   |
        +--- setup fails ---> POLLING <--- consumer ends ----+
                                 |
                              retry due
                                 v
                            CONNECTING
                                 |
                           setup succeeds
                                 v
                            RECONCILING --- check succeeds -> STREAMING

Additional transitions and guards:

* STARTING -> RECONCILING when setup succeeds and the caller requested reconciliation.
* CONNECTING -> POLLING when setup fails and the poller is still running.
* RECONCILING -> RECONCILING when a state check fails: retain the consumer,
  wait with jittered backoff, then retry the check.
* RECONCILING -> POLLING when the consumer ends and polling has not failed, or
  when the consumer ends after entering from UNAVAILABLE and an API probe
  succeeds.
* POLLING or CONNECTING -> UNAVAILABLE when polling exhausts its transient error
  threshold without an established consumer. Reports unavailability once and
  retries with backoff until the events stream or API recovers.
* POLLING or CONNECTING -> FAILED when polling ends with a non-transient error
  without an established consumer. A completed successful setup wins over
  simultaneous poll failure.
* RECONCILING -> UNAVAILABLE when its consumer ends and polling exhausted its
  transient error threshold, or when entering from UNAVAILABLE and a follow-up
  API probe fails with a transient HTTP error.
* RECONCILING -> FAILED when its consumer ends and polling ended with a
  non-transient error, or when a follow-up API probe fails with a non-transient
  error.
* UNAVAILABLE -> RECONCILING when setup succeeds; UNAVAILABLE -> POLLING when
  setup fails and an API state check succeeds; UNAVAILABLE -> UNAVAILABLE when
  setup fails and the API check fails with a transient HTTP error;
  UNAVAILABLE -> FAILED on a non-transient check error.
* Any active phase -> STOPPING -> STOPPED on deliberate shutdown or cancelled
  entry. Cancel and await owned work, then close the connection.
* FAILED releases owned work before reporting unavailability (if not already
  reported). STOPPED does not report unavailability or schedule further work.

Phase ownership and invariants:

* STARTING owns bounded setup; callers resuming pending work can request reconciliation.
* POLLING owns the fallback poller and reconnect delay; CONNECTING keeps that
  same poller while owning a bounded setup attempt.
* UNAVAILABLE owns a reconnect delay, a bounded setup attempt, or an API probe,
  with no active poller or consumer.
* RECONCILING owns a live consumer and a state check or retry delay. The poller
  may be absent, running, or have exhausted its policy; a live consumer keeps
  delivery available in each case.
* RECONCILING -> STREAMING requires a successful current-state check and a
  running consumer, followed by cancelling and awaiting any live poller.
* STREAMING owns only the consumer. A quiet stream has no idle deadline.
* STOPPED and FAILED own no running tasks or open connection.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable, Coroutine
from enum import Enum, auto
from typing import Any, TypeVar

from prefect.events import Event
from prefect.events.clients import PrefectEventSubscriber
from prefect.utilities.services import (
    ServiceErrorThresholdExceeded,
    critical_service_loop,
    is_transient_http_error,
    retry_after_seconds,
)

T = TypeVar("T")

# Bound on opening the socket plus the application handshake (ping, auth, filter)
SETUP_TIMEOUT_SECONDS = 10.0
RECONNECT_BASE_DELAY_SECONDS = 1.0
RECONNECT_MAX_DELAY_SECONDS = 300.0
# A stream that stays up this long resets reconnect backoff; shorter-lived
# streams (e.g. a handshake followed by an immediate close) keep backing off.
STABLE_CONNECTION_SECONDS = 60.0


async def _sleep(delay: float) -> None:
    await asyncio.sleep(delay)


def _is_recoverable_polling_error(error: BaseException) -> bool:
    return isinstance(error, ServiceErrorThresholdExceeded) or is_transient_http_error(
        error
    )


def _polling_retry_after(error: BaseException) -> float | None:
    if isinstance(error, ServiceErrorThresholdExceeded):
        return error.retry_after
    return retry_after_seconds(error)


def reconnect_delay(attempt: int) -> float:
    """Jittered exponential backoff for reconnect attempt number `attempt`."""
    ceiling = min(
        RECONNECT_MAX_DELAY_SECONDS,
        RECONNECT_BASE_DELAY_SECONDS * 2 ** min(attempt, 32),
    )
    return random.uniform(ceiling / 2, ceiling)


class _DeliveryState(Enum):
    STOPPED = auto()
    STARTING = auto()
    STREAMING = auto()
    POLLING = auto()
    CONNECTING = auto()
    RECONCILING = auto()
    UNAVAILABLE = auto()
    STOPPING = auto()
    FAILED = auto()


class ObservationDelivery:
    """
    Deliver observations from the events stream, falling back to polling.

    Polling continues while a reconnect attempt is pending. Once a new stream is
    established and a current-state check succeeds, polling stops. If polling
    exhausts its transient retry policy while no stream is established,
    `on_unavailable` is called once and delivery keeps retrying with backoff
    until connectivity returns. Non-transient polling errors call
    `on_unavailable` and stop delivery.
    """

    def __init__(
        self,
        *,
        name: str,
        logger: logging.Logger,
        subscriber_factory: Callable[[], PrefectEventSubscriber],
        on_event: Callable[[Event], None],
        check_current_state: Callable[[], Coroutine[Any, Any, None]],
        on_unavailable: Callable[[BaseException], None],
        polling_interval: float,
    ) -> None:
        self._name = name
        self._logger = logger
        self._subscriber_factory = subscriber_factory
        self._subscriber: PrefectEventSubscriber | None = None
        self._on_event = on_event
        self._check_current_state = check_current_state
        self._on_unavailable = on_unavailable
        self._polling_interval = polling_interval
        self._state = _DeliveryState.STOPPED
        self._connected = False
        self._unavailability_reported = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._supervisor: asyncio.Task[None] | None = None

    @property
    def is_failed(self) -> bool:
        return self._state is _DeliveryState.FAILED

    async def start(self, *, reconcile: bool = False) -> None:
        """Connect and begin delivery, optionally checking state after setup."""
        assert self._state is _DeliveryState.STOPPED
        self._state = _DeliveryState.STARTING
        self._unavailability_reported = False
        consumer: asyncio.Task[None] | None = None
        error = await self._connect()
        if error is None:
            consumer = self._spawn(self._consume())
            self._state = (
                _DeliveryState.RECONCILING if reconcile else _DeliveryState.STREAMING
            )
        else:
            self._state = _DeliveryState.POLLING
            self._logger.warning(
                "%s failed to connect to the events stream. Falling back to"
                " polling until it reconnects. Reason: %s",
                self._name,
                error,
            )
        self._supervisor = asyncio.create_task(self._supervise(consumer))

    async def stop(self) -> None:
        """Stop delivery, awaiting owned work and closing the connection."""
        self._state = _DeliveryState.STOPPING
        if self._supervisor is not None:
            self._supervisor.cancel()
            await asyncio.wait([self._supervisor])
        await self._shutdown_owned_work()
        self._state = _DeliveryState.STOPPED

    def _spawn(self, coroutine: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _shutdown_owned_work(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)
        await self._disconnect()

    async def _supervise(self, consumer: asyncio.Task[None] | None) -> None:
        try:
            error = await self._run(consumer)
        except Exception as exc:
            self._logger.exception("%s event delivery failed unexpectedly.", self._name)
            error = exc
        finally:
            await self._shutdown_owned_work()
        self._state = _DeliveryState.FAILED
        if not self._unavailability_reported:
            self._unavailability_reported = True
            self._on_unavailable(error)
        else:
            self._logger.error(
                "%s event delivery failed permanently.", self._name, exc_info=error
            )

    def _enter_unavailable(self, error: BaseException) -> None:
        self._state = _DeliveryState.UNAVAILABLE
        if not self._unavailability_reported:
            self._unavailability_reported = True
            self._on_unavailable(error)

    async def _probe_api(self) -> BaseException | None:
        """Check whether the REST API has recovered from an outage."""
        try:
            await self._spawn(self._check_current_state())
        except Exception as probe_error:
            return probe_error
        return None

    async def _run(self, consumer: asyncio.Task[None] | None) -> BaseException:
        """Advance delivery states until a non-recoverable error occurs."""
        loop = asyncio.get_running_loop()
        failed_attempts = 0
        failed_checks = 0
        last_api_error: BaseException | None = None
        next_api_probe_at = 0.0
        poller: asyncio.Task[None] | None = None
        had_poller = False
        poller_error: BaseException | None = None
        poller_retry_after_recorded = False
        probe: asyncio.Task[BaseException | None] | None = None
        probe_predates_connection = False
        unavailable_delay: asyncio.Task[None] | None = None

        def record_api_retry_after(error: BaseException) -> float | None:
            nonlocal last_api_error, next_api_probe_at
            if (retry_after := _polling_retry_after(error)) is not None:
                deadline = loop.time() + retry_after
                if deadline > next_api_probe_at:
                    next_api_probe_at = deadline
                    last_api_error = error
                return retry_after
            return None

        def record_poller_retry_after(task: asyncio.Task[None]) -> None:
            nonlocal poller_retry_after_recorded
            if task is not poller or poller_retry_after_recorded or task.cancelled():
                return
            poller_retry_after_recorded = True
            error = _polling_error(task)
            if _is_recoverable_polling_error(error):
                record_api_retry_after(error)

        def consume_done_poller() -> BaseException | None:
            nonlocal poller, poller_error, poller_retry_after_recorded
            if poller is None or not poller.done():
                return None
            record_poller_retry_after(poller)
            error = _polling_error(poller)
            poller = None
            poller_error = error
            poller_retry_after_recorded = False
            return error

        async def stop_poller() -> None:
            nonlocal poller, poller_retry_after_recorded
            if poller is None:
                return
            if poller.done():
                consume_done_poller()
                return
            poller.cancel()
            await asyncio.wait([poller])
            record_poller_retry_after(poller)
            poller = None
            poller_retry_after_recorded = False

        while True:
            match self._state:
                case _DeliveryState.STREAMING:
                    assert consumer is not None
                    connected_at = loop.time()
                    await asyncio.wait([consumer])
                    self._log_stream_end(consumer)
                    await self._disconnect()
                    if loop.time() - connected_at >= STABLE_CONNECTION_SECONDS:
                        failed_attempts = 0
                    consumer = None
                    if loop.time() < next_api_probe_at:
                        self._enter_unavailable(
                            last_api_error or RuntimeError("REST API is rate-limited.")
                        )
                        continue
                    self._state = _DeliveryState.POLLING

                case _DeliveryState.POLLING:
                    if poller is None:
                        poller = self._spawn(
                            critical_service_loop(
                                workload=self._check_current_state,
                                interval=self._polling_interval,
                                jitter_range=0.3,
                            )
                        )
                        poller_retry_after_recorded = False
                        poller.add_done_callback(record_poller_retry_after)
                        had_poller = True
                        poller_error = None
                    delay = self._spawn(_sleep(reconnect_delay(failed_attempts)))
                    failed_attempts += 1
                    await asyncio.wait(
                        [delay, poller], return_when=asyncio.FIRST_COMPLETED
                    )
                    if poller.done():
                        delay.cancel()
                        await asyncio.wait([delay])
                        error = consume_done_poller()
                        assert error is not None
                        had_poller = False
                        poller_error = None
                        if _is_recoverable_polling_error(error):
                            self._enter_unavailable(error)
                            continue
                        return error
                    self._state = _DeliveryState.CONNECTING

                case _DeliveryState.CONNECTING:
                    assert poller is not None
                    setup = self._spawn(self._connect())
                    await asyncio.wait(
                        [setup, poller], return_when=asyncio.FIRST_COMPLETED
                    )
                    if not setup.done():
                        # A pending connection is not working monitoring.
                        setup.cancel()
                        await asyncio.wait([setup])
                        await self._disconnect()
                        error = consume_done_poller()
                        assert error is not None
                        had_poller = False
                        poller_error = None
                        if _is_recoverable_polling_error(error):
                            self._enter_unavailable(error)
                            continue
                        return error
                    if (error := setup.result()) is not None:
                        self._logger.debug(
                            "%s failed to reconnect to the events stream: %r",
                            self._name,
                            error,
                        )
                        if poller.done():
                            poll_error = consume_done_poller()
                            assert poll_error is not None
                            had_poller = False
                            poller_error = None
                            if _is_recoverable_polling_error(poll_error):
                                self._enter_unavailable(poll_error)
                                continue
                            return poll_error
                        self._state = _DeliveryState.POLLING
                    else:
                        consumer = self._spawn(self._consume())
                        failed_checks = 0
                        self._state = _DeliveryState.RECONCILING

                case _DeliveryState.RECONCILING:
                    assert consumer is not None
                    consume_done_poller()
                    if probe is not None:
                        # Keep any in-flight REST recovery probe alive across
                        # websocket reconnects and disconnects so flapping
                        # sockets cannot starve REST recovery or bypass an
                        # in-flight Retry-After wait.
                        await asyncio.wait(
                            [consumer, probe], return_when=asyncio.FIRST_COMPLETED
                        )
                        if probe.done():
                            probe_error = probe.result()
                            probe = None
                            was_pre_connect = probe_predates_connection
                            probe_predates_connection = False
                            if probe_error is None:
                                if loop.time() >= next_api_probe_at:
                                    last_api_error = None
                                if not consumer.done():
                                    if was_pre_connect:
                                        # The probe started before this websocket
                                        # subscribed; run one fresh check while
                                        # connected so no events are missed in the
                                        # gap. Keep unavailability reported until
                                        # reconciliation completes so a disconnect
                                        # does not bypass recovery or Retry-After.
                                        continue
                                    self._unavailability_reported = False
                                    await stop_poller()
                                    poller_error = None
                                    if had_poller:
                                        self._logger.info(
                                            "%s reconnected to the events stream and"
                                            " stopped polling.",
                                            self._name,
                                        )
                                    else:
                                        self._logger.info(
                                            "%s reconnected to the events stream.",
                                            self._name,
                                        )
                                    had_poller = False
                                    self._state = _DeliveryState.STREAMING
                                    continue
                                # Consumer closed simultaneously, but probe succeeded:
                                # clear unavailability and preserve any poller
                                # Retry-After deadline before disconnect handling.
                                self._unavailability_reported = False
                                consume_done_poller()
                                poller_error = None
                            else:
                                # Keep the functioning stream while HTTP checks recover.
                                last_api_error = probe_error
                                if record_api_retry_after(probe_error) is not None:
                                    await stop_poller()
                                else:
                                    consume_done_poller()
                                if not consumer.done():
                                    self._logger.debug(
                                        "%s reconnected to the events stream, but could"
                                        " not check the current state: %r",
                                        self._name,
                                        probe_error,
                                    )
                                    retry_delay = max(
                                        reconnect_delay(failed_checks),
                                        max(0.0, next_api_probe_at - loop.time()),
                                    )
                                    retry = self._spawn(_sleep(retry_delay))
                                    failed_checks += 1
                                    await asyncio.wait(
                                        [consumer, retry],
                                        return_when=asyncio.FIRST_COMPLETED,
                                    )
                                    if not consumer.done():
                                        continue
                                    retry.cancel()
                                    await asyncio.wait([retry])
                    elif loop.time() < next_api_probe_at:
                        wait_for_api = self._spawn(
                            _sleep(next_api_probe_at - loop.time())
                        )
                        await asyncio.wait(
                            [consumer, wait_for_api],
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not consumer.done():
                            continue
                        wait_for_api.cancel()
                        await asyncio.wait([wait_for_api])
                    elif self._unavailability_reported:
                        probe = self._spawn(self._probe_api())
                        probe_predates_connection = False
                        continue
                    else:
                        reconcile = self._spawn(self._check_current_state())
                        await asyncio.wait(
                            [consumer, reconcile], return_when=asyncio.FIRST_COMPLETED
                        )
                        if reconcile.done():
                            if (error := reconcile.exception()) is None:
                                if loop.time() >= next_api_probe_at:
                                    last_api_error = None
                                self._unavailability_reported = False
                                if not consumer.done():
                                    await stop_poller()
                                    poller_error = None
                                    if had_poller:
                                        self._logger.info(
                                            "%s reconnected to the events stream and"
                                            " stopped polling.",
                                            self._name,
                                        )
                                    else:
                                        self._logger.info(
                                            "%s reconnected to the events stream.",
                                            self._name,
                                        )
                                    had_poller = False
                                    self._state = _DeliveryState.STREAMING
                                    continue
                                consume_done_poller()
                                poller_error = None
                            else:
                                # Keep the functioning stream while HTTP checks recover.
                                last_api_error = error
                                if record_api_retry_after(error) is not None:
                                    await stop_poller()
                                else:
                                    consume_done_poller()
                                if not consumer.done():
                                    self._logger.debug(
                                        "%s reconnected to the events stream, but could"
                                        " not check the current state: %r",
                                        self._name,
                                        error,
                                    )
                                    retry_delay = max(
                                        reconnect_delay(failed_checks),
                                        max(0.0, next_api_probe_at - loop.time()),
                                    )
                                    retry = self._spawn(_sleep(retry_delay))
                                    failed_checks += 1
                                    await asyncio.wait(
                                        [consumer, retry],
                                        return_when=asyncio.FIRST_COMPLETED,
                                    )
                                    if not consumer.done():
                                        continue
                                    retry.cancel()
                                    await asyncio.wait([retry])
                        else:
                            reconcile.cancel()
                            await asyncio.wait([reconcile])

                    self._logger.debug(
                        "%s reconnected to the events stream, but it ended before"
                        " polling stopped: %s",
                        self._name,
                        consumer.exception() or "the stream closed",
                    )
                    await self._disconnect()
                    consumer = None
                    consume_done_poller()
                    if poller_error is not None:
                        error = poller_error
                        poller_error = None
                        had_poller = False
                        if _is_recoverable_polling_error(error):
                            if self._unavailability_reported:
                                self._state = _DeliveryState.UNAVAILABLE
                            else:
                                self._enter_unavailable(error)
                            continue
                        return error
                    if self._unavailability_reported or loop.time() < next_api_probe_at:
                        await stop_poller()
                        poller_error = None
                        had_poller = False
                        if probe is None and loop.time() >= next_api_probe_at:
                            probe = self._spawn(self._probe_api())
                        if self._unavailability_reported:
                            self._state = _DeliveryState.UNAVAILABLE
                        else:
                            self._enter_unavailable(
                                last_api_error
                                or RuntimeError("REST API is rate-limited.")
                            )
                        continue
                    self._state = _DeliveryState.POLLING

                case _DeliveryState.UNAVAILABLE:
                    if unavailable_delay is None:
                        unavailable_delay = self._spawn(
                            _sleep(reconnect_delay(failed_attempts))
                        )
                    wait_for: list[asyncio.Task[Any]] = [unavailable_delay]
                    if probe is not None:
                        wait_for.append(probe)
                    await asyncio.wait(wait_for, return_when=asyncio.FIRST_COMPLETED)
                    if probe is not None and probe.done():
                        probe_error = probe.result()
                        probe = None
                        if probe_error is None:
                            unavailable_delay.cancel()
                            await asyncio.wait([unavailable_delay])
                            unavailable_delay = None
                            next_api_probe_at = 0.0
                            self._unavailability_reported = False
                            self._logger.info(
                                "%s API recovered; resuming polling until the events"
                                " stream reconnects.",
                                self._name,
                            )
                            self._state = _DeliveryState.POLLING
                            continue
                        if is_transient_http_error(probe_error):
                            record_api_retry_after(probe_error)
                            self._logger.debug(
                                "%s API probe failed while unavailable: %r",
                                self._name,
                                probe_error,
                            )
                            continue
                        unavailable_delay.cancel()
                        await asyncio.wait([unavailable_delay])
                        unavailable_delay = None
                        return probe_error

                    unavailable_delay = None
                    failed_attempts += 1
                    setup = self._spawn(self._connect())
                    while not setup.done():
                        connect_wait: list[asyncio.Task[Any]] = [setup]
                        if probe is not None:
                            connect_wait.append(probe)
                        await asyncio.wait(
                            connect_wait, return_when=asyncio.FIRST_COMPLETED
                        )
                        if not setup.done():
                            assert probe is not None
                            probe_error = probe.result()
                            probe = None
                            if probe_error is None:
                                setup.cancel()
                                await asyncio.wait([setup])
                                await self._disconnect()
                                next_api_probe_at = 0.0
                                self._unavailability_reported = False
                                self._logger.info(
                                    "%s API recovered; resuming polling until the"
                                    " events stream reconnects.",
                                    self._name,
                                )
                                self._state = _DeliveryState.POLLING
                                break
                            if is_transient_http_error(probe_error):
                                record_api_retry_after(probe_error)
                                self._logger.debug(
                                    "%s API probe failed while unavailable: %r",
                                    self._name,
                                    probe_error,
                                )
                                continue
                            setup.cancel()
                            await asyncio.wait([setup])
                            await self._disconnect()
                            return probe_error

                    if self._state != _DeliveryState.UNAVAILABLE:
                        continue

                    if (error := setup.result()) is None:
                        probe_predates_connection = probe is not None
                        consumer = self._spawn(self._consume())
                        failed_checks = 0
                        self._state = _DeliveryState.RECONCILING
                        continue

                    self._logger.debug(
                        "%s failed to reconnect to the events stream while"
                        " unavailable: %r",
                        self._name,
                        error,
                    )
                    if probe is None and loop.time() >= next_api_probe_at:
                        probe = self._spawn(self._probe_api())

                case _:
                    raise RuntimeError(f"Unexpected delivery state: {self._state}")

    async def _connect(self) -> Exception | None:
        """Open the stream within the setup deadline, returning any failure."""
        try:
            if self._subscriber is None:
                self._subscriber = self._subscriber_factory()
            async with asyncio.timeout(SETUP_TIMEOUT_SECONDS):
                await self._subscriber.__aenter__()
                self._connected = True
        except Exception as exc:
            await self._disconnect()
            return exc
        return None

    async def _disconnect(self) -> None:
        if not self._connected or self._subscriber is None:
            return
        try:
            await self._subscriber.__aexit__(None, None, None)
        except Exception:
            self._logger.debug(
                "%s failed to close the events stream.", self._name, exc_info=True
            )
        # Left set if closing is cancelled so that final cleanup retries it
        self._connected = False

    async def _consume(self) -> None:
        assert self._subscriber is not None
        async for event in self._subscriber:
            self._on_event(event)

    def _log_stream_end(self, consumer: asyncio.Task[None]) -> None:
        if error := consumer.exception():
            self._logger.warning(
                "The %s websocket failed with an exception. Switching to polling"
                " mode until it reconnects.",
                self._name,
                exc_info=error,
            )
        else:
            self._logger.warning(
                "The %s websocket closed. Switching to polling mode until it"
                " reconnects.",
                self._name,
            )


def _polling_error(poller: asyncio.Task[None]) -> BaseException:
    return poller.exception() or RuntimeError("Polling stopped unexpectedly.")
