from __future__ import annotations

import asyncio
import logging
import sys
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from prefect import flows as flows_mod
from prefect.flows import load_flow_from_flow_run
from prefect.runner._deployment_registry import DeploymentRegistry
from prefect.runner._hook_runner import HookRunner, ServedHookRunner, _run_hooks
from prefect.runner.storage import LocalStorage

pytestmark = pytest.mark.clear_db


def _make_flow_run():
    flow_run = MagicMock()
    flow_run.id = uuid4()
    flow_run.name = "test-flow-run"
    return flow_run


def _make_state(name="Running", is_cancelling=False, is_crashed=False):
    state = MagicMock()
    state.name = name
    state.is_cancelling.return_value = is_cancelling
    state.is_crashed.return_value = is_crashed
    return state


def _make_flow(on_cancellation_hooks=None, on_crashed_hooks=None):
    flow = MagicMock()
    flow.name = "test-flow"
    flow.on_cancellation_hooks = on_cancellation_hooks
    flow.on_crashed_hooks = on_crashed_hooks
    return flow


class TestRunHooks:
    async def test_run_hooks_empty_list_is_noop(self, caplog):
        flow_run = _make_flow_run()
        flow = _make_flow()
        state = _make_state()

        with caplog.at_level(logging.INFO, logger="prefect.flow_runs"):
            await _run_hooks([], flow_run, flow, state)

        assert caplog.text == ""

    async def test_run_hooks_async_hook_is_awaited(self):
        flow_run = _make_flow_run()
        flow = _make_flow()
        state = _make_state(name="Cancelling")
        async_hook = AsyncMock()
        async_hook.__name__ = "my_async_hook"

        await _run_hooks([async_hook], flow_run, flow, state)

        async_hook.assert_awaited_once_with(flow, flow_run, state)

    async def test_run_hooks_sync_hook_runs_in_thread(self):
        captured: dict[str, object] = {}

        def my_sync_hook(flow, flow_run, state):
            captured["flow"] = flow
            captured["flow_run"] = flow_run
            captured["state"] = state

        flow_run = _make_flow_run()
        flow = _make_flow()
        state = _make_state(name="Crashed")

        await _run_hooks([my_sync_hook], flow_run, flow, state)

        assert captured["flow"] is flow
        assert captured["flow_run"] is flow_run
        assert captured["state"] is state

    @pytest.mark.parametrize(
        "signature",
        [
            "alternate_names",
            "documented_run_name",
            "keyword_only",
            "reordered_names",
            "async_keyword_only",
        ],
    )
    async def test_run_hooks_passes_flow_flow_run_and_state_to_each_signature(
        self, signature
    ):
        received: list[tuple[object, object, object]] = []

        def alternate_names(flow_, run, state_):
            received.append((flow_, run, state_))

        def documented_run_name(flow, run, state):
            received.append((flow, run, state))

        def keyword_only(*, flow, flow_run, state):
            received.append((flow, flow_run, state))

        def reordered_names(state, flow, flow_run):
            received.append((flow, flow_run, state))

        async def async_keyword_only(*, flow, flow_run, state):
            received.append((flow, flow_run, state))

        hooks = {
            hook.__name__: hook
            for hook in (
                alternate_names,
                documented_run_name,
                keyword_only,
                reordered_names,
                async_keyword_only,
            )
        }
        hook = hooks[signature]
        flow_run = _make_flow_run()
        flow = _make_flow()
        state = _make_state(name="Crashed")

        await _run_hooks([hook], flow_run, flow, state)

        assert received == [(flow, flow_run, state)]

    async def test_run_hooks_runs_a_hook_that_raises_type_error_once(self, caplog):
        calls: list[object] = []

        def hook(flow, flow_run, state):
            calls.append(state)
            raise TypeError("raised inside the hook")

        with caplog.at_level(logging.ERROR, logger="prefect.flow_runs"):
            await _run_hooks([hook], _make_flow_run(), _make_flow(), _make_state())

        assert len(calls) == 1
        assert "raised inside the hook" in caplog.text

    async def test_run_hooks_does_not_call_a_hook_with_an_incompatible_signature(
        self, caplog
    ):
        calls: list[object] = []

        def hook(flow, flow_run):
            calls.append(flow_run)

        with caplog.at_level(logging.ERROR, logger="prefect.flow_runs"):
            await _run_hooks([hook], _make_flow_run(), _make_flow(), _make_state())

        assert calls == []
        assert "must accept the flow, the flow run and the state" in caplog.text

    async def test_run_hooks_logs_hook_name_on_start(self, caplog):
        flow_run = _make_flow_run()
        flow = _make_flow()
        state = _make_state(name="Cancelling")
        async_hook = AsyncMock()
        async_hook.__name__ = "on_cancel_hook"

        with caplog.at_level(logging.INFO, logger="prefect.flow_runs"):
            await _run_hooks([async_hook], flow_run, flow, state)

        assert "on_cancel_hook" in caplog.text
        assert "Cancelling" in caplog.text

    async def test_run_hooks_hook_failure_logs_error_and_continues(self, caplog):
        flow_run = _make_flow_run()
        flow = _make_flow()
        state = _make_state(name="Crashed")

        failing_hook = AsyncMock(side_effect=RuntimeError("boom"))
        failing_hook.__name__ = "bad_hook"
        second_hook = AsyncMock()
        second_hook.__name__ = "good_hook"

        with caplog.at_level(logging.ERROR, logger="prefect.flow_runs"):
            await _run_hooks([failing_hook, second_hook], flow_run, flow, state)

        assert "bad_hook" in caplog.text
        second_hook.assert_awaited_once_with(flow, flow_run, state)

    async def test_run_hooks_successful_hook_logs_finished(self, caplog):
        flow_run = _make_flow_run()
        flow = _make_flow()
        state = _make_state(name="Cancelling")
        async_hook = AsyncMock()
        async_hook.__name__ = "my_hook"

        with caplog.at_level(logging.INFO, logger="prefect.flow_runs"):
            await _run_hooks([async_hook], flow_run, flow, state)

        assert "finished running successfully" in caplog.text


class TestHookRunnerRunCancellationHooks:
    async def test_run_cancellation_hooks_noop_when_not_cancelling(self):
        resolve_flow = AsyncMock()
        runner = HookRunner(resolve_flow=resolve_flow)
        flow_run = _make_flow_run()
        state = _make_state(is_cancelling=False)

        await runner.run_cancellation_hooks(flow_run, state)

        resolve_flow.assert_not_awaited()

    async def test_run_cancellation_hooks_resolves_and_runs(self):
        async_hook = AsyncMock()
        async_hook.__name__ = "cancel_hook"
        flow = _make_flow(on_cancellation_hooks=[async_hook])
        resolve_flow = AsyncMock(return_value=flow)
        runner = HookRunner(resolve_flow=resolve_flow)
        flow_run = _make_flow_run()
        state = _make_state(name="Cancelling", is_cancelling=True)

        await runner.run_cancellation_hooks(flow_run, state)

        resolve_flow.assert_awaited_once_with(flow_run)
        async_hook.assert_awaited_once_with(flow, flow_run, state)

    async def test_run_cancellation_hooks_resolution_failure_logs_warning(self, caplog):
        resolve_flow = AsyncMock(side_effect=ValueError("cannot resolve"))
        runner = HookRunner(resolve_flow=resolve_flow)
        flow_run = _make_flow_run()
        state = _make_state(is_cancelling=True)

        with caplog.at_level(logging.WARNING, logger="prefect.flow_runs"):
            await runner.run_cancellation_hooks(flow_run, state)

        assert "on_cancellation hooks" in caplog.text

    async def test_run_cancellation_hooks_empty_hooks(self):
        flow = _make_flow(on_cancellation_hooks=[])
        resolve_flow = AsyncMock(return_value=flow)
        runner = HookRunner(resolve_flow=resolve_flow)
        flow_run = _make_flow_run()
        state = _make_state(is_cancelling=True)

        await runner.run_cancellation_hooks(flow_run, state)

        resolve_flow.assert_awaited_once_with(flow_run)


class TestHookRunnerRunCrashedHooks:
    async def test_run_crashed_hooks_noop_when_not_crashed(self):
        resolve_flow = AsyncMock()
        runner = HookRunner(resolve_flow=resolve_flow)
        flow_run = _make_flow_run()
        state = _make_state(is_crashed=False)

        await runner.run_crashed_hooks(flow_run, state)

        resolve_flow.assert_not_awaited()

    async def test_run_crashed_hooks_resolves_and_runs(self):
        async_hook = AsyncMock()
        async_hook.__name__ = "crashed_hook"
        flow = _make_flow(on_crashed_hooks=[async_hook])
        resolve_flow = AsyncMock(return_value=flow)
        runner = HookRunner(resolve_flow=resolve_flow)
        flow_run = _make_flow_run()
        state = _make_state(name="Crashed", is_crashed=True)

        await runner.run_crashed_hooks(flow_run, state)

        resolve_flow.assert_awaited_once_with(flow_run)
        async_hook.assert_awaited_once_with(flow, flow_run, state)

    async def test_run_crashed_hooks_resolution_failure_logs_warning(self, caplog):
        resolve_flow = AsyncMock(side_effect=ValueError("cannot resolve"))
        runner = HookRunner(resolve_flow=resolve_flow)
        flow_run = _make_flow_run()
        state = _make_state(is_crashed=True)

        with caplog.at_level(logging.WARNING, logger="prefect.flow_runs"):
            await runner.run_crashed_hooks(flow_run, state)

        assert "on_crashed hooks" in caplog.text


class TestRunnerResolveFlowForHooksRegression:
    """Regression tests for https://github.com/PrefectHQ/prefect/issues/22175.

    The `_resolve_flow_for_hooks` closure built in `Runner.__aenter__`
    previously passed `self._client` as a positional argument to
    `load_flow_from_flow_run` (decorated with `@client_injector`).
    The decorator unconditionally prepends its own client, shifting all
    args so `flow_run` receives a `PrefectClient` instead of a
    `FlowRun`, causing `AttributeError`.
    """

    async def test_crashed_hooks_fire_with_runner_resolve_closure(self):
        """The fixed closure omits self._client so @client_injector
        injects the client and the positional args stay correct."""
        crashed_hook = AsyncMock()
        crashed_hook.__name__ = "on_crashed_hook"
        flow = _make_flow(on_crashed_hooks=[crashed_hook])

        flow_run = _make_flow_run()
        flow_run.deployment_id = uuid4()
        state = _make_state(name="Crashed", is_crashed=True)

        mock_load = AsyncMock(return_value=flow)

        with patch.object(flows_mod, "load_flow_from_flow_run", mock_load):
            # Reproduce the fixed Runner closure pattern: no explicit client
            async def resolve_flow(fr):
                return await flows_mod.load_flow_from_flow_run(
                    fr, storage_base_path="/tmp"
                )

            runner = HookRunner(resolve_flow=resolve_flow)
            await runner.run_crashed_hooks(flow_run, state)

        mock_load.assert_awaited_once_with(flow_run, storage_base_path="/tmp")
        crashed_hook.assert_awaited_once_with(flow, flow_run, state)

    async def test_explicit_client_positional_arg_breaks_crashed_hooks(self, caplog):
        """Demonstrate the original bug: passing a client as the first positional
        arg to load_flow_from_flow_run causes @client_injector to shift the
        flow_run into the wrong parameter, triggering AttributeError."""
        flow_run = _make_flow_run()
        state = _make_state(name="Crashed", is_crashed=True)

        fake_client = MagicMock()

        with patch(
            "prefect.client.utilities.get_or_create_client",
            return_value=(MagicMock(), True),
        ):
            # Reproduce the OLD (broken) Runner pattern — double client
            async def resolve_flow(fr):
                return await load_flow_from_flow_run(fake_client, fr)

            runner = HookRunner(resolve_flow=resolve_flow)

            with caplog.at_level(logging.WARNING, logger="prefect.flow_runs"):
                await runner.run_crashed_hooks(flow_run, state)

        assert "on_crashed hooks" in caplog.text


class TestCancellationHooksWithClientInjector:
    """Regression tests for https://github.com/PrefectHQ/prefect/issues/12714.

    The CLI `prefect flow-run execute` code path passes
    `load_flow_from_flow_run` (decorated with `@client_injector`) as the
    `resolve_flow` callback.  A previous bug passed the client explicitly as a
    positional argument::

        resolve_flow=lambda fr: load_flow_from_flow_run(ctx.client, fr)

    Because `@client_injector` already prepends a client, the explicit client
    ended up in the `flow_run` parameter, causing
    `AttributeError: 'PrefectClient' object has no attribute 'deployment_id'`.

    The fix uses a keyword argument instead::

        resolve_flow=lambda fr: load_flow_from_flow_run(flow_run=fr)
    """

    async def test_cancellation_hooks_fire_with_client_injected_resolver(self):
        """End-to-end: the fixed CLI lambda correctly passes the flow_run
        to `load_flow_from_flow_run`, the `@client_injector` decorator
        injects the client, and the cancellation hook fires."""
        cancel_hook = AsyncMock()
        cancel_hook.__name__ = "on_cancel"
        flow = _make_flow(on_cancellation_hooks=[cancel_hook])

        flow_run = _make_flow_run()
        flow_run.deployment_id = uuid4()
        state = _make_state(name="Cancelling", is_cancelling=True)

        # Replace the entire decorated load_flow_from_flow_run with a mock
        # so we don't hit real deployment lookup, but still exercise the
        # lambda wiring that caused the original bug.
        mock_load = AsyncMock(return_value=flow)

        with patch.object(flows_mod, "load_flow_from_flow_run", mock_load):
            # Reproduce the fixed CLI pattern: keyword-only flow_run
            async def resolve_flow(fr):
                return await flows_mod.load_flow_from_flow_run(flow_run=fr)

            runner = HookRunner(resolve_flow=resolve_flow)
            await runner.run_cancellation_hooks(flow_run, state)

        mock_load.assert_awaited_once_with(flow_run=flow_run)
        cancel_hook.assert_awaited_once_with(flow, flow_run, state)

    async def test_explicit_client_positional_arg_causes_misrouted_flow_run(
        self, caplog
    ):
        """Demonstrate the original bug: passing the client as a positional arg
        to `load_flow_from_flow_run` causes it to land in `flow_run`,
        triggering an AttributeError on `deployment_id`.

        HookRunner swallows the exception and logs a warning, so we verify
        that the warning is produced (meaning the hook could NOT run).
        """
        flow_run = _make_flow_run()
        state = _make_state(name="Cancelling", is_cancelling=True)

        fake_client = MagicMock()  # stands in for ctx.client

        with patch(
            "prefect.client.utilities.get_or_create_client",
            return_value=(MagicMock(), True),
        ):
            # Reproduce the OLD (broken) pattern — double client
            async def resolve_flow(fr):
                return await load_flow_from_flow_run(fake_client, fr)

            runner = HookRunner(resolve_flow=resolve_flow)

            # The injected client becomes the first arg (client param),
            # fake_client lands in flow_run, real flow_run lands in
            # ignore_storage.  Accessing deployment_id on fake_client
            # inside load_flow_from_flow_run triggers an error which
            # HookRunner catches and logs as a warning.
            with caplog.at_level(logging.WARNING, logger="prefect.flow_runs"):
                await runner.run_cancellation_hooks(flow_run, state)

        assert "on_cancellation hooks" in caplog.text


@pytest.mark.parametrize(
    "entrypoint", ["stored.example", "src/stored.py:example", "linked.py:example"]
)
async def test_served_hook_uses_checkout_import_roots(
    tmp_path, monkeypatch, entrypoint
):
    """The engine starts in the checkout, so PYTHONPATH=src refers to its src."""
    launch = tmp_path / "launch"
    launch.mkdir()
    monkeypatch.chdir(launch)
    (launch / "checkout_helper.py").write_text("MARKER = 'wrong'")
    source = tmp_path / "src"
    source.mkdir()
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(sys.modules, "checkout_helper", None)
    del sys.modules["checkout_helper"]
    (tmp_path / "checkout_helper.py").write_text("MARKER = 'notified'")
    dependency = "from checkout_helper import MARKER\n"
    notify = "def notify(flow, flow_run, state):\n"
    hook = notify + "    " + dependency if ":" in entrypoint else dependency + notify
    (source / "stored.py").write_text(
        "from pathlib import Path\n"
        "from prefect import flow\n"
        + hook
        + "    Path(__file__).resolve().with_name(MARKER).touch()\n"
        "@flow(on_crashed=[notify])\n"
        "def example(): pass\n"
    )
    if entrypoint == "linked.py:example":
        (tmp_path / "linked.py").symlink_to(source / "stored.py")
        (tmp_path / "checkout_helper.py").rename(source / "checkout_helper.py")
        monkeypatch.delenv("PYTHONPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONPATH", "src")
    run = _make_flow_run()
    run.deployment_id = uuid4()
    registry = DeploymentRegistry()
    registry.register_storage(run.deployment_id, LocalStorage(str(tmp_path)))
    client = AsyncMock()
    client.read_deployment.return_value.entrypoint = entrypoint
    runner = ServedHookRunner(
        registry=registry, client=client, resolve_flow=AsyncMock()
    )

    await runner.run_crashed_hooks(run, _make_state(name="Crashed", is_crashed=True))

    assert (source / "notified").exists()


async def test_waiting_hook_does_not_shadow_another_modules_absolute_import(
    tmp_path, monkeypatch
):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "served_dependency.py").write_text("VALUE = 'ambient'")
    (second / "served_dependency.py").write_text("VALUE = 'shadowed'")
    monkeypatch.setitem(sys.modules, "served_dependency", None)
    del sys.modules["served_dependency"]
    registry = DeploymentRegistry()
    runs = [_make_flow_run(), _make_flow_run()]
    for run, directory in zip(runs, (first, second)):
        run.deployment_id = uuid4()
        registry.register_storage(run.deployment_id, LocalStorage(str(directory)))
        (directory / "served.py").write_text(
            "from prefect import flow\n"
            "async def notify(flow, flow_run, state):\n"
            "    await flow_run.wait_for_other_hook()\n"
            "    from served_dependency import VALUE\n"
            "    flow_run.result = VALUE\n"
            "@flow(on_crashed=[notify])\n"
            "def example(): pass\n"
        )
    client = AsyncMock()
    client.read_deployment.return_value.entrypoint = "served.example"
    runner = ServedHookRunner(
        registry=registry, client=client, resolve_flow=AsyncMock()
    )
    state = _make_state(name="Crashed", is_crashed=True)
    ready = asyncio.Event()
    release = asyncio.Event()

    async def wait():
        ready.set()
        await release.wait()

    runs[0].wait_for_other_hook = AsyncMock()
    runs[1].wait_for_other_hook = wait
    other = asyncio.create_task(runner.run_crashed_hooks(runs[1], state))
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        await runner.run_crashed_hooks(runs[0], state)
    finally:
        release.set()
        await other
    assert runs[0].result == "ambient"
