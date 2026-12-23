import json

import httpx
import pytest

from prefect import flow
from prefect.client.orchestration import (
    PrefectClient,
    SyncPrefectClient,
    get_client,
)
from prefect.exceptions import Abort
from prefect.results import ResultStore
from prefect.states import (
    Completed,
    Failed,
    Paused,
    Pending,
    Running,
    Scheduled,
)
from prefect.utilities.engine import propose_state, propose_state_sync


@flow
def noop() -> None:
    pass


@flow(retries=1)
def retry_once() -> None:
    pass


class LoseResponseThenWait(httpx.AsyncBaseTransport, httpx.BaseTransport):
    """
    Let the API commit the first proposal of a state type but lose its response,
    then answer the client's resend with `WAIT`. Other requests are unchanged.
    """

    def __init__(self, state_type: str) -> None:
        self.state_type = state_type
        self.async_transport = httpx.AsyncHTTPTransport()
        self.sync_transport = httpx.HTTPTransport()
        self.transition_ids: list[str] = []

    def _record_proposal(self, request: httpx.Request) -> int | None:
        if not request.url.path.endswith("/set_state"):
            return None
        state = json.loads(request.content)["state"]
        if state["type"] != self.state_type:
            return None
        self.transition_ids.append(state["state_details"]["transition_id"])
        return len(self.transition_ids)

    def _lost_response(self, response: httpx.Response) -> httpx.Response:
        assert response.is_success
        return httpx.Response(503, headers={"Retry-After": "0"})

    def _wait_response(self) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": "WAIT",
                "state": None,
                "details": {
                    "type": "wait_details",
                    "delay_seconds": 0,
                    "reason": "busy",
                },
            },
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        attempt = self._record_proposal(request)
        if attempt == 2:
            return self._wait_response()
        response = await self.async_transport.handle_async_request(request)
        if attempt == 1:
            await response.aread()
            return self._lost_response(response)
        return response

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        attempt = self._record_proposal(request)
        if attempt == 2:
            return self._wait_response()
        response = self.sync_transport.handle_request(request)
        if attempt == 1:
            response.read()
            return self._lost_response(response)
        return response


class TestProposeState:
    async def test_keeps_committed_state_when_resend_gets_wait(self):
        transport = LoseResponseThenWait("PENDING")
        async with get_client(httpx_settings={"transport": transport}) as client:
            flow_run = await client.create_flow_run(noop, state=Scheduled())

            state = await propose_state(client, Pending(), flow_run_id=flow_run.id)

            flow_run = await client.read_flow_run(flow_run.id)

        assert state.is_pending()
        assert state.id == flow_run.state_id
        assert len(transport.transition_ids) == 3
        assert len(set(transport.transition_ids)) == 1

    async def test_keeps_scheduled_retry_when_resend_gets_wait(self):
        transport = LoseResponseThenWait("FAILED")
        async with get_client(httpx_settings={"transport": transport}) as client:
            flow_run = await client.create_flow_run(retry_once, state=Pending())
            await propose_state(client, Running(), flow_run_id=flow_run.id)

            state = await propose_state(
                client, Failed(data=ValueError()), flow_run_id=flow_run.id
            )

            flow_run = await client.read_flow_run(flow_run.id)

        assert state.name == "AwaitingRetry"
        assert state.data is None
        assert state.id == flow_run.state_id
        assert len(transport.transition_ids) == 3

    async def test_keeps_unpersisted_result_when_resend_gets_wait(self):
        transport = LoseResponseThenWait("COMPLETED")
        async with get_client(httpx_settings={"transport": transport}) as client:
            flow_run = await client.create_flow_run(noop, state=Running())
            record = ResultStore().create_result_record(42)

            state = await propose_state(
                client, Completed(data=record), flow_run_id=flow_run.id
            )

            flow_run = await client.read_flow_run(flow_run.id)

        assert flow_run.state.data is None
        assert state.id == flow_run.state_id
        assert await state.aresult() == 42

    async def test_does_not_add_data_to_a_substituted_state(
        self, prefect_client: PrefectClient
    ):
        flow_run = await prefect_client.create_flow_run(noop, state=Running())
        await propose_state(
            prefect_client,
            Paused(timeout_seconds=0),
            flow_run_id=flow_run.id,
            force=True,
        )

        state = await propose_state(
            prefect_client,
            Failed(message="local failure", data=ValueError()),
            flow_run_id=flow_run.id,
        )

        assert state.is_failed()
        assert state.message != "local failure"
        assert state.data is None

    async def test_separate_calls_are_separate_transitions(
        self, prefect_client: PrefectClient
    ):
        flow_run = await prefect_client.create_flow_run(noop, state=Scheduled())
        state = Pending()
        await propose_state(prefect_client, state, flow_run_id=flow_run.id)

        with pytest.raises(Abort, match="PENDING"):
            await propose_state(prefect_client, state, flow_run_id=flow_run.id)


class TestProposeStateSync:
    def test_keeps_committed_state_when_resend_gets_wait(self):
        transport = LoseResponseThenWait("PENDING")
        with get_client(
            sync_client=True, httpx_settings={"transport": transport}
        ) as client:
            flow_run = client.create_flow_run(noop, state=Scheduled())

            state = propose_state_sync(client, Pending(), flow_run_id=flow_run.id)

            flow_run = client.read_flow_run(flow_run.id)

        assert state.is_pending()
        assert state.id == flow_run.state_id
        assert len(transport.transition_ids) == 3
        assert len(set(transport.transition_ids)) == 1

    def test_keeps_scheduled_retry_when_resend_gets_wait(self):
        transport = LoseResponseThenWait("FAILED")
        with get_client(
            sync_client=True, httpx_settings={"transport": transport}
        ) as client:
            flow_run = client.create_flow_run(retry_once, state=Pending())
            propose_state_sync(client, Running(), flow_run_id=flow_run.id)

            state = propose_state_sync(
                client, Failed(data=ValueError()), flow_run_id=flow_run.id
            )

            flow_run = client.read_flow_run(flow_run.id)

        assert state.name == "AwaitingRetry"
        assert state.data is None
        assert state.id == flow_run.state_id
        assert len(transport.transition_ids) == 3

    def test_keeps_unpersisted_result_when_resend_gets_wait(self):
        transport = LoseResponseThenWait("COMPLETED")
        with get_client(
            sync_client=True, httpx_settings={"transport": transport}
        ) as client:
            flow_run = client.create_flow_run(noop, state=Running())
            record = ResultStore().create_result_record(42)

            state = propose_state_sync(
                client, Completed(data=record), flow_run_id=flow_run.id
            )

            flow_run = client.read_flow_run(flow_run.id)

        assert flow_run.state.data is None
        assert state.id == flow_run.state_id
        assert state.result() == 42

    def test_does_not_add_data_to_a_substituted_state(
        self, sync_prefect_client: SyncPrefectClient
    ):
        flow_run = sync_prefect_client.create_flow_run(noop, state=Running())
        propose_state_sync(
            sync_prefect_client,
            Paused(timeout_seconds=0),
            flow_run_id=flow_run.id,
            force=True,
        )

        state = propose_state_sync(
            sync_prefect_client,
            Failed(message="local failure", data=ValueError()),
            flow_run_id=flow_run.id,
        )

        assert state.is_failed()
        assert state.message != "local failure"
        assert state.data is None

    def test_separate_calls_are_separate_transitions(
        self, sync_prefect_client: SyncPrefectClient
    ):
        flow_run = sync_prefect_client.create_flow_run(noop, state=Scheduled())
        state = Pending()
        propose_state_sync(sync_prefect_client, state, flow_run_id=flow_run.id)

        with pytest.raises(Abort, match="PENDING"):
            propose_state_sync(sync_prefect_client, state, flow_run_id=flow_run.id)
