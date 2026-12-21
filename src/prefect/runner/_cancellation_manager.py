from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING

from prefect._internal._observation_delivery import reconnect_delay
from prefect.exceptions import ObjectNotFound
from prefect.logging import get_logger
from prefect.runner._cancel_finalizer import (
    finalize_cancelled_state,
    should_skip_cancel_after_acked_process_exit,
)
from prefect.runner._control_channel import ControlSignalStatus
from prefect.states import Cancelling
from prefect.utilities.services import is_transient_http_error

if TYPE_CHECKING:
    from uuid import UUID

    from prefect.client.orchestration import PrefectClient
    from prefect.client.schemas.objects import FlowRun
    from prefect.runner._control_channel import ControlChannel
    from prefect.runner._event_emitter import EventEmitter
    from prefect.runner._hook_runner import FlowRunHookRunner
    from prefect.runner._process_manager import ProcessManager
    from prefect.runner._state_proposer import StateProposer


def _is_windows_platform() -> bool:
    return os.name == "nt"


async def _sleep(delay: float) -> None:
    await asyncio.sleep(delay)


class CancellationManager:
    """Executes the kill->hooks->state->event cancellation sequence.

    Pure sequence executor -- does NOT gatekeep. Callers are responsible
    for verifying the run is in a cancellable state before calling `cancel()`.

    Composes: `ProcessManager` (kill), `HookRunner` (cancellation hooks),
    `StateProposer` (`propose_cancelled`), `EventEmitter` (`emit_flow_run_cancelled`).
    """

    def __init__(
        self,
        *,
        process_manager: ProcessManager,
        hook_runner: FlowRunHookRunner,
        state_proposer: StateProposer,
        event_emitter: EventEmitter,
        client: PrefectClient,
        control_channel: ControlChannel | None = None,
    ) -> None:
        self._process_manager = process_manager
        self._hook_runner = hook_runner
        self._state_proposer = state_proposer
        self._event_emitter = event_emitter
        self._client = client
        self._control_channel = control_channel
        self._logger = get_logger("runner.cancellation_manager")
        self._closed = False
        self._stop_event = asyncio.Event()
        self._pending_lookup_events: dict[UUID, asyncio.Event] = {}

    def notify_process_removed(self, flow_run_id: UUID) -> None:
        """Wake any pending cancellation lookup for a process that has exited."""
        if event := self._pending_lookup_events.get(flow_run_id):
            event.set()

    def close(self) -> None:
        """Stop any pending cancellation lookups during shutdown."""
        self._closed = True
        self._stop_event.set()

    async def _finalize_cancelled_state(
        self,
        flow_run: FlowRun,
        state_updates: dict[str, object] | None = None,
    ) -> bool:
        return await finalize_cancelled_state(
            flow_run=flow_run,
            state_proposer=self._state_proposer,
            client=self._client,
            logger=self._logger,
            state_updates=state_updates,
        )

    async def cancel(
        self,
        flow_run: FlowRun,
        state_msg: str | None = None,
    ) -> None:
        """Execute kill->hooks->state->event for a single flow run.

        `ProcessLookupError` (process already gone) is expected -- sequence continues.
        Any other kill exception aborts the sequence (logged at exception level).
        Hook failures are logged as ERROR but state/event always run.
        """
        handle = self._process_manager.get(flow_run.id)
        pid = handle.pid if handle else None
        if not pid:
            self._logger.debug(
                "Received cancellation request for flow run '%s'"
                " but no process was found.",
                flow_run.id,
            )
            return

        # Deliver cancel intent over the control channel BEFORE killing the
        # process. On POSIX, an ack only means "intent recorded and SIGTERM
        # bridge armed"; the runner's real `SIGTERM` remains the actual
        # cancellation trigger, so we should kill immediately after an ack.
        # On Windows, an ack means the child has queued a local
        # `_thread.interrupt_main(SIGTERM)`, so we can give it a bounded
        # grace window to self-exit before falling back to the external kill
        # path.
        acked = False
        grace_seconds = 30.0
        if self._control_channel is not None:
            try:
                signal_status = await self._control_channel.signal(
                    flow_run.id, "cancel"
                )
                if signal_status is ControlSignalStatus.ALREADY_CONCLUDED:
                    self._logger.debug(
                        "Skipping cancellation for flow run '%s' because the"
                        " attempt already concluded.",
                        flow_run.id,
                    )
                    return
                acked = signal_status is ControlSignalStatus.ACKNOWLEDGED
                if not acked:
                    self._logger.debug(
                        "Cancel intent for flow run '%s' was not acked on the"
                        " control channel; proceeding with forced kill.",
                        flow_run.id,
                    )
            except Exception:
                self._logger.exception(
                    "Failed to deliver cancel intent for flow run '%s' on the"
                    " control channel; proceeding with forced kill.",
                    flow_run.id,
                )

        try:
            exited_after_ack = False
            remaining_grace = grace_seconds
            if acked and _is_windows_platform():
                wait_started = time.monotonic()
                exited_after_ack = await self._process_manager.wait_for_exit(
                    flow_run.id, grace_seconds=grace_seconds
                )
                if exited_after_ack:
                    should_skip = await should_skip_cancel_after_acked_process_exit(
                        flow_run=flow_run,
                        client=self._client,
                        logger=self._logger,
                    )
                    if should_skip:
                        return
                remaining_grace = max(
                    0.0, grace_seconds - (time.monotonic() - wait_started)
                )
                if not exited_after_ack:
                    self._logger.debug(
                        "Flow run '%s' did not exit within the graceful"
                        " cancellation window after ack; proceeding with"
                        " forced kill.",
                        flow_run.id,
                    )
            if not exited_after_ack:
                await self._process_manager.kill(
                    flow_run.id, grace_seconds=remaining_grace
                )
        except ProcessLookupError:
            self._logger.debug(
                "Process for flow run '%s' was already gone during cancel.",
                flow_run.id,
            )
            if acked:
                should_skip = await should_skip_cancel_after_acked_process_exit(
                    flow_run=flow_run,
                    client=self._client,
                    logger=self._logger,
                )
                if should_skip:
                    return
        except Exception:
            self._logger.exception(
                "Unexpected error killing process for flow run '%s'."
                " Aborting cancellation sequence.",
                flow_run.id,
            )
            return  # Unexpected errors abort; do not proceed to hooks/state/event

        # Hooks: always continue on failure (log and continue pattern).
        #
        # We use a synthesized Cancelling state rather than `flow_run.state`
        # because the latter is a snapshot taken by `cancel_by_id`. Concurrent
        # cancellation paths (e.g. duplicate observer events, websocket+polling
        # races) can advance the API state past Cancelling between that read
        # and reaching this point, which would silently skip hooks via
        # `run_cancellation_hooks`'s `state.is_cancelling()` guard. By the time
        # we reach this code we have explicit cancel intent, so hooks must run.
        try:
            await self._hook_runner.run_cancellation_hooks(
                flow_run,
                Cancelling(message=state_msg or "Flow run was cancelled."),
            )
        except Exception:
            self._logger.exception(
                "Error running cancellation hooks for flow run '%s'."
                " Proceeding with state proposal.",
                flow_run.id,
            )

        cancelled = await self._finalize_cancelled_state(
            flow_run,
            state_updates={
                "message": state_msg or "Flow run was cancelled successfully."
            },
        )

        if cancelled:
            flow, deployment = await self._event_emitter.get_flow_and_deployment(
                flow_run
            )
            await self._event_emitter.emit_flow_run_cancelled(
                flow_run=flow_run, flow=flow, deployment=deployment
            )
            self._logger.info("Cancelled flow run '%s'", flow_run.name)

    async def _wait_for_lookup_retry(self, flow_run_id: UUID, delay: float) -> None:
        wake_event = self._pending_lookup_events.setdefault(
            flow_run_id, asyncio.Event()
        )
        if self._closed or self._stop_event.is_set() or wake_event.is_set():
            return
        sleep_task = asyncio.create_task(_sleep(delay))
        stop_wait = asyncio.create_task(self._stop_event.wait())
        remove_wait = asyncio.create_task(wake_event.wait())
        tasks = (sleep_task, stop_wait, remove_wait)
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _fetch_flow_run_for_cancellation(
        self, flow_run_id: UUID
    ) -> FlowRun | None:
        attempt = 0
        try:
            while not self._closed:
                handle = self._process_manager.get(flow_run_id)
                if not handle or not handle.pid:
                    self._logger.debug(
                        "Received cancellation request for flow run '%s'"
                        " but no process was found.",
                        flow_run_id,
                    )
                    return None
                try:
                    return await self._client.read_flow_run(flow_run_id)
                except ObjectNotFound:
                    self._logger.debug(
                        "Flow run '%s' no longer exists; skipping cancellation.",
                        flow_run_id,
                    )
                    return None
                except Exception as exc:
                    if not is_transient_http_error(exc):
                        self._logger.exception(
                            "Failed to fetch flow run '%s' for cancellation.",
                            flow_run_id,
                        )
                        return None
                    log = self._logger.warning if attempt == 0 else self._logger.debug
                    log(
                        "Transient error fetching flow run '%s' for cancellation;"
                        " retrying until the API recovers: %r",
                        flow_run_id,
                        exc,
                    )
                    await self._wait_for_lookup_retry(
                        flow_run_id, reconnect_delay(attempt)
                    )
                    attempt += 1
        finally:
            self._pending_lookup_events.pop(flow_run_id, None)
        return None

    async def cancel_by_id(
        self,
        flow_run_id: UUID,
        state_msg: str | None = None,
    ) -> None:
        """Fetch flow run by ID then cancel. Used by FlowRunCancellingObserver callback.

        Keeps the cancellation pending across transient HTTP/transport lookup
        errors until the API recovers, the tracked process exits, or the
        manager is closed.
        """
        flow_run = await self._fetch_flow_run_for_cancellation(flow_run_id)
        if flow_run is None:
            return
        await self.cancel(flow_run, state_msg=state_msg)

    async def cancel_all(self, state_msg: str = "Runner is shutting down.") -> None:
        """Cancel all currently tracked flow runs.

        Snapshots flow run IDs before iterating to avoid RuntimeError
        when `cancel()` triggers `remove()` mid-iteration.
        """
        # Snapshot before iterating -- avoids dict-changed-during-iteration
        flow_run_ids = self._process_manager.flow_run_ids()
        for flow_run_id in flow_run_ids:
            handle = self._process_manager.get(flow_run_id)
            if handle is None:
                continue
            # cancel() needs a FlowRun object; fetch it
            try:
                flow_run = await self._client.read_flow_run(flow_run_id)
                await self.cancel(flow_run, state_msg=state_msg)
            except Exception:
                self._logger.exception(
                    "Exception while cancelling flow run '%s'",
                    flow_run_id,
                )
