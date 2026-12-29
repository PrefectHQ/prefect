import time

import anyio
import pytest

import prefect

# The sleep time should be much longer than the declared flow timeouts in the tests
# below in order to give them all time for the mechanics to work.  If the timeouts do
# not work at all, the tests will be cancelled by the pytest-timeout timeout mechanism,
# telling us that we have failed to enforce the timeout
FLOW_TIMEOUT = 0.1
SLEEP_TIME = FLOW_TIMEOUT * 1000


# In the subflow tests below, the odd return values of (None, state) prevent
# prefect from treating the return value as the state for the _parent_ flow


async def test_sync_subflow_timeout_in_async_flow():
    subflow_completed = False

    @prefect.flow(timeout_seconds=FLOW_TIMEOUT)
    def sleep_flow():
        # Sleep in 0.1 second intervals; the sync flow runs in a worker
        # thread which does not interrupt long-running sleep calls
        for _ in range(int(SLEEP_TIME)):
            time.sleep(0.1)

        nonlocal subflow_completed
        subflow_completed = True

    @prefect.flow
    async def parent_flow():
        subflow_state = sleep_flow(return_state=True)
        return (None, subflow_state)

    (_, subflow_state) = await parent_flow()

    assert not subflow_completed
    assert subflow_state.is_failed()
    with pytest.raises(TimeoutError):
        await subflow_state.result()


# Unlike tests/AGENTS.md, intentionally omit @pytest.mark.timeout(method="thread")
# throughout this module. pytest-timeout's default signal mode handles SIGALRM,
# so cancel_sync_after uses WatcherThreadCancelScope and PyThreadState_SetAsyncExc
# to raise the timeout in the thread. This is the only top-level sync flow test
# on that path. The thread marker would switch it to AlarmCancelScope.
async def test_sync_flow_timeout_with_retries():
    run_count = 0

    @prefect.flow(timeout_seconds=FLOW_TIMEOUT, retries=2)
    def sleep_flow():
        nonlocal run_count
        run_count += 1
        for _ in range(int(SLEEP_TIME)):
            time.sleep(0.1)

    state = sleep_flow(return_state=True)

    assert run_count == 3
    assert state.is_failed()
    assert state.name == "TimedOut"
    with pytest.raises(TimeoutError):
        await state.result()


async def test_async_flow_timeout_with_retries():
    run_count = 0

    @prefect.flow(timeout_seconds=FLOW_TIMEOUT, retries=2)
    async def sleep_flow():
        nonlocal run_count
        run_count += 1
        await anyio.sleep(SLEEP_TIME)

    state = await sleep_flow(return_state=True)

    assert run_count == 3
    assert state.is_failed()
    assert state.name == "TimedOut"
    with pytest.raises(TimeoutError):
        await state.result()
