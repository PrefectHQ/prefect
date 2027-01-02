from __future__ import annotations

import os
import sys
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from types import ModuleType
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol
from uuid import uuid4

from prefect._internal.concurrency.api import create_call, from_async
from prefect._internal.engine import get_hook_name, resolve_flow_hook_arguments
from prefect.flows import Flow, load_flow_from_entrypoint
from prefect.logging.loggers import flow_run_logger
from prefect.utilities.asyncutils import is_async_fn, run_sync_in_worker_thread
from prefect.utilities.filesystem import relative_path_to_current_platform
from prefect.utilities.importtools import use_import_root

if TYPE_CHECKING:
    from prefect.client.orchestration import PrefectClient
    from prefect.client.schemas.objects import FlowRun
    from prefect.runner._deployment_registry import DeploymentRegistry
    from prefect.states import State


class FlowRunHookRunner(Protocol):
    async def run_cancellation_hooks(self, flow_run: FlowRun, state: State) -> None: ...

    async def run_crashed_hooks(self, flow_run: FlowRun, state: State) -> None: ...


async def _run_hooks(
    hooks: list[Any],
    flow_run: FlowRun,
    flow: Flow[..., Any],
    state: State,
) -> None:
    """Execute hooks sequentially. Log ERROR on failure and continue to remaining hooks."""
    logger = flow_run_logger(flow_run, flow)
    for hook in hooks:
        hook_name = get_hook_name(hook)
        try:
            logger.info(
                "Running hook %r in response to entering state %r",
                hook_name,
                state.name,
            )
            args, kwargs = resolve_flow_hook_arguments(hook, flow, flow_run, state)
            if is_async_fn(hook):
                await hook(*args, **kwargs)
            else:
                await from_async.call_in_new_thread(create_call(hook, *args, **kwargs))
        except Exception:
            logger.error(
                "An error was encountered while running hook %r",
                hook_name,
                exc_info=True,
            )
        else:
            logger.info("Hook %r finished running successfully", hook_name)


class HookRunner:
    """Executes on_cancellation and on_crashed hooks via an injected flow resolver.

    Stateless service — no `__aenter__`/`__aexit__`. Dependencies injected
    via keyword-only constructor arguments.
    """

    def __init__(
        self,
        *,
        resolve_flow: Callable[[FlowRun], Awaitable[Flow[Any, Any]]],
    ) -> None:
        self._resolve_flow = resolve_flow

    @asynccontextmanager
    async def _flow_for_hooks(
        self, flow_run: FlowRun
    ) -> AsyncGenerator[Flow[Any, Any], None]:
        """Keep the flow's import context available until its hooks finish."""
        yield await self._resolve_flow(flow_run)

    async def run_cancellation_hooks(self, flow_run: FlowRun, state: State) -> None:
        """Run on_cancellation hooks. No-op if state is not cancelling.
        Swallows flow resolution errors with a WARNING log."""
        if not state.is_cancelling():
            return
        try:
            async with self._flow_for_hooks(flow_run) as flow:
                hooks = flow.on_cancellation_hooks or []
                await _run_hooks(hooks, flow_run, flow, state)
        except Exception:
            flow_run_logger(flow_run).warning(
                "Runner failed to retrieve flow to execute on_cancellation hooks"
                " for flow run %r.",
                flow_run.id,
                exc_info=True,
            )

    async def run_crashed_hooks(self, flow_run: FlowRun, state: State) -> None:
        """Run on_crashed hooks. No-op if state is not crashed.
        Swallows flow resolution errors with a WARNING log."""
        if not state.is_crashed():
            return
        try:
            async with self._flow_for_hooks(flow_run) as flow:
                hooks = flow.on_crashed_hooks or []
                await _run_hooks(hooks, flow_run, flow, state)
        except Exception:
            flow_run_logger(flow_run).warning(
                "Runner failed to retrieve flow to execute on_crashed hooks"
                " for flow run %r.",
                flow_run.id,
                exc_info=True,
            )


def _load_checkout_flow(entrypoint: str, root: str) -> Flow[Any, Any]:
    with use_import_root(root):
        return load_flow_from_entrypoint(entrypoint)


@contextmanager
def _checkout_imports(roots: list[str]) -> Generator[None, None, None]:
    sys.path[:0] = roots
    try:
        yield
    finally:
        for root in roots:
            if root in sys.path:
                sys.path.remove(root)


class ServedHookRunner(HookRunner):
    """Resolve served flows without copying the checkout over the user's cwd."""

    def __init__(
        self,
        *,
        registry: DeploymentRegistry,
        client: PrefectClient,
        resolve_flow: Callable[[FlowRun], Awaitable[Flow[Any, Any]]],
    ) -> None:
        super().__init__(resolve_flow=resolve_flow)
        self._registry = registry
        self._client = client

    @asynccontextmanager
    async def _flow_for_hooks(
        self, flow_run: FlowRun
    ) -> AsyncGenerator[Flow[Any, Any], None]:
        deployment_id = flow_run.deployment_id
        if deployment_id is not None:
            flow = self._registry.get_flow(deployment_id)
            if flow is not None:
                yield flow
                return

        storage = self._registry.get_storage(deployment_id) if deployment_id else None
        if deployment_id is None or storage is None:
            yield await self._resolve_flow(flow_run)
            return

        deployment = await self._client.read_deployment(deployment_id)
        entrypoint = deployment.entrypoint
        if not entrypoint:
            raise ValueError(f"Deployment {deployment_id} has no entrypoint")

        directory = storage.destination
        # The engine starts with the checkout as its working directory.
        roots = [str(directory)]
        roots.extend(
            str(directory / path)
            for path in os.environ.get("PYTHONPATH", "").split(os.pathsep)
            if path
        )
        if ":" in entrypoint:
            script, obj = entrypoint.rsplit(":", 1)
            path = directory / relative_path_to_current_platform(script)
            with _checkout_imports([str(path.resolve().parent), *roots]):
                yield await run_sync_in_worker_thread(
                    _load_checkout_flow, f"{path}:{obj}", str(directory)
                )
            return

        # Registration can cache the module from a temporary checkout.
        # Keep a private package for relative imports, but don't shadow
        # other callbacks' absolute imports while this callback awaits.
        name = f"__prefect_hooks_{uuid4().hex}"
        package = ModuleType(name)
        package.__path__ = roots
        sys.modules[name] = package
        try:
            with _checkout_imports(roots):
                flow = await run_sync_in_worker_thread(
                    _load_checkout_flow, f"{name}.{entrypoint}", str(directory)
                )
            yield flow
        finally:
            for key in tuple(sys.modules):
                if key == name or key.startswith(f"{name}."):
                    sys.modules.pop(key, None)
