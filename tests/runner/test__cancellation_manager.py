from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import anyio
import httpx2
import pytest

import prefect.runner._cancellation_manager as cancellation_manager_module
from prefect.client.schemas.objects import StateType
from prefect.exceptions import ObjectNotFound
from prefect.runner._cancellation_manager import CancellationManager
from prefect.runner._control_channel import ControlSignalStatus

pytestmark = pytest.mark.clear_db


def _make_flow_run(*, has_state: bool = True) -> MagicMock:
    flow_run = MagicMock()
    flow_run.id = uuid4()
    flow_run.name = f"test-run-{flow_run.id.hex[:8]}"
    if has_state:
        state = MagicMock()
        state.type = StateType.CANCELLING
        state.is_cancelling.return_value = True
        flow_run.state = state
    else:
        flow_run.state = None
    return flow_run


def _make_process_handle(*, pid: int = 12345) -> MagicMock:
    handle = MagicMock()
    handle.pid = pid
    return handle


def _make_manager(
    *,
    process_manager: MagicMock | None = None,
    hook_runner: MagicMock | None = None,
    state_proposer: MagicMock | None = None,
    event_emitter: MagicMock | None = None,
    client: MagicMock | None = None,
    control_channel: MagicMock | None = None,
) -> CancellationManager:
    if process_manager is None:
        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.wait_for_exit = AsyncMock(return_value=False)
        process_manager.kill = AsyncMock()
        process_manager.flow_run_ids.return_value = set()

    if hook_runner is None:
        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

    if state_proposer is None:
        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()
        state_proposer.propose_crashed = AsyncMock(return_value=MagicMock())

    if event_emitter is None:
        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

    if client is None:
        client = MagicMock()
        client.read_flow_run = AsyncMock()

    return CancellationManager(
        process_manager=process_manager,
        hook_runner=hook_runner,
        state_proposer=state_proposer,
        event_emitter=event_emitter,
        client=client,
        control_channel=control_channel,
    )


class TestCancellationManagerCancel:
    async def test_cancel_executes_full_sequence(self):
        """All four steps called in order: kill, hooks, state, event."""
        flow_run = _make_flow_run()
        handle = _make_process_handle()

        process_manager = MagicMock()
        process_manager.get.return_value = handle
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        process_manager.kill.assert_awaited_once_with(flow_run.id, grace_seconds=30.0)
        # Hooks are invoked with a synthesized Cancelling state, not the
        # snapshot state, to avoid silently skipping hooks when concurrent
        # cancel paths race the API state past Cancelling.
        hook_runner.run_cancellation_hooks.assert_awaited_once()
        passed_flow_run, passed_state = (
            hook_runner.run_cancellation_hooks.await_args.args
        )
        assert passed_flow_run is flow_run
        assert passed_state.type == StateType.CANCELLING
        assert passed_state.is_cancelling()
        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.get_flow_and_deployment.assert_awaited_once_with(flow_run)
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_skips_if_no_process(self):
        """When process_manager.get() returns None, method returns early."""
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = None
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock()
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        process_manager.kill.assert_not_awaited()
        hook_runner.run_cancellation_hooks.assert_not_awaited()
        state_proposer.propose_cancelled.assert_not_awaited()
        event_emitter.emit_flow_run_cancelled.assert_not_awaited()

    async def test_cancel_skips_if_handle_has_no_pid(self):
        """When handle.pid is None, method returns early."""
        flow_run = _make_flow_run()

        handle = MagicMock()
        handle.pid = None

        process_manager = MagicMock()
        process_manager.get.return_value = handle
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock()
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        process_manager.kill.assert_not_awaited()
        hook_runner.run_cancellation_hooks.assert_not_awaited()
        state_proposer.propose_cancelled.assert_not_awaited()
        event_emitter.emit_flow_run_cancelled.assert_not_awaited()

    async def test_cancel_continues_after_process_lookup_error(self):
        """kill raises ProcessLookupError; hooks, state, event still called."""
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock(side_effect=ProcessLookupError)

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        hook_runner.run_cancellation_hooks.assert_awaited_once()
        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_skips_finalization_when_acked_process_is_already_completed(
        self,
    ):
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock(side_effect=ProcessLookupError)

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock(return_value=True)

        final_state = MagicMock()
        final_state.is_cancelled.return_value = False
        final_state.is_final.return_value = True
        final_state.type.value = "COMPLETED"

        client = MagicMock()
        client.read_flow_run = AsyncMock(return_value=MagicMock(state=final_state))

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        control_channel = MagicMock()
        control_channel.signal = AsyncMock(
            return_value=ControlSignalStatus.ACKNOWLEDGED
        )

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
            client=client,
            control_channel=control_channel,
        )

        await mgr.cancel(flow_run)

        client.read_flow_run.assert_awaited_once_with(flow_run.id)
        hook_runner.run_cancellation_hooks.assert_not_awaited()
        state_proposer.propose_cancelled.assert_not_awaited()
        event_emitter.emit_flow_run_cancelled.assert_not_awaited()

    async def test_cancel_aborts_on_unexpected_kill_error(self):
        """kill raises PermissionError; hooks, state, event NOT called."""
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock(side_effect=PermissionError("denied"))

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock()
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        hook_runner.run_cancellation_hooks.assert_not_awaited()
        state_proposer.propose_cancelled.assert_not_awaited()
        event_emitter.emit_flow_run_cancelled.assert_not_awaited()

    async def test_cancel_continues_after_hook_failure(self):
        """Hooks raise, but state and event still called."""
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock(
            side_effect=RuntimeError("hook failed")
        )

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_runs_hooks_with_synthesized_state_when_flow_run_state_is_none(
        self,
    ):
        """flow_run.state is None; hooks still run with a synthesized Cancelling
        state because `cancel()` is the explicit cancel sequence."""
        flow_run = _make_flow_run(has_state=False)

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        hook_runner.run_cancellation_hooks.assert_awaited_once()
        passed_flow_run, passed_state = (
            hook_runner.run_cancellation_hooks.await_args.args
        )
        assert passed_flow_run is flow_run
        assert passed_state.type == StateType.CANCELLING
        assert passed_state.is_cancelling()
        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_uses_custom_state_msg(self):
        """state_msg arg passed through to propose_cancelled."""
        flow_run = _make_flow_run()
        mgr = _make_manager()

        await mgr.cancel(flow_run, state_msg="Custom cancellation reason")

        propose_call = mgr._state_proposer.propose_cancelled.call_args
        assert propose_call.args[1]["message"] == "Custom cancellation reason"

    async def test_cancel_falls_back_to_crashed_when_cancelled_state_cannot_be_verified(
        self,
    ):
        flow_run = _make_flow_run()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock(
            side_effect=RuntimeError("api down")
        )
        state_proposer.propose_crashed = AsyncMock(return_value=MagicMock())

        non_terminal = MagicMock()
        non_terminal.is_cancelled.return_value = False
        non_terminal.is_final.return_value = False
        current_run = MagicMock(state=non_terminal)

        client = MagicMock()
        client.read_flow_run = AsyncMock(return_value=current_run)

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            state_proposer=state_proposer,
            client=client,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        state_proposer.propose_crashed.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_not_awaited()

    async def test_cancel_emits_cancelled_event_when_re_read_confirms_cancelled(
        self,
    ):
        flow_run = _make_flow_run()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock(
            side_effect=RuntimeError("api down")
        )
        state_proposer.propose_crashed = AsyncMock()

        cancelled_state = MagicMock()
        cancelled_state.is_cancelled.return_value = True
        cancelled_state.is_final.return_value = True
        current_run = MagicMock(state=cancelled_state)

        client = MagicMock()
        client.read_flow_run = AsyncMock(return_value=current_run)

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            state_proposer=state_proposer,
            client=client,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        state_proposer.propose_crashed.assert_not_awaited()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_treats_successful_cancel_write_as_durable_without_reread(
        self,
    ):
        flow_run = _make_flow_run()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock(return_value=True)
        state_proposer.propose_crashed = AsyncMock()

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=RuntimeError("api down"))

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            state_proposer=state_proposer,
            client=client,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        client.read_flow_run.assert_not_awaited()
        state_proposer.propose_crashed.assert_not_awaited()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_falls_back_to_crashed_when_propose_cancelled_noops(
        self,
    ):
        flow_run = _make_flow_run(has_state=False)

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock(return_value=False)
        state_proposer.propose_crashed = AsyncMock(return_value=MagicMock())

        current_run = MagicMock(state=None)

        client = MagicMock()
        client.read_flow_run = AsyncMock(return_value=current_run)

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            state_proposer=state_proposer,
            client=client,
            event_emitter=event_emitter,
        )

        await mgr.cancel(flow_run)

        state_proposer.propose_cancelled.assert_awaited_once()
        state_proposer.propose_crashed.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_not_awaited()

    async def test_cancel_waits_for_acked_process_before_fallback_kill_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Acked cancellation should get a graceful-exit window before kill."""
        flow_run = _make_flow_run()
        call_order: list[str] = []
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager._is_windows_platform",
            lambda: True,
        )

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()

        async def _wait(_id, *, grace_seconds):
            call_order.append("wait")
            return False

        async def _kill(_id, *, grace_seconds):
            call_order.append("kill")

        process_manager.wait_for_exit = AsyncMock(side_effect=_wait)
        process_manager.kill = AsyncMock(side_effect=_kill)

        control_channel = MagicMock()

        async def _signal(_id, _intent):
            call_order.append("signal")
            return ControlSignalStatus.ACKNOWLEDGED

        control_channel.signal = AsyncMock(side_effect=_signal)

        mgr = _make_manager(
            process_manager=process_manager,
            control_channel=control_channel,
        )

        monotonic_values = iter([100.0, 112.5])
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager.time.monotonic",
            lambda: next(monotonic_values, 112.5),
        )

        await mgr.cancel(flow_run)

        control_channel.signal.assert_awaited_once_with(flow_run.id, "cancel")
        process_manager.wait_for_exit.assert_awaited_once_with(
            flow_run.id, grace_seconds=30.0
        )
        process_manager.kill.assert_awaited_once_with(flow_run.id, grace_seconds=17.5)
        assert call_order == ["signal", "wait", "kill"]

    async def test_cancel_skips_kill_if_acked_process_exits_during_grace_period_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager._is_windows_platform",
            lambda: True,
        )
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.wait_for_exit = AsyncMock(return_value=True)
        process_manager.kill = AsyncMock()

        control_channel = MagicMock()
        control_channel.signal = AsyncMock(
            return_value=ControlSignalStatus.ACKNOWLEDGED
        )

        mgr = _make_manager(
            process_manager=process_manager,
            control_channel=control_channel,
        )

        await mgr.cancel(flow_run)

        process_manager.wait_for_exit.assert_awaited_once_with(
            flow_run.id, grace_seconds=30.0
        )
        process_manager.kill.assert_not_awaited()

    async def test_cancel_skips_finalization_if_acked_process_already_finalized_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager._is_windows_platform",
            lambda: True,
        )
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager.should_skip_cancel_after_acked_process_exit",
            AsyncMock(return_value=True),
        )
        monotonic_values = iter([100.0, 100.0])
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager.time.monotonic",
            lambda: next(monotonic_values, 100.0),
        )
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.wait_for_exit = AsyncMock(return_value=True)
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock()
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            event_emitter=event_emitter,
            control_channel=MagicMock(
                signal=AsyncMock(return_value=ControlSignalStatus.ACKNOWLEDGED)
            ),
        )
        mgr._finalize_cancelled_state = AsyncMock(return_value=True)

        await mgr.cancel(flow_run)

        process_manager.kill.assert_not_awaited()
        hook_runner.run_cancellation_hooks.assert_not_awaited()
        mgr._finalize_cancelled_state.assert_not_awaited()
        event_emitter.emit_flow_run_cancelled.assert_not_awaited()

    async def test_cancel_skips_finalization_if_acked_kill_fallback_finds_process_already_gone_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager._is_windows_platform",
            lambda: True,
        )
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager.should_skip_cancel_after_acked_process_exit",
            AsyncMock(return_value=True),
        )
        monotonic_values = iter([100.0, 100.0])
        monkeypatch.setattr(
            "prefect.runner._cancellation_manager.time.monotonic",
            lambda: next(monotonic_values, 100.0),
        )
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.wait_for_exit = AsyncMock(return_value=False)
        process_manager.kill = AsyncMock(side_effect=ProcessLookupError)

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock()
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            event_emitter=event_emitter,
            control_channel=MagicMock(
                signal=AsyncMock(return_value=ControlSignalStatus.ACKNOWLEDGED)
            ),
        )
        mgr._finalize_cancelled_state = AsyncMock(return_value=True)

        await mgr.cancel(flow_run)

        process_manager.wait_for_exit.assert_awaited_once_with(
            flow_run.id, grace_seconds=30.0
        )
        process_manager.kill.assert_awaited_once()
        kill_call = process_manager.kill.await_args
        assert kill_call.args == (flow_run.id,)
        assert kill_call.kwargs["grace_seconds"] == pytest.approx(30.0)
        hook_runner.run_cancellation_hooks.assert_not_awaited()
        mgr._finalize_cancelled_state.assert_not_awaited()
        event_emitter.emit_flow_run_cancelled.assert_not_awaited()

    async def test_cancel_kills_immediately_after_ack_on_posix(self):
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.wait_for_exit = AsyncMock()
        process_manager.kill = AsyncMock()

        control_channel = MagicMock()
        control_channel.signal = AsyncMock(
            return_value=ControlSignalStatus.ACKNOWLEDGED
        )

        mgr = _make_manager(
            process_manager=process_manager,
            control_channel=control_channel,
        )

        await mgr.cancel(flow_run)

        process_manager.wait_for_exit.assert_not_awaited()
        process_manager.kill.assert_awaited_once_with(flow_run.id, grace_seconds=30.0)

    async def test_cancel_falls_through_when_channel_returns_false(self):
        """If the channel reports the child did not ack, kill still proceeds."""
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.wait_for_exit = AsyncMock()
        process_manager.kill = AsyncMock()

        control_channel = MagicMock()
        control_channel.signal = AsyncMock(
            return_value=ControlSignalStatus.NOT_ACKNOWLEDGED
        )

        mgr = _make_manager(
            process_manager=process_manager,
            control_channel=control_channel,
        )

        await mgr.cancel(flow_run)

        control_channel.signal.assert_awaited_once_with(flow_run.id, "cancel")
        process_manager.wait_for_exit.assert_not_awaited()
        process_manager.kill.assert_awaited_once_with(flow_run.id, grace_seconds=30.0)

    async def test_cancel_stops_when_engine_receipt_already_concluded_attempt(self):
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.wait_for_exit = AsyncMock()
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        control_channel = MagicMock()
        control_channel.signal = AsyncMock(
            return_value=ControlSignalStatus.ALREADY_CONCLUDED
        )

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            control_channel=control_channel,
        )
        mgr._finalize_cancelled_state = AsyncMock(return_value=True)

        await mgr.cancel(flow_run)

        process_manager.wait_for_exit.assert_not_awaited()
        process_manager.kill.assert_not_awaited()
        hook_runner.run_cancellation_hooks.assert_not_awaited()
        mgr._finalize_cancelled_state.assert_not_awaited()

    async def test_cancel_falls_through_when_channel_raises(self):
        """If the channel raises, kill still proceeds — channel is best-effort."""
        flow_run = _make_flow_run()

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.wait_for_exit = AsyncMock()
        process_manager.kill = AsyncMock()

        control_channel = MagicMock()
        control_channel.signal = AsyncMock(side_effect=RuntimeError("channel oops"))

        mgr = _make_manager(
            process_manager=process_manager,
            control_channel=control_channel,
        )

        await mgr.cancel(flow_run)

        process_manager.wait_for_exit.assert_not_awaited()
        process_manager.kill.assert_awaited_once_with(flow_run.id, grace_seconds=30.0)


class TestCancellationManagerCancelAll:
    async def test_cancel_all_iterates_snapshot(self):
        """Mocked process_manager.flow_run_ids() returns {uuid1, uuid2}; cancel called for each."""
        uuid1, uuid2 = uuid4(), uuid4()
        flow_run_1 = _make_flow_run()
        flow_run_1.id = uuid1
        flow_run_1.state.is_cancelled.return_value = True
        flow_run_1.state.is_final.return_value = True
        flow_run_2 = _make_flow_run()
        flow_run_2.id = uuid2
        flow_run_2.state.is_cancelled.return_value = True
        flow_run_2.state.is_final.return_value = True

        process_manager = MagicMock()
        process_manager.flow_run_ids.return_value = {uuid1, uuid2}
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        client = MagicMock()

        def read_flow_run_side_effect(fid):
            if fid == uuid1:
                return flow_run_1
            return flow_run_2

        client.read_flow_run = AsyncMock(side_effect=read_flow_run_side_effect)

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
            client=client,
        )

        await mgr.cancel_all()

        assert client.read_flow_run.await_count == 2
        assert process_manager.kill.await_count == 2

    async def test_cancel_all_continues_after_single_failure(self):
        """One cancel raises; the other still runs."""
        uuid1, uuid2 = uuid4(), uuid4()
        flow_run_1 = _make_flow_run()
        flow_run_1.id = uuid1
        flow_run_2 = _make_flow_run()
        flow_run_2.id = uuid2
        flow_run_2.state.is_cancelled.return_value = True
        flow_run_2.state.is_final.return_value = True

        process_manager = MagicMock()
        process_manager.flow_run_ids.return_value = {uuid1, uuid2}
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        client = MagicMock()
        # First read fails, second succeeds
        client.read_flow_run = AsyncMock(
            side_effect=[RuntimeError("API down"), flow_run_2]
        )

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
            client=client,
        )

        await mgr.cancel_all()

        # Both should be attempted
        assert client.read_flow_run.await_count == 2
        # At least one cancel sequence completes (kill called at least once)
        assert process_manager.kill.await_count >= 1


class TestCancellationManagerCancelById:
    async def test_cancel_by_id_fetches_then_cancels(self):
        """client.read_flow_run called; cancel called with returned flow_run."""
        flow_run = _make_flow_run()
        flow_run_id = flow_run.id
        flow_run.state.is_cancelled.return_value = True
        flow_run.state.is_final.return_value = True

        client = MagicMock()
        client.read_flow_run = AsyncMock(return_value=flow_run)

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
            client=client,
        )

        await mgr.cancel_by_id(flow_run_id)

        assert client.read_flow_run.await_count == 1
        client.read_flow_run.assert_any_await(flow_run_id)
        process_manager.kill.assert_awaited_once_with(flow_run.id, grace_seconds=30.0)
        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_by_id_retries_transient_http_errors_without_cancelling_siblings(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Transient 503s keep cancellation pending and do not take down sibling tasks."""
        flow_run = _make_flow_run()
        flow_run_id = flow_run.id
        flow_run.state.is_cancelled.return_value = True
        flow_run.state.is_final.return_value = True

        service_unavailable = httpx2.HTTPStatusError(
            "503 Service Unavailable",
            request=httpx2.Request("GET", f"http://test/flow_runs/{flow_run_id}"),
            response=httpx2.Response(503),
        )
        retry_gate = asyncio.Event()
        sleep_started = asyncio.Event()

        async def controlled_sleep(_delay: float) -> None:
            sleep_started.set()
            await retry_gate.wait()

        monkeypatch.setattr(cancellation_manager_module, "_sleep", controlled_sleep)

        client = MagicMock()
        client.read_flow_run = AsyncMock(
            side_effect=[service_unavailable, service_unavailable, flow_run]
        )

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        hook_runner = MagicMock()
        hook_runner.run_cancellation_hooks = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            hook_runner=hook_runner,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
            client=client,
        )

        sibling_done = False
        release_sibling = asyncio.Event()

        async def sibling_task() -> None:
            nonlocal sibling_done
            await release_sibling.wait()
            sibling_done = True

        async with anyio.create_task_group() as tg:
            tg.start_soon(sibling_task)
            tg.start_soon(mgr.cancel_by_id, flow_run_id)

            await asyncio.wait_for(sleep_started.wait(), timeout=2.0)
            assert client.read_flow_run.await_count == 1
            process_manager.kill.assert_not_awaited()

            retry_gate.set()
            release_sibling.set()

        assert sibling_done is True
        assert client.read_flow_run.await_count == 3
        process_manager.kill.assert_awaited_once_with(flow_run.id, grace_seconds=30.0)
        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_by_id_stops_retrying_when_process_exits(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Process removal wakes a pending lookup retry and exits cleanly."""
        flow_run_id = uuid4()
        service_unavailable = httpx2.HTTPStatusError(
            "503 Service Unavailable",
            request=httpx2.Request("GET", f"http://test/flow_runs/{flow_run_id}"),
            response=httpx2.Response(503),
        )
        sleep_started = asyncio.Event()

        async def blocking_sleep(_delay: float) -> None:
            sleep_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(cancellation_manager_module, "_sleep", blocking_sleep)

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=service_unavailable)

        tracked: dict = {flow_run_id: _make_process_handle()}
        process_manager = MagicMock()
        process_manager.get.side_effect = tracked.get
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)

        task = asyncio.create_task(mgr.cancel_by_id(flow_run_id))
        await asyncio.wait_for(sleep_started.wait(), timeout=2.0)

        tracked.pop(flow_run_id)
        mgr.notify_process_removed(flow_run_id)
        await asyncio.wait_for(task, timeout=2.0)

        process_manager.kill.assert_not_awaited()

    async def test_cancel_by_id_stops_retrying_on_close(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Closing the manager wakes pending lookup retries during shutdown."""
        flow_run_id = uuid4()
        sleep_started = asyncio.Event()

        async def blocking_sleep(_delay: float) -> None:
            sleep_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(cancellation_manager_module, "_sleep", blocking_sleep)

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=httpx2.ConnectError("down"))

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)

        task = asyncio.create_task(mgr.cancel_by_id(flow_run_id))
        await asyncio.wait_for(sleep_started.wait(), timeout=2.0)

        mgr.close()
        await asyncio.wait_for(task, timeout=2.0)

        process_manager.kill.assert_not_awaited()

    @pytest.mark.parametrize(
        "error",
        [ObjectNotFound(Exception("missing")), ValueError("unexpected")],
    )
    async def test_cancel_by_id_does_not_raise_non_transient_lookup_errors(
        self, error: Exception
    ):
        """Non-transient lookup failures are logged rather than escaping the task group."""
        flow_run_id = uuid4()
        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=error)

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)

        async with anyio.create_task_group() as tg:
            tg.start_soon(mgr.cancel_by_id, flow_run_id)

        assert client.read_flow_run.await_count == 1
        process_manager.kill.assert_not_awaited()

    @pytest.mark.parametrize("status_code", [408, 429])
    async def test_cancel_by_id_retries_408_and_429_until_recovery(
        self, status_code: int, monkeypatch: pytest.MonkeyPatch
    ):
        """HTTP 408 and 429 lookup failures keep cancellation pending until recovery."""
        flow_run = _make_flow_run()
        flow_run_id = flow_run.id
        flow_run.state.is_cancelled.return_value = True
        flow_run.state.is_final.return_value = True

        throttled = httpx2.HTTPStatusError(
            f"{status_code} retryable",
            request=httpx2.Request("GET", f"http://test/flow_runs/{flow_run_id}"),
            response=httpx2.Response(status_code, headers={"Retry-After": "42"}),
        )
        sleep_mock = AsyncMock(return_value=None)
        monkeypatch.setattr(cancellation_manager_module, "_sleep", sleep_mock)

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=[throttled, flow_run])

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock()

        mgr = _make_manager(
            process_manager=process_manager,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
            client=client,
        )

        await mgr.cancel_by_id(flow_run_id)

        assert client.read_flow_run.await_count == 2
        sleep_mock.assert_awaited_once()
        assert sleep_mock.await_args.args[0] >= 42.0
        process_manager.kill.assert_awaited_once_with(flow_run.id, grace_seconds=30.0)
        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_cancel_by_id_does_not_kill_replacement_process(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Replacing the tracked process while lookup is pending must not kill the replacement."""
        flow_run = _make_flow_run()
        flow_run_id = flow_run.id
        service_unavailable = httpx2.HTTPStatusError(
            "503 Service Unavailable",
            request=httpx2.Request("GET", f"http://test/flow_runs/{flow_run_id}"),
            response=httpx2.Response(503),
        )
        sleep_started = asyncio.Event()
        release_sleep = asyncio.Event()

        async def controlled_sleep(_delay: float) -> None:
            sleep_started.set()
            await release_sleep.wait()

        monkeypatch.setattr(cancellation_manager_module, "_sleep", controlled_sleep)

        original_handle = _make_process_handle(pid=11111)
        replacement_handle = _make_process_handle(pid=22222)
        tracked: dict = {flow_run_id: original_handle}

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=[service_unavailable, flow_run])

        process_manager = MagicMock()
        process_manager.get.side_effect = tracked.get
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)

        task = asyncio.create_task(mgr.cancel_by_id(flow_run_id))
        await asyncio.wait_for(sleep_started.wait(), timeout=2.0)

        # Simulate the original process exiting and a retry/replacement registering
        # under the same flow_run_id (even without notify_process_removed firing first).
        tracked[flow_run_id] = replacement_handle
        release_sleep.set()
        await asyncio.wait_for(task, timeout=2.0)

        process_manager.kill.assert_not_awaited()
        assert tracked[flow_run_id] is replacement_handle

    async def test_cancel_by_id_interrupts_inflight_lookup_on_process_removal(self):
        """Process removal cancels an in-flight read_flow_run instead of waiting for it."""
        flow_run_id = uuid4()
        lookup_started = asyncio.Event()
        lookup_cancelled = asyncio.Event()

        async def hanging_read(_fid):
            lookup_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                lookup_cancelled.set()
                raise

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=hanging_read)

        tracked: dict = {flow_run_id: _make_process_handle()}
        process_manager = MagicMock()
        process_manager.get.side_effect = tracked.get
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)

        task = asyncio.create_task(mgr.cancel_by_id(flow_run_id))
        await asyncio.wait_for(lookup_started.wait(), timeout=2.0)

        tracked.pop(flow_run_id)
        mgr.notify_process_removed(flow_run_id)
        await asyncio.wait_for(task, timeout=2.0)

        assert lookup_cancelled.is_set()
        process_manager.kill.assert_not_awaited()

    async def test_cancel_by_id_interrupts_inflight_lookup_on_close(self):
        """Manager shutdown cancels an in-flight read_flow_run immediately."""
        flow_run_id = uuid4()
        lookup_started = asyncio.Event()
        lookup_cancelled = asyncio.Event()

        async def hanging_read(_fid):
            lookup_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                lookup_cancelled.set()
                raise

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=hanging_read)

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)

        task = asyncio.create_task(mgr.cancel_by_id(flow_run_id))
        await asyncio.wait_for(lookup_started.wait(), timeout=2.0)

        mgr.close()
        await asyncio.wait_for(task, timeout=2.0)

        assert lookup_cancelled.is_set()
        process_manager.kill.assert_not_awaited()

    async def test_cancel_event_emission_oserror_does_not_cancel_sibling_tasks(self):
        """An OSError from event emission (e.g. events websocket still down) must not
        escape into the runs task group and cancel sibling tasks.
        """
        flow_run = _make_flow_run()
        flow_run_id = flow_run.id
        flow_run.state.is_cancelled.return_value = True
        flow_run.state.is_final.return_value = True

        client = MagicMock()
        client.read_flow_run = AsyncMock(return_value=flow_run)

        process_manager = MagicMock()
        process_manager.get.return_value = _make_process_handle()
        process_manager.kill = AsyncMock()

        state_proposer = MagicMock()
        state_proposer.propose_cancelled = AsyncMock()

        event_emitter = MagicMock()
        event_emitter.get_flow_and_deployment = AsyncMock(return_value=(None, None))
        event_emitter.emit_flow_run_cancelled = AsyncMock(
            side_effect=OSError("events websocket still down")
        )

        mgr = _make_manager(
            process_manager=process_manager,
            state_proposer=state_proposer,
            event_emitter=event_emitter,
            client=client,
        )

        sibling_done = False
        release_sibling = asyncio.Event()

        async def sibling_task() -> None:
            nonlocal sibling_done
            await release_sibling.wait()
            sibling_done = True

        async with anyio.create_task_group() as tg:
            tg.start_soon(sibling_task)
            tg.start_soon(mgr.cancel_by_id, flow_run_id)
            await asyncio.sleep(0.05)
            release_sibling.set()

        assert sibling_done is True
        process_manager.kill.assert_awaited_once_with(flow_run_id, grace_seconds=30.0)
        state_proposer.propose_cancelled.assert_awaited_once()
        event_emitter.emit_flow_run_cancelled.assert_awaited_once()

    async def test_runner_cancel_run_allows_replacement_process_while_previous_lookup_finishes(
        self,
    ):
        """If a replacement process registers for the same flow run while the previous
        attempt's cancellation lookup is still finishing, Runner._cancel_run must NOT
        drop the replacement process's cancellation.
        """
        from prefect.runner.runner import Runner

        flow_run = _make_flow_run()
        flow_run_id = flow_run.id
        handle_1 = _make_process_handle(pid=1001)
        handle_2 = _make_process_handle(pid=2002)
        current_handle = [handle_1]

        first_lookup_started = asyncio.Event()
        release_first_lookup = asyncio.Event()
        lookup_calls = 0

        async def read_flow_run(run_id):
            nonlocal lookup_calls
            lookup_calls += 1
            if lookup_calls == 1:
                first_lookup_started.set()
                await release_first_lookup.wait()
            return flow_run

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=read_flow_run)

        process_manager = MagicMock()
        process_manager.get.side_effect = lambda _id: current_handle[0]
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)
        mgr._finalize_cancelled_state = AsyncMock(return_value=True)

        runner = Runner()
        runner._process_manager = process_manager
        runner._cancellation_manager = mgr

        first_cancel = asyncio.create_task(runner._cancel_run(flow_run_id))
        await asyncio.wait_for(first_lookup_started.wait(), timeout=2.0)

        # Register a replacement process while the first cancellation lookup is
        # still finishing (without notifying removal yet to exercise the exact
        # overlap window).
        current_handle[0] = handle_2

        # A cancellation for the replacement process must proceed rather than
        # being dropped by a flow_run_id-only guard.
        await asyncio.wait_for(runner._cancel_run(flow_run_id), timeout=2.0)
        assert process_manager.kill.await_count == 1

        # Let the first lookup finish; it must see that handle_1 was replaced
        # and NOT kill handle_2 a second time.
        release_first_lookup.set()
        await asyncio.wait_for(first_cancel, timeout=2.0)
        assert process_manager.kill.await_count == 1

    async def test_cancel_by_id_deduplicates_same_handle_and_allows_replacement_process(
        self,
    ):
        """Calling CancellationManager.cancel_by_id directly (e.g. from
        FlowRunExecutor) must deduplicate concurrent requests for the same
        ProcessHandle while still allowing a replacement ProcessHandle to be
        cancelled while the earlier lookup finishes.
        """
        flow_run = _make_flow_run()
        flow_run_id = flow_run.id
        handle_1 = _make_process_handle(pid=1001)
        handle_2 = _make_process_handle(pid=2002)
        current_handle = [handle_1]

        first_lookup_started = asyncio.Event()
        release_first_lookup = asyncio.Event()
        lookup_calls = 0

        async def read_flow_run(run_id):
            nonlocal lookup_calls
            lookup_calls += 1
            if lookup_calls == 1:
                first_lookup_started.set()
                await release_first_lookup.wait()
            return flow_run

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=read_flow_run)

        process_manager = MagicMock()
        process_manager.get.side_effect = lambda _id: current_handle[0]
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)
        mgr._finalize_cancelled_state = AsyncMock(return_value=True)

        first_cancel = asyncio.create_task(mgr.cancel_by_id(flow_run_id))
        await asyncio.wait_for(first_lookup_started.wait(), timeout=2.0)

        # A duplicate cancel_by_id for the same ProcessHandle must be dropped
        # without starting a second lookup.
        await asyncio.wait_for(mgr.cancel_by_id(flow_run_id), timeout=2.0)
        assert lookup_calls == 1

        # Once a replacement ProcessHandle registers, its cancellation must
        # proceed immediately even while the first lookup is still finishing.
        current_handle[0] = handle_2
        await asyncio.wait_for(mgr.cancel_by_id(flow_run_id), timeout=2.0)
        assert lookup_calls == 2
        assert process_manager.kill.await_count == 1

        # Releasing the first lookup must not kill the replacement process.
        release_first_lookup.set()
        await asyncio.wait_for(first_cancel, timeout=2.0)
        assert process_manager.kill.await_count == 1

    async def test_cancel_all_takes_over_pending_cancel_by_id_lookup(self):
        """If an observer-triggered cancel_by_id() is waiting on a transient
        lookup retry (e.g. Retry-After: 600), cancel_all() during shutdown must
        still cancel the process instead of being blocked by the pending lookup.
        """
        flow_run = _make_flow_run()
        flow_run_id = flow_run.id
        handle = _make_process_handle(pid=1001)
        request = httpx2.Request("GET", f"http://test/api/flow_runs/{flow_run_id}")
        rate_limited = httpx2.HTTPStatusError(
            "too many requests",
            request=request,
            response=httpx2.Response(
                429, headers={"Retry-After": "600"}, request=request
            ),
        )

        first_attempt_failed = asyncio.Event()
        calls = 0

        async def read_flow_run(run_id):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_attempt_failed.set()
                raise rate_limited
            return flow_run

        client = MagicMock()
        client.read_flow_run = AsyncMock(side_effect=read_flow_run)

        process_manager = MagicMock()
        process_manager.flow_run_ids.return_value = [flow_run_id]
        process_manager.get.return_value = handle
        process_manager.kill = AsyncMock()

        mgr = _make_manager(process_manager=process_manager, client=client)
        mgr._finalize_cancelled_state = AsyncMock(return_value=True)

        pending_lookup = asyncio.create_task(mgr.cancel_by_id(flow_run_id))
        await asyncio.wait_for(first_attempt_failed.wait(), timeout=2.0)
        await asyncio.sleep(0.02)

        # Shutdown cancel_all() fetches the flow run and cancels it immediately,
        # waking and superseding the sleeping cancel_by_id() lookup.
        await asyncio.wait_for(mgr.cancel_all(), timeout=2.0)
        await asyncio.wait_for(pending_lookup, timeout=2.0)

        process_manager.kill.assert_awaited_once_with(flow_run_id, grace_seconds=30.0)
