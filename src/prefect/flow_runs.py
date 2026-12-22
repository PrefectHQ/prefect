from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    Type,
    TypeVar,
    overload,
)
from uuid import UUID, uuid4

import anyio

from prefect._flow_run_suspension import mark_flow_run_suspension_requested
from prefect._internal.compatibility.async_dispatch import async_dispatch
from prefect.client.orchestration import PrefectClient, get_client
from prefect.client.schemas import FlowRun
from prefect.client.schemas.objects import (
    State,
    StateType,
)
from prefect.client.schemas.responses import SetStateStatus
from prefect.client.utilities import inject_client
from prefect.context import (
    FlowRunContext,
    TaskRunContext,
)
from prefect.events.clients import get_events_subscriber
from prefect.events.filters import EventFilter, EventNameFilter, EventResourceFilter
from prefect.exceptions import (
    Abort,
    FlowPauseTimeout,
    FlowRunWaitTimeout,
    NotPausedError,
    Pause,
)
from prefect.input import keyset_from_paused_state
from prefect.input.run_input import run_input_subclass_from_type
from prefect.logging import get_logger
from prefect.logging.loggers import (
    get_run_logger,
)
from prefect.states import (
    Paused,
    Suspended,
)
from prefect.utilities.engine import (
    propose_state,
    propose_state_sync,
)

if TYPE_CHECKING:
    from prefect.client.orchestration import PrefectClient


@inject_client
async def wait_for_flow_run(
    flow_run_id: UUID,
    timeout: int | None = 10800,
    poll_interval: int | None = None,
    client: "PrefectClient | None" = None,
    log_states: bool = False,
) -> FlowRun:
    """
    Waits for the prefect flow run to finish and returns the FlowRun

    Args:
        flow_run_id: The flow run ID for the flow run to wait for.
        timeout: The wait timeout in seconds. Defaults to 10800 (3 hours).
        poll_interval: Deprecated; polling is no longer used to wait for flow runs.
        client: Optional Prefect client. If not provided, one will be injected.
        log_states: If True, log state changes. Defaults to False.

    Returns:
        FlowRun: The finished flow run.

    Raises:
        prefect.exceptions.FlowWaitTimeout: If flow run goes over the timeout.

    Examples:
        Create a flow run for a deployment and wait for it to finish:
            ```python
            import asyncio

            from prefect.client.orchestration import get_client
            from prefect.flow_runs import wait_for_flow_run

            async def main():
                async with get_client() as client:
                    flow_run = await client.create_flow_run_from_deployment(deployment_id="my-deployment-id")
                    flow_run = await wait_for_flow_run(flow_run_id=flow_run.id)
                    print(flow_run.state)

            if __name__ == "__main__":
                asyncio.run(main())

            ```

        Trigger multiple flow runs and wait for them to finish:
            ```python
            import asyncio

            from prefect.client.orchestration import get_client
            from prefect.flow_runs import wait_for_flow_run

            async def main(num_runs: int):
                async with get_client() as client:
                    flow_runs = [
                        await client.create_flow_run_from_deployment(deployment_id="my-deployment-id")
                        for _
                        in range(num_runs)
                    ]
                    coros = [wait_for_flow_run(flow_run_id=flow_run.id) for flow_run in flow_runs]
                    finished_flow_runs = await asyncio.gather(*coros)
                    print([flow_run.state for flow_run in finished_flow_runs])

            if __name__ == "__main__":
                asyncio.run(main(num_runs=10))

            ```
    """
    if poll_interval is not None:
        get_logger().warning(
            "The `poll_interval` argument is deprecated and will be removed in a future release. "
        )

    assert client is not None, "Client injection failed"
    logger = get_logger()

    event_filter = EventFilter(
        event=EventNameFilter(prefix=["prefect.flow-run"]),
        resource=EventResourceFilter(id=[f"prefect.flow-run.{flow_run_id}"]),
    )

    with anyio.move_on_after(timeout):
        received_final_event = False
        async with get_events_subscriber(filter=event_filter) as subscriber:
            flow_run = await client.read_flow_run(flow_run_id)
            if flow_run.state and flow_run.state.is_final():
                if log_states:
                    logger.info(f"Flow run is in state {flow_run.state.name!r}")
                return flow_run

            async for event in subscriber:
                if not (state_type := event.resource.get("prefect.state-type")):
                    logger.debug(f"Received {event.event!r} event")
                    continue
                state_type = StateType(state_type)
                state = State(type=state_type)

                if log_states:
                    logger.info(f"Flow run is in state {state.name!r}")

                if state.is_final():
                    received_final_event = True
                    break

        if received_final_event:
            # A final state event can be delivered before the state change is
            # visible to API reads, so read until the run reports a final state
            poll_delay = 0.1
            while True:
                flow_run = await client.read_flow_run(flow_run_id)
                if flow_run.state and flow_run.state.is_final():
                    return flow_run
                await anyio.sleep(poll_delay)
                poll_delay = min(poll_delay * 2, 5)

    raise FlowRunWaitTimeout(
        f"Flow run with ID {flow_run_id} exceeded watch timeout of {timeout} seconds"
    )


R = TypeVar("R")
T = TypeVar("T")


@overload
async def apause_flow_run(
    wait_for_input: None = None,
    timeout: int = 3600,
    poll_interval: int = 10,
    key: str | None = None,
) -> None: ...


@overload
async def apause_flow_run(
    wait_for_input: Type[T],
    timeout: int = 3600,
    poll_interval: int = 10,
    key: str | None = None,
) -> T: ...


async def apause_flow_run(
    wait_for_input: Type[T] | None = None,
    timeout: int = 3600,
    poll_interval: int = 10,
    key: str | None = None,
) -> T | None:
    """
    Pauses the current flow run by blocking execution until resumed.

    This is the async version of `pause_flow_run`.

    When called within a flow run, execution will block and no downstream tasks will
    run until the flow is resumed. Task runs that have already started will continue
    running. A timeout parameter can be passed that will fail the flow run if it has not
    been resumed within the specified time.

    Args:
        timeout: the number of seconds to wait for the flow to be resumed before
            failing. Defaults to 1 hour (3600 seconds). If the pause timeout exceeds
            any configured flow-level timeout, the flow might fail even after resuming.
        poll_interval: The number of seconds between checking whether the flow has been
            resumed. Defaults to 10 seconds.
        key: An optional key to prevent calling pauses more than once. This defaults to
            the number of pauses observed by the flow so far, and prevents pauses that
            use the "reschedule" option from running the same pause twice. A custom key
            can be supplied for custom pausing behavior.
        wait_for_input: a subclass of `RunInput` or any type supported by
            Pydantic. If provided when the flow pauses, the flow will wait for the
            input to be provided before resuming. If the flow is resumed without
            providing the input, the flow will fail. If the flow is resumed with the
            input, the flow will resume and the input will be loaded and returned
            from this function.

    Example:
    ```python
    @task
    async def task_one():
        for i in range(3):
            await asyncio.sleep(1)

    @flow
    async def my_flow():
        terminal_state = await task_one(return_state=True)
        if terminal_state.type == StateType.COMPLETED:
            print("Task one succeeded! Pausing flow run..")
            await apause_flow_run(timeout=2)
        else:
            print("Task one failed. Skipping pause flow run..")
    ```

    """
    # Get the flow run context - this works even when called from within a task
    # since both FlowRunContext and TaskRunContext are independently active
    if timeout is not None and timeout < 0:
        raise ValueError(f"'timeout' must be a non-negative number, got {timeout}")
    context = FlowRunContext.get()
    if not context:
        raise RuntimeError("Flow runs can only be paused from within a flow run.")

    logger = get_run_logger(context=context)

    pause_counter = _observed_flow_pauses(context)
    pause_key = key or str(pause_counter)

    logger.info("Pausing flow, execution will continue when this flow run is resumed.")

    proposed_state = Paused(
        timeout_seconds=timeout, reschedule=False, pause_key=pause_key
    )

    if wait_for_input:
        wait_for_input = run_input_subclass_from_type(wait_for_input)
        run_input_keyset = keyset_from_paused_state(proposed_state)
        proposed_state.state_details.run_input_keyset = run_input_keyset

    async with get_client() as client:
        try:
            state = await propose_state(
                client=client,
                state=proposed_state,
                flow_run_id=context.flow_run.id,
            )
        except Abort as exc:
            # Aborted pause requests mean the pause is not allowed
            raise RuntimeError(f"Flow run cannot be paused: {exc}")

        if state.is_running():
            # The orchestrator rejected the paused state which means that this
            # pause has happened before (via reschedule) and the flow run has
            # been resumed.
            if wait_for_input:
                # The flow run wanted input, so we need to load it and return it
                # to the user.
                return await wait_for_input.aload(run_input_keyset)

            return

        if not state.is_paused():
            # If we receive anything but a PAUSED state, we are unable to continue
            raise RuntimeError(
                f"Flow run cannot be paused. Received non-paused state from API: {state}"
            )

        if wait_for_input:
            # We're now in a paused state and the flow run is waiting for input.
            # Save the schema of the users `RunInput` subclass, stored in
            # `wait_for_input`, so the UI can display the form and we can validate
            # the input when the flow is resumed.
            await wait_for_input.asave(run_input_keyset)

        # Otherwise, block and check for completion on an interval
        with anyio.move_on_after(timeout):
            # attempt to check if a flow has resumed at least once
            initial_sleep = min(timeout / 2, poll_interval)
            await anyio.sleep(initial_sleep)
            while True:
                flow_run = await client.read_flow_run(context.flow_run.id)
                if flow_run.state and flow_run.state.is_running():
                    logger.info("Resuming flow run execution!")
                    if wait_for_input:
                        return await wait_for_input.aload(run_input_keyset)
                    return
                await anyio.sleep(poll_interval)

        # check one last time before failing the flow
        flow_run = await client.read_flow_run(context.flow_run.id)
        if flow_run.state and flow_run.state.is_running():
            logger.info("Resuming flow run execution!")
            if wait_for_input:
                return await wait_for_input.aload(run_input_keyset)
            return

    raise FlowPauseTimeout("Flow run was paused and never resumed.")


@overload
def pause_flow_run(
    wait_for_input: None = None,
    timeout: int = 3600,
    poll_interval: int = 10,
    key: str | None = None,
) -> None: ...


@overload
def pause_flow_run(
    wait_for_input: Type[T],
    timeout: int = 3600,
    poll_interval: int = 10,
    key: str | None = None,
) -> T: ...


@async_dispatch(apause_flow_run)
def pause_flow_run(
    wait_for_input: Type[T] | None = None,
    timeout: int = 3600,
    poll_interval: int = 10,
    key: str | None = None,
) -> T | None:
    """
    Pauses the current flow run by blocking execution until resumed.

    This function will dispatch to `apause_flow_run` when called from an async context.

    When called within a flow run, execution will block and no downstream tasks will
    run until the flow is resumed. Task runs that have already started will continue
    running. A timeout parameter can be passed that will fail the flow run if it has not
    been resumed within the specified time.

    Args:
        timeout: the number of seconds to wait for the flow to be resumed before
            failing. Defaults to 1 hour (3600 seconds). If the pause timeout exceeds
            any configured flow-level timeout, the flow might fail even after resuming.
        poll_interval: The number of seconds between checking whether the flow has been
            resumed. Defaults to 10 seconds.
        key: An optional key to prevent calling pauses more than once. This defaults to
            the number of pauses observed by the flow so far, and prevents pauses that
            use the "reschedule" option from running the same pause twice. A custom key
            can be supplied for custom pausing behavior.
        wait_for_input: a subclass of `RunInput` or any type supported by
            Pydantic. If provided when the flow pauses, the flow will wait for the
            input to be provided before resuming. If the flow is resumed without
            providing the input, the flow will fail. If the flow is resumed with the
            input, the flow will resume and the input will be loaded and returned
            from this function.

    Example:
    ```python
    @task
    def task_one():
        for i in range(3):
            sleep(1)

    @flow
    def my_flow():
        terminal_state = task_one(return_state=True)
        if terminal_state.type == StateType.COMPLETED:
            print("Task one succeeded! Pausing flow run..")
            pause_flow_run(timeout=2)
        else:
            print("Task one failed. Skipping pause flow run..")
    ```

    """
    import time

    # Get the flow run context - this works even when called from within a task
    # since both FlowRunContext and TaskRunContext are independently active

    if timeout is not None and timeout < 0:
        raise ValueError(f"'timeout' must be a non-negative number, got {timeout}")
    context = FlowRunContext.get()
    if not context:
        raise RuntimeError("Flow runs can only be paused from within a flow run.")

    logger = get_run_logger(context=context)

    pause_counter = _observed_flow_pauses(context)
    pause_key = key or str(pause_counter)

    logger.info("Pausing flow, execution will continue when this flow run is resumed.")

    proposed_state = Paused(
        timeout_seconds=timeout, reschedule=False, pause_key=pause_key
    )

    if wait_for_input:
        wait_for_input = run_input_subclass_from_type(wait_for_input)
        run_input_keyset = keyset_from_paused_state(proposed_state)
        proposed_state.state_details.run_input_keyset = run_input_keyset

    with get_client(sync_client=True) as client:
        try:
            state = propose_state_sync(
                client=client,
                state=proposed_state,
                flow_run_id=context.flow_run.id,
            )
        except Abort as exc:
            # Aborted pause requests mean the pause is not allowed
            raise RuntimeError(f"Flow run cannot be paused: {exc}")

        if state.is_running():
            # The orchestrator rejected the paused state which means that this
            # pause has happened before (via reschedule) and the flow run has
            # been resumed.
            if wait_for_input:
                # The flow run wanted input, so we need to load it and return it
                # to the user.
                return wait_for_input.load(run_input_keyset)

            return

        if not state.is_paused():
            # If we receive anything but a PAUSED state, we are unable to continue
            raise RuntimeError(
                f"Flow run cannot be paused. Received non-paused state from API: {state}"
            )

        if wait_for_input:
            # We're now in a paused state and the flow run is waiting for input.
            # Save the schema of the users `RunInput` subclass, stored in
            # `wait_for_input`, so the UI can display the form and we can validate
            # the input when the flow is resumed.
            wait_for_input.save(run_input_keyset)

        # Otherwise, block and check for completion on an interval
        start_time = time.monotonic()
        # attempt to check if a flow has resumed at least once
        initial_sleep = min(timeout / 2, poll_interval)
        time.sleep(initial_sleep)
        while True:
            flow_run = client.read_flow_run(context.flow_run.id)
            if flow_run.state and flow_run.state.is_running():
                logger.info("Resuming flow run execution!")
                if wait_for_input:
                    return wait_for_input.load(run_input_keyset)
                return
            if time.monotonic() - start_time >= timeout:
                break
            time.sleep(poll_interval)

        # check one last time before failing the flow
        flow_run = client.read_flow_run(context.flow_run.id)
        if flow_run.state and flow_run.state.is_running():
            logger.info("Resuming flow run execution!")
            if wait_for_input:
                return wait_for_input.load(run_input_keyset)
            return

    raise FlowPauseTimeout("Flow run was paused and never resumed.")


@overload
async def asuspend_flow_run(
    wait_for_input: None = None,
    flow_run_id: UUID | None = None,
    timeout: int | None = None,
    key: str | None = None,
) -> None: ...


@overload
async def asuspend_flow_run(
    wait_for_input: Type[T],
    flow_run_id: UUID | None = None,
    timeout: int | None = None,
    key: str | None = None,
) -> T: ...


async def asuspend_flow_run(
    wait_for_input: Type[T] | None = None,
    flow_run_id: UUID | None = None,
    timeout: int | None = None,
    key: str | None = None,
) -> T | None:
    """
    Suspends a flow run by stopping code execution until resumed.

    This is the async version of `suspend_flow_run`.

    When suspended, the flow run will continue execution until the NEXT task is
    orchestrated, at which point the flow will exit. Any tasks that have
    already started will run until completion. When resumed, the flow run will
    be rescheduled to finish execution. In order suspend a flow run in this
    way, the flow needs to have an associated deployment and results need to be
    configured with the `persist_result` option.

    Args:
        flow_run_id: a flow run id. If supplied, this function will attempt to
            suspend the specified flow run. If not supplied will attempt to
            suspend the current flow run.
        timeout: the number of seconds to wait for the flow to be resumed before
            failing. Defaults to no timeout. If the pause timeout exceeds any
            configured flow-level timeout, the flow might fail even after
            resuming.
        key: An optional key to prevent calling suspend more than once. This
            defaults to a random string and prevents suspends from running the
            same suspend twice. A custom key can be supplied for custom
            suspending behavior.
        wait_for_input: a subclass of `RunInput` or any type supported by
            Pydantic. If provided when the flow suspends, the flow will remain
            suspended until receiving the input before resuming. If the flow is
            resumed without providing the input, the flow will fail. If the flow is
            resumed with the input, the flow will resume and the input will be
            loaded and returned from this function.
    """
    if timeout is not None and timeout < 0:
        raise ValueError(f"'timeout' must be a non-negative number, got {timeout}")
    context = FlowRunContext.get()

    if flow_run_id is None:
        if TaskRunContext.get():
            raise RuntimeError("Cannot suspend task runs.")

        if context is None or context.flow_run is None:
            raise RuntimeError(
                "Flow runs can only be suspended from within a flow run."
            )

        logger = get_run_logger(context=context)
        logger.info(
            "Suspending flow run, execution will be rescheduled when this flow run is"
            " resumed."
        )
        flow_run_id = context.flow_run.id
        suspending_current_flow_run = True
        pause_counter = _observed_flow_pauses(context)
        pause_key = key or str(pause_counter)
    else:
        # Since we're suspending another flow run we need to generate a pause
        # key that won't conflict with whatever suspends/pauses that flow may
        # have. Since this method won't be called during that flow run it's
        # okay that this is non-deterministic.
        suspending_current_flow_run = False
        pause_key = key or str(uuid4())

    proposed_state = Suspended(timeout_seconds=timeout, pause_key=pause_key)

    if wait_for_input:
        wait_for_input = run_input_subclass_from_type(wait_for_input)
        run_input_keyset = keyset_from_paused_state(proposed_state)
        proposed_state.state_details.run_input_keyset = run_input_keyset

    async with get_client() as client:
        try:
            state = await propose_state(
                client=client,
                state=proposed_state,
                flow_run_id=flow_run_id,
            )
        except Abort as exc:
            # Aborted requests mean the suspension is not allowed
            raise RuntimeError(f"Flow run cannot be suspended: {exc}")

        if state.is_running():
            # The orchestrator rejected the suspended state which means that this
            # suspend has happened before and the flow run has been resumed.
            if wait_for_input:
                # The flow run wanted input, so we need to load it and return it
                # to the user.
                return await wait_for_input.aload(run_input_keyset)
            return

        if not state.is_paused():
            # If we receive anything but a PAUSED state, we are unable to continue
            raise RuntimeError(
                f"Flow run cannot be suspended. Received unexpected state from API: {state}"
            )

        if wait_for_input:
            await wait_for_input.asave(run_input_keyset)

    mark_flow_run_suspension_requested(flow_run_id, state)

    if suspending_current_flow_run:
        # Exit this process so the run can be resubmitted later
        raise Pause(state=state)


@overload
def suspend_flow_run(
    wait_for_input: None = None,
    flow_run_id: UUID | None = None,
    timeout: int | None = None,
    key: str | None = None,
) -> None: ...


@overload
def suspend_flow_run(
    wait_for_input: Type[T],
    flow_run_id: UUID | None = None,
    timeout: int | None = None,
    key: str | None = None,
) -> T: ...


@async_dispatch(asuspend_flow_run)
def suspend_flow_run(
    wait_for_input: Type[T] | None = None,
    flow_run_id: UUID | None = None,
    timeout: int | None = None,
    key: str | None = None,
) -> T | None:
    """
    Suspends a flow run by stopping code execution until resumed.

    This function will dispatch to `asuspend_flow_run` when called from an async context.

    When suspended, the flow run will continue execution until the NEXT task is
    orchestrated, at which point the flow will exit. Any tasks that have
    already started will run until completion. When resumed, the flow run will
    be rescheduled to finish execution. In order suspend a flow run in this
    way, the flow needs to have an associated deployment and results need to be
    configured with the `persist_result` option.

    Args:
        flow_run_id: a flow run id. If supplied, this function will attempt to
            suspend the specified flow run. If not supplied will attempt to
            suspend the current flow run.
        timeout: the number of seconds to wait for the flow to be resumed before
            failing. Defaults to no timeout. If the pause timeout exceeds any
            configured flow-level timeout, the flow might fail even after
            resuming.
        key: An optional key to prevent calling suspend more than once. This
            defaults to a random string and prevents suspends from running the
            same suspend twice. A custom key can be supplied for custom
            suspending behavior.
        wait_for_input: a subclass of `RunInput` or any type supported by
            Pydantic. If provided when the flow suspends, the flow will remain
            suspended until receiving the input before resuming. If the flow is
            resumed without providing the input, the flow will fail. If the flow is
            resumed with the input, the flow will resume and the input will be
            loaded and returned from this function.
    """
    if timeout is not None and timeout < 0:
        raise ValueError(f"'timeout' must be a non-negative number, got {timeout}")
    context = FlowRunContext.get()

    if flow_run_id is None:
        if TaskRunContext.get():
            raise RuntimeError("Cannot suspend task runs.")

        if context is None or context.flow_run is None:
            raise RuntimeError(
                "Flow runs can only be suspended from within a flow run."
            )

        logger = get_run_logger(context=context)
        logger.info(
            "Suspending flow run, execution will be rescheduled when this flow run is"
            " resumed."
        )
        flow_run_id = context.flow_run.id
        suspending_current_flow_run = True
        pause_counter = _observed_flow_pauses(context)
        pause_key = key or str(pause_counter)
    else:
        # Since we're suspending another flow run we need to generate a pause
        # key that won't conflict with whatever suspends/pauses that flow may
        # have. Since this method won't be called during that flow run it's
        # okay that this is non-deterministic.
        suspending_current_flow_run = False
        pause_key = key or str(uuid4())

    proposed_state = Suspended(timeout_seconds=timeout, pause_key=pause_key)

    if wait_for_input:
        wait_for_input = run_input_subclass_from_type(wait_for_input)
        run_input_keyset = keyset_from_paused_state(proposed_state)
        proposed_state.state_details.run_input_keyset = run_input_keyset

    with get_client(sync_client=True) as client:
        try:
            state = propose_state_sync(
                client=client,
                state=proposed_state,
                flow_run_id=flow_run_id,
            )
        except Abort as exc:
            # Aborted requests mean the suspension is not allowed
            raise RuntimeError(f"Flow run cannot be suspended: {exc}")

        if state.is_running():
            # The orchestrator rejected the suspended state which means that this
            # suspend has happened before and the flow run has been resumed.
            if wait_for_input:
                # The flow run wanted input, so we need to load it and return it
                # to the user.
                return wait_for_input.load(run_input_keyset)
            return

        if not state.is_paused():
            # If we receive anything but a PAUSED state, we are unable to continue
            raise RuntimeError(
                f"Flow run cannot be suspended. Received unexpected state from API: {state}"
            )

        if wait_for_input:
            wait_for_input.save(run_input_keyset)

    mark_flow_run_suspension_requested(flow_run_id, state)

    if suspending_current_flow_run:
        # Exit this process so the run can be resubmitted later
        raise Pause(state=state)


def _raise_if_resume_failed(response: Any) -> None:
    if response.status == SetStateStatus.REJECT:
        if response.state and response.state.type == StateType.FAILED:
            raise FlowPauseTimeout("Flow run can no longer be resumed.")
        raise RuntimeError(
            f"Cannot resume this run: {getattr(response.details, 'reason', None)}"
        )
    if response.status == SetStateStatus.ABORT:
        reason = getattr(response.details, "reason", None)
        raise NotPausedError(reason or "Cannot resume a run that isn't paused!")


async def aresume_flow_run(
    flow_run_id: UUID,
    run_input: dict[str, Any] | None = None,
    *,
    pause_key: str | None = None,
    state_id: UUID | None = None,
    run_input_keyset: dict[str, str] | None = None,
) -> None:
    """
    Resumes a paused flow asynchronously.

    Args:
        flow_run_id: the flow_run_id to resume
        run_input: a dictionary of inputs to provide to the flow run.
        pause_key: if provided, resume only the pause with this key
        state_id: if provided, resume only the paused state with this ID
        run_input_keyset: if provided, resume only the pause waiting for this keyset
    """
    async with get_client() as client:
        flow_run = await client.read_flow_run(flow_run_id)

        if not flow_run.state or not flow_run.state.is_paused():
            raise NotPausedError("Cannot resume a run that isn't paused!")

        response = await client.resume_flow_run(
            flow_run_id,
            run_input=run_input,
            pause_key=pause_key,
            state_id=state_id,
            run_input_keyset=run_input_keyset,
        )

    _raise_if_resume_failed(response)


@async_dispatch(aresume_flow_run)
def resume_flow_run(
    flow_run_id: UUID,
    run_input: dict[str, Any] | None = None,
    *,
    pause_key: str | None = None,
    state_id: UUID | None = None,
    run_input_keyset: dict[str, str] | None = None,
) -> None:
    """
    Resumes a paused flow.

    Args:
        flow_run_id: the flow_run_id to resume
        run_input: a dictionary of inputs to provide to the flow run.
        pause_key: if provided, resume only the pause with this key
        state_id: if provided, resume only the paused state with this ID
        run_input_keyset: if provided, resume only the pause waiting for this keyset
    """
    with get_client(sync_client=True) as client:
        flow_run = client.read_flow_run(flow_run_id)

        if not flow_run.state or not flow_run.state.is_paused():
            raise NotPausedError("Cannot resume a run that isn't paused!")

        response = client.resume_flow_run(
            flow_run_id,
            run_input=run_input,
            pause_key=pause_key,
            state_id=state_id,
            run_input_keyset=run_input_keyset,
        )

    _raise_if_resume_failed(response)


def _observed_flow_pauses(context: FlowRunContext) -> int:
    if "counter" not in context.observed_flow_pauses:
        context.observed_flow_pauses["counter"] = 1
    else:
        context.observed_flow_pauses["counter"] += 1
    return context.observed_flow_pauses["counter"]
