import asyncio
import re
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
from typing import Any, AsyncGenerator, Optional
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from prefect._internal.testing import retry_asserts
from prefect.server.database import provide_database_interface
from prefect.server.events.schemas.events import ReceivedEvent
from prefect.server.models.flow_runs import create_flow_run
from prefect.server.models.task_run_states import (
    read_task_run_state,
    read_task_run_states,
)
from prefect.server.models.task_runs import read_task_run
from prefect.server.schemas.core import FlowRun, TaskRunPolicy
from prefect.server.schemas.states import StateDetails, StateType
from prefect.server.services import task_run_recorder
from prefect.server.utilities.messaging import MessageHandler, create_publisher
from prefect.server.utilities.messaging.memory import MemoryMessage
from prefect.types._datetime import now

pytestmark = pytest.mark.clear_db


async def test_start_and_stop_service():
    service = task_run_recorder.TaskRunRecorder()
    service_task = asyncio.create_task(service.start())
    service.started_event = asyncio.Event()

    await service.started_event.wait()
    assert service.consumer_task is not None
    assert service.consumer is not None

    await service.stop()
    assert service.consumer_task is None

    await service_task


@pytest.fixture
async def task_run_recorder_handler() -> AsyncGenerator[MessageHandler, None]:
    async with task_run_recorder.consumer(
        write_batch_size=1, flush_every=1, max_persist_retries=5
    ) as handler:
        yield handler


def message(event: ReceivedEvent) -> MemoryMessage:
    return MemoryMessage(
        data=event.model_dump_json().encode(),
        attributes={},
    )


@pytest.fixture
def hello_event() -> ReceivedEvent:
    return ReceivedEvent(
        occurred=datetime(2022, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc),
        event="hello",
        resource={
            "prefect.resource.id": "my.resource.id",
        },
        related=[
            {"prefect.resource.id": "related-1", "prefect.resource.role": "role-1"},
            {"prefect.resource.id": "related-2", "prefect.resource.role": "role-1"},
            {"prefect.resource.id": "related-3", "prefect.resource.role": "role-2"},
        ],
        payload={"hello": "world"},
        account=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        workspace=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        received=datetime(2022, 2, 3, 4, 5, 6, 7, tzinfo=timezone.utc),
        id=UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"),
        follows=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
    )


@pytest.fixture
def client_orchestrated_task_run_event() -> ReceivedEvent:
    base_time = datetime(2022, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    return ReceivedEvent(
        occurred=base_time,
        event="prefect.task-run.Running",
        resource={
            "prefect.resource.id": "prefect.task-run.b75b283c-7cd5-439a-b23e-d0c59e78b042",
            "prefect.resource.name": "my_task",
            "prefect.state-message": "",
            "prefect.state-name": "Running",
            "prefect.state-timestamp": base_time.isoformat(),
            "prefect.state-type": "RUNNING",
            "prefect.orchestration": "client",
        },
        related=[],
        payload={
            "intended": {"from": "PENDING", "to": "RUNNING"},
            "initial_state": {"type": "PENDING", "name": "Pending", "message": ""},
            "validated_state": {"type": "RUNNING", "name": "Running", "message": ""},
            "task_run": {
                "name": "my_task",
                "task_key": "add-0bf8d992",
                "dynamic_key": "add-0bf8d992-4bb2bae02a7f4ac6afaf493d28a57d96",
                "empirical_policy": {
                    "max_retries": 0,
                    "retry_delay_seconds": 0,
                    "retries": 0,
                    "retry_delay": 0,
                },
                "tags": [],
                "task_inputs": {"x": [], "y": []},
                "run_count": 1,
                "flow_run_run_count": 0,
                "expected_start_time": (base_time - timedelta(seconds=1)).isoformat(),
                "start_time": (base_time - timedelta(seconds=1)).isoformat(),
                "end_time": base_time.isoformat(),
                "total_run_time": 0.002024,
                "estimated_run_time": 0,
                "estimated_start_time_delta": 0,
            },
        },
        account=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        workspace=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        received=datetime(2022, 2, 3, 4, 5, 6, 7, tzinfo=timezone.utc),
        id=UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"),
        follows=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
    )


@pytest.fixture
def server_orchestrated_task_run_event() -> ReceivedEvent:
    base_time = datetime(2022, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    return ReceivedEvent(
        occurred=base_time,
        event="prefect.task-run.Running",
        resource={
            "prefect.resource.id": "prefect.task-run.b75b283c-7cd5-439a-b23e-d0c59e78b042",
            "prefect.resource.name": "my_task",
            "prefect.state-message": "",
            "prefect.state-name": "Running",
            "prefect.state-timestamp": base_time.isoformat(),
            "prefect.state-type": "RUNNING",
            "prefect.orchestration": "server",
        },
        related=[],
        payload={
            "intended": {"from": "PENDING", "to": "RUNNING"},
            "initial_state": {"type": "PENDING", "name": "Pending", "message": ""},
            "validated_state": {"type": "RUNNING", "name": "Running", "message": ""},
        },
        account=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        workspace=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        received=datetime(2022, 2, 3, 4, 5, 6, 7, tzinfo=timezone.utc),
        id=UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"),
        follows=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
    )


@pytest.mark.db
async def test_handle_client_orchestrated_task_run_event(
    task_run_recorder_handler: MessageHandler,
    client_orchestrated_task_run_event: ReceivedEvent,
    caplog: pytest.LogCaptureFixture,
):
    with caplog.at_level("DEBUG"):
        await task_run_recorder_handler(message(client_orchestrated_task_run_event))

    assert "Recorded 1 task run state change(s)" in caplog.text
    assert str(client_orchestrated_task_run_event.id) in caplog.text


async def test_skip_non_task_run_event(
    task_run_recorder_handler: MessageHandler,
    hello_event: ReceivedEvent,
    caplog: pytest.LogCaptureFixture,
):
    with caplog.at_level("DEBUG"):
        await task_run_recorder_handler(message(hello_event))

    assert "Received event" not in caplog.text
    assert str(hello_event.id) not in caplog.text


async def test_skip_server_side_orchestrated_task_run(
    task_run_recorder_handler: MessageHandler,
    server_orchestrated_task_run_event: ReceivedEvent,
    caplog: pytest.LogCaptureFixture,
):
    with caplog.at_level("INFO"):
        await task_run_recorder_handler(message(server_orchestrated_task_run_event))

    assert "Received event" not in caplog.text
    assert str(server_orchestrated_task_run_event.id) not in caplog.text


@pytest.fixture
async def flow_run(session: AsyncSession, flow):
    flow_run = await create_flow_run(
        session=session,
        flow_run=FlowRun(
            id=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
            flow_id=flow.id,
        ),
    )
    await session.commit()
    return flow_run


@pytest.fixture
def pending_event(flow_run) -> ReceivedEvent:
    occurred = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    return ReceivedEvent(
        occurred=occurred,
        event="prefect.task-run.Pending",
        resource={
            "prefect.resource.id": "prefect.task-run.aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "prefect.resource.name": "my_task",
            "prefect.state-message": "",
            "prefect.state-type": "PENDING",
            "prefect.state-name": "Pending",
            "prefect.state-timestamp": occurred.isoformat(),
            "prefect.orchestration": "client",
        },
        related=[
            {
                "prefect.resource.id": "prefect.flow-run.ffffffff-ffff-ffff-ffff-ffffffffffff",
                "prefect.resource.role": "flow-run",
            },
        ],
        payload={
            "intended": {"from": None, "to": "PENDING"},
            "initial_state": None,
            "validated_state": {
                "type": "PENDING",
                "name": "Pending",
                "message": "Hi there!",
                "state_details": {
                    "pause_reschedule": False,
                    "untrackable_result": False,
                },
                "data": None,
            },
            "task_run": {
                "task_key": "my_task-abcdefg",
                "dynamic_key": "1",
                "empirical_policy": {
                    "max_retries": 2,
                    "retries": 3,
                    "retry_delay": 4,
                    "retry_delay_seconds": 5.0,
                },
                "expected_start_time": "2024-01-01T00:00:00Z",
                "estimated_start_time_delta": 0.1,
                "name": "my_task",
                "tags": [
                    "tag-1",
                    "tag-2",
                ],
                "task_inputs": {
                    "x": [{"input_type": "parameter", "name": "x"}],
                    "y": [{"input_type": "parameter", "name": "y"}],
                },
            },
        },
        received=occurred + timedelta(seconds=1),
        follows=None,
        id=UUID("11111111-1111-1111-1111-111111111111"),
    )


@pytest.fixture
def running_event(flow_run) -> ReceivedEvent:
    occurred = datetime(2024, 1, 1, 0, 1, 0, 0, tzinfo=timezone.utc)
    return ReceivedEvent(
        occurred=occurred,
        event="prefect.task-run.Running",
        resource={
            "prefect.resource.id": "prefect.task-run.aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "prefect.resource.name": "my_task",
            "prefect.state-message": "",
            "prefect.state-type": "RUNNING",
            "prefect.state-name": "Running",
            "prefect.state-timestamp": occurred.isoformat(),
            "prefect.orchestration": "client",
        },
        related=[
            {
                "prefect.resource.id": "prefect.flow-run.ffffffff-ffff-ffff-ffff-ffffffffffff",
                "prefect.resource.role": "flow-run",
            },
        ],
        payload={
            "intended": {"from": "PENDING", "to": "RUNNING"},
            "initial_state": {
                "type": "PENDING",
                "name": "Pending",
                "message": "",
                "state_details": {
                    "pause_reschedule": False,
                    "untrackable_result": False,
                },
            },
            "validated_state": {
                "type": "RUNNING",
                "name": "Running",
                "message": "Weeeeeee look at me go!",
                "state_details": {
                    "pause_reschedule": False,
                    "untrackable_result": False,
                },
                "data": None,
            },
            "task_run": {
                "task_key": "my_task-abcdefg",
                "dynamic_key": "1",
                "empirical_policy": {
                    "max_retries": 2,
                    "retries": 3,
                    "retry_delay": 4,
                    "retry_delay_seconds": 5.0,
                },
                "estimated_run_time": 6.0,
                "expected_start_time": "2024-01-01T00:00:00Z",
                "estimated_start_time_delta": 0.1,
                "flow_run_run_count": 7,
                "name": "my_task",
                "run_count": 8,
                "start_time": "2024-01-01T00:01:00Z",
                "tags": [
                    "tag-1",
                    "tag-2",
                ],
                "task_inputs": {
                    "x": [{"input_type": "parameter", "name": "x"}],
                    "y": [{"input_type": "parameter", "name": "y"}],
                },
                "total_run_time": 9.0,
            },
        },
        received=occurred + timedelta(seconds=1),
        follows=UUID("11111111-1111-1111-1111-111111111111"),
        id=UUID("22222222-2222-2222-2222-222222222222"),
    )


@pytest.fixture
def completed_event(flow_run) -> ReceivedEvent:
    occurred = datetime(2024, 1, 1, 0, 2, 0, 0, tzinfo=timezone.utc)
    return ReceivedEvent(
        occurred=occurred,
        event="prefect.task-run.Completed",
        resource={
            "prefect.resource.id": "prefect.task-run.aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "prefect.resource.name": "my_task",
            "prefect.state-message": "",
            "prefect.state-type": "COMPLETED",
            "prefect.state-name": "Completed",
            "prefect.state-timestamp": occurred.isoformat(),
            "prefect.orchestration": "client",
        },
        related=[
            {
                "prefect.resource.id": "prefect.flow-run.ffffffff-ffff-ffff-ffff-ffffffffffff",
                "prefect.resource.role": "flow-run",
            },
        ],
        payload={
            "intended": {"from": "RUNNING", "to": "COMPLETED"},
            "initial_state": {
                "type": "RUNNING",
                "name": "Running",
                "message": "",
                "state_details": {
                    "pause_reschedule": False,
                    "untrackable_result": False,
                },
            },
            "validated_state": {
                "type": "COMPLETED",
                "name": "Completed",
                "message": "Stick a fork in me, I'm done",
                "state_details": {
                    "pause_reschedule": False,
                    "untrackable_result": False,
                },
                "data": {"type": "unpersisted"},
            },
            "task_run": {
                # required fields
                "task_key": "my_task-abcdefg",
                "dynamic_key": "1",
                # Only set the end_time, to test partial updates
                "end_time": "2024-01-01T00:02:00Z",
            },
        },
        received=occurred + timedelta(seconds=1),
        follows=UUID("22222222-2222-2222-2222-222222222222"),
        id=UUID("33333333-3333-3333-3333-333333333333"),
    )


async def test_recording_single_event(
    session: AsyncSession,
    pending_event: ReceivedEvent,
    task_run_recorder_handler: MessageHandler,
):
    pending_transition_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    assert pending_event.occurred == pending_transition_time

    await task_run_recorder_handler(message(pending_event))

    task_run = await read_task_run(
        session=session,
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )

    assert task_run

    assert task_run.id == UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    assert task_run.name == "my_task"
    assert task_run.flow_run_id == UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    assert task_run.task_key == "my_task-abcdefg"
    assert task_run.dynamic_key == "1"
    assert task_run.tags == ["tag-1", "tag-2"]

    assert task_run.flow_run_run_count == 0
    assert task_run.run_count == 0
    assert task_run.total_run_time == timedelta(0)
    assert task_run.task_inputs == {
        "x": [{"input_type": "parameter", "name": "x"}],
        "y": [{"input_type": "parameter", "name": "y"}],
    }
    assert task_run.empirical_policy == TaskRunPolicy(
        max_retries=2,
        retries=3,
        retry_delay=4,
        retry_delay_seconds=5.0,
    )

    assert task_run.expected_start_time == pending_transition_time
    assert task_run.start_time is None
    assert task_run.end_time is None

    assert task_run.state_id == UUID("11111111-1111-1111-1111-111111111111")
    assert task_run.state_timestamp == pending_transition_time
    assert task_run.state_type == StateType.PENDING
    assert task_run.state_name == "Pending"
    assert task_run.state_timestamp == pending_transition_time

    state = await read_task_run_state(
        session=session,
        task_run_state_id=UUID("11111111-1111-1111-1111-111111111111"),
    )

    assert state

    assert state.id == UUID("11111111-1111-1111-1111-111111111111")
    assert state.type == StateType.PENDING
    assert state.name == "Pending"
    assert state.message == "Hi there!"
    assert state.timestamp == pending_transition_time
    assert state.state_details == StateDetails(
        flow_run_id=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        pause_reschedule=False,
        untrackable_result=False,
    )


async def test_updates_task_run_on_subsequent_state_changes(
    session: AsyncSession,
    pending_event: ReceivedEvent,
    running_event: ReceivedEvent,
    task_run_recorder_handler: MessageHandler,
):
    pending_transition_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    assert pending_event.occurred == pending_transition_time

    running_transition_time = datetime(2024, 1, 1, 0, 1, 0, 0, tzinfo=timezone.utc)
    assert running_event.occurred == running_transition_time

    await task_run_recorder_handler(message(pending_event))
    await task_run_recorder_handler(message(running_event))

    task_run = await read_task_run(
        session=session,
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )

    assert task_run

    assert task_run.id == UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    assert task_run.name == "my_task"
    assert task_run.flow_run_id == UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    assert task_run.task_key == "my_task-abcdefg"
    assert task_run.dynamic_key == "1"
    assert task_run.tags == ["tag-1", "tag-2"]

    assert task_run.flow_run_run_count == 7
    assert task_run.run_count == 8
    assert task_run.total_run_time == timedelta(seconds=9)
    assert task_run.task_inputs == {
        "x": [{"input_type": "parameter", "name": "x"}],
        "y": [{"input_type": "parameter", "name": "y"}],
    }
    assert task_run.empirical_policy == TaskRunPolicy(
        max_retries=2,
        retries=3,
        retry_delay=4,
        retry_delay_seconds=5.0,
    )

    assert task_run.expected_start_time == pending_transition_time
    assert task_run.start_time == running_transition_time
    assert task_run.end_time is None

    assert task_run.state_id == UUID("22222222-2222-2222-2222-222222222222")
    assert task_run.state_timestamp == running_transition_time
    assert task_run.state_type == StateType.RUNNING
    assert task_run.state_name == "Running"
    assert task_run.state_timestamp == running_transition_time

    state = await read_task_run_state(
        session=session,
        task_run_state_id=UUID("22222222-2222-2222-2222-222222222222"),
    )

    assert state

    assert state.id == UUID("22222222-2222-2222-2222-222222222222")
    assert state.type == StateType.RUNNING
    assert state.name == "Running"
    assert state.message == "Weeeeeee look at me go!"
    assert state.timestamp == running_transition_time
    assert state.state_details == StateDetails(
        flow_run_id=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        pause_reschedule=False,
        untrackable_result=False,
    )


async def test_updates_only_fields_that_are_set(
    session: AsyncSession,
    pending_event: ReceivedEvent,
    running_event: ReceivedEvent,
    completed_event: ReceivedEvent,
    task_run_recorder_handler: MessageHandler,
):
    pending_transition_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    assert pending_event.occurred == pending_transition_time

    running_transition_time = datetime(2024, 1, 1, 0, 1, 0, 0, tzinfo=timezone.utc)
    assert running_event.occurred == running_transition_time

    completed_transition_time = datetime(2024, 1, 1, 0, 2, 0, 0, tzinfo=timezone.utc)
    assert completed_event.occurred == completed_transition_time

    await task_run_recorder_handler(message(pending_event))
    await task_run_recorder_handler(message(running_event))
    await task_run_recorder_handler(message(completed_event))

    task_run = await read_task_run(
        session=session,
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )

    assert task_run

    # The Completed transition here in the tests only sets the end_time, so we
    # would expect all the other values to reflect what was set in the Running
    # transition.

    assert task_run.id == UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    assert task_run.name == "my_task"
    assert task_run.flow_run_id == UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    assert task_run.task_key == "my_task-abcdefg"
    assert task_run.dynamic_key == "1"
    assert task_run.tags == ["tag-1", "tag-2"]

    assert task_run.flow_run_run_count == 7
    assert task_run.run_count == 8
    assert task_run.total_run_time == timedelta(seconds=9)
    assert task_run.task_inputs == {
        "x": [{"input_type": "parameter", "name": "x"}],
        "y": [{"input_type": "parameter", "name": "y"}],
    }
    assert task_run.empirical_policy == TaskRunPolicy(
        max_retries=2,
        retries=3,
        retry_delay=4,
        retry_delay_seconds=5.0,
    )

    assert task_run.expected_start_time == pending_transition_time
    assert task_run.start_time == running_transition_time
    assert task_run.end_time == completed_transition_time

    assert task_run.state_id == UUID("33333333-3333-3333-3333-333333333333")
    assert task_run.state_type == StateType.COMPLETED
    assert task_run.state_name == "Completed"
    assert task_run.state_timestamp == completed_transition_time

    state = await read_task_run_state(
        session=session,
        task_run_state_id=UUID("33333333-3333-3333-3333-333333333333"),
    )

    assert state

    assert state.id == UUID("33333333-3333-3333-3333-333333333333")
    assert state.type == StateType.COMPLETED
    assert state.name == "Completed"
    assert state.message == "Stick a fork in me, I'm done"
    assert state.timestamp == completed_transition_time
    assert state.state_details == StateDetails(
        flow_run_id=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        pause_reschedule=False,
        untrackable_result=False,
    )


async def test_updates_task_run_on_out_of_order_state_change(
    session: AsyncSession,
    pending_event: ReceivedEvent,
    running_event: ReceivedEvent,
    completed_event: ReceivedEvent,
    task_run_recorder_handler: MessageHandler,
):
    pending_transition_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    assert pending_event.occurred == pending_transition_time

    running_transition_time = datetime(2024, 1, 1, 0, 1, 0, 0, tzinfo=timezone.utc)
    assert running_event.occurred == running_transition_time

    # force the completed event to an older time so that it won't update the task run
    completed_event.occurred = running_transition_time - timedelta(seconds=1)
    completed_transition_time = completed_event.occurred

    await task_run_recorder_handler(message(pending_event))
    await task_run_recorder_handler(message(running_event))
    await task_run_recorder_handler(message(completed_event))

    task_run = await read_task_run(
        session=session,
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )

    assert task_run

    # We expect that the task run will still be showing the denormalized info from
    # the prior state change, not the completed state change, because the timestamp
    # of the completed state is older.  This isn't a sensible thing to happen in
    # the wild, but we want to be explicit about the behavior when that happens...

    assert task_run.id == UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    assert task_run.name == "my_task"
    assert task_run.flow_run_id == UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    assert task_run.task_key == "my_task-abcdefg"
    assert task_run.dynamic_key == "1"
    assert task_run.tags == ["tag-1", "tag-2"]

    assert task_run.flow_run_run_count == 7
    assert task_run.run_count == 8
    assert task_run.total_run_time == timedelta(seconds=9)
    assert task_run.task_inputs == {
        "x": [{"input_type": "parameter", "name": "x"}],
        "y": [{"input_type": "parameter", "name": "y"}],
    }
    assert task_run.empirical_policy == TaskRunPolicy(
        max_retries=2,
        retries=3,
        retry_delay=4,
        retry_delay_seconds=5.0,
    )

    assert task_run.expected_start_time == pending_transition_time
    assert task_run.start_time == running_transition_time
    assert task_run.end_time is None

    assert task_run.state_id == UUID("22222222-2222-2222-2222-222222222222")
    assert task_run.state_timestamp == running_transition_time
    assert task_run.state_type == StateType.RUNNING
    assert task_run.state_name == "Running"
    assert task_run.state_timestamp == running_transition_time
    # ...however, the new completed state _is_ recorded

    state = await read_task_run_state(
        session=session,
        task_run_state_id=UUID("33333333-3333-3333-3333-333333333333"),
    )

    assert state

    assert state.id == UUID("33333333-3333-3333-3333-333333333333")
    assert state.type == StateType.COMPLETED
    assert state.name == "Completed"
    assert state.message == "Stick a fork in me, I'm done"
    assert state.timestamp == completed_transition_time
    assert state.state_details == StateDetails(
        flow_run_id=UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        pause_reschedule=False,
        untrackable_result=False,
    )


@pytest.mark.parametrize(
    "event_order",
    list(permutations(["PENDING", "RUNNING", "COMPLETED"])),
    ids=lambda x: "->".join(x),
)
async def test_task_run_recorder_handles_all_out_of_order_permutations(
    session: AsyncSession,
    pending_event: ReceivedEvent,
    running_event: ReceivedEvent,
    completed_event: ReceivedEvent,
    task_run_recorder_handler: MessageHandler,
    event_order: tuple[str, ...],
):
    # Set up event times
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    pending_event.occurred = base_time
    running_event.occurred = base_time + timedelta(minutes=1)
    completed_event.occurred = base_time + timedelta(minutes=2)

    event_map = {
        "PENDING": pending_event,
        "RUNNING": running_event,
        "COMPLETED": completed_event,
    }

    # Process events in the specified order
    for event_name in event_order:
        await task_run_recorder_handler(message(event_map[event_name]))

    # Verify the task run always has the "final" state
    task_run = await read_task_run(
        session=session,
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )

    assert task_run
    assert task_run.state_type == StateType.COMPLETED
    assert task_run.state_name == "Completed"
    assert task_run.state_timestamp == completed_event.occurred

    # Verify all states are recorded
    states = await read_task_run_states(session, task_run.id)
    assert len(states) == 3

    state_types = set(state.type for state in states)
    assert state_types == {StateType.PENDING, StateType.RUNNING, StateType.COMPLETED}


async def test_task_run_recorder_sends_repeated_failed_messages_to_dead_letter(
    pending_event: ReceivedEvent,
    tmp_path: Path,
):
    """
    Test to ensure situations like the one described in https://github.com/PrefectHQ/prefect/issues/15607
    don't overwhelm the task run recorder.
    """
    pending_transition_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    assert pending_event.occurred == pending_transition_time

    service = task_run_recorder.TaskRunRecorder()

    service_task = asyncio.create_task(service.start(max_persist_retries=0))
    await service.started_event.wait()
    service.consumer.subscription.dead_letter_queue_path = tmp_path / "dlq"

    async with create_publisher("events") as publisher:
        await publisher.publish_data(
            message(pending_event).data, message(pending_event).attributes
        )
        # Sending a task run event with the same task run id and timestamp but
        # a different id will raise an error when trying to insert it into the
        # database
        duplicate_pending_event = pending_event.model_copy()
        duplicate_pending_event.id = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        await publisher.publish_data(
            message(duplicate_pending_event).data,
            message(duplicate_pending_event).attributes,
        )

    while not list(service.consumer.subscription.dead_letter_queue_path.glob("*")):
        await asyncio.sleep(0.1)

    assert (
        len(list(service.consumer.subscription.dead_letter_queue_path.glob("*"))) == 1
    )

    service_task.cancel()
    try:
        await service_task
    except asyncio.CancelledError:
        pass


async def test_batch_recording_of_task_run_events(
    session: AsyncSession,
    pending_event: ReceivedEvent,
    running_event: ReceivedEvent,
    completed_event: ReceivedEvent,
    caplog: pytest.LogCaptureFixture,
):
    frozen_now = now("UTC")
    pending_event.occurred = frozen_now
    running_event.occurred = frozen_now + timedelta(minutes=1)
    completed_event.occurred = frozen_now + timedelta(minutes=2)

    async with task_run_recorder.consumer(
        write_batch_size=3, flush_every=10, max_persist_retries=5
    ) as handler:
        with caplog.at_level("DEBUG"):
            await handler(message(pending_event))
            await handler(message(running_event))
            await handler(message(completed_event))

    task_run = await read_task_run(
        session=session,
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )

    assert task_run
    assert task_run.state_type == StateType.COMPLETED
    assert task_run.state_name == "Completed"
    assert task_run.state_timestamp == completed_event.occurred

    states = await read_task_run_states(session, task_run.id)
    assert len(states) == 3


async def test_batch_record_timer_flush(
    session: AsyncSession,
    pending_event: ReceivedEvent,
    running_event: ReceivedEvent,
    completed_event: ReceivedEvent,
    caplog: pytest.LogCaptureFixture,
):
    frozen_now = now("UTC")
    pending_event.occurred = frozen_now
    running_event.occurred = frozen_now + timedelta(minutes=1)
    completed_event.occurred = frozen_now + timedelta(minutes=2)

    async with task_run_recorder.consumer(
        write_batch_size=10, flush_every=1, max_persist_retries=5
    ) as handler:
        with caplog.at_level("DEBUG"):
            await handler(message(pending_event))
            await handler(message(running_event))
            await handler(message(completed_event))

    task_run = await read_task_run(
        session=session,
        task_run_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
    )

    assert task_run
    assert task_run.state_type == StateType.COMPLETED
    assert task_run.state_name == "Completed"
    assert task_run.state_timestamp == completed_event.occurred

    states = await read_task_run_states(session, task_run.id)
    assert len(states) == 3


def generate_uuid_with_number(number):
    return str(number).zfill(8) + str(__import__("uuid").uuid4())[8:]


def make_event(
    i: int, state_ts: datetime, state_type=StateType.RUNNING
) -> ReceivedEvent:
    state_ts_str = state_ts.isoformat()
    task_run_id = generate_uuid_with_number(i)
    return ReceivedEvent(
        occurred=state_ts_str,
        event="prefect.task-run.Running",
        resource={
            "prefect.resource.id": f"prefect.task-run.{task_run_id}",
            "prefect.resource.name": "test-task-run",
            "prefect.state-message": "",
            "prefect.state-name": state_type.name.title(),
            "prefect.state-timestamp": state_ts_str,
            "prefect.state-type": state_type.name,
            "prefect.orchestration": "client",
        },
        related=[],
        payload={
            "intended": {"from": "PENDING", "to": state_type.name},
            "validated_state": {
                "type": state_type.name,
                "name": state_type.name.title(),
                "message": "",
            },
            "task_run": {
                "name": "test-task-run",
                "task_key": f"test-task-run-{i}",
                "dynamic_key": f"test-task-run-{i}-dynamic",
            },
        },
        account=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        workspace=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        received=state_ts_str,
        id=uuid4(),
        follows=None,
    )


async def test_record_bulk_task_run_events(session: AsyncSession):
    """Check we can bulk record task run events and that the task runs and states are created/updated correctly."""

    _NUM_EVENTS = 100
    base_time = datetime(2022, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)

    events = [make_event(i, base_time) for i in range(_NUM_EVENTS)]
    await task_run_recorder.record_bulk_task_run_events(events)

    for i in range(_NUM_EVENTS):
        task_run_id = events[i].resource["prefect.resource.id"].split(".")[-1]
        task_run = await read_task_run(
            session=session,
            task_run_id=task_run_id,
        )
        assert task_run is not None
        assert task_run.task_key == f"test-task-run-{i}"
        assert task_run.dynamic_key == f"test-task-run-{i}-dynamic"
        assert task_run.state_type == StateType.RUNNING

        states = await read_task_run_states(session, task_run.id)
        assert len(states) == 1
        state = states[0]
        assert state is not None
        assert state.type == StateType.RUNNING
        assert state.name == "Running"

    later_time = base_time + timedelta(minutes=1)
    for i, event in enumerate(events):
        event.id = UUID(generate_uuid_with_number(i + _NUM_EVENTS))
        event.occurred = later_time
        event.resource["prefect.state-timestamp"] = later_time.isoformat()
        event.resource["prefect.state-type"] = "COMPLETED"
        event.resource["prefect.state-name"] = "Completed"
        event.payload["validated_state"] = {
            "type": "COMPLETED",
            "name": "Completed",
            "message": "",
        }
        event.event = "prefect.task-run.Completed"
        event.received = later_time.isoformat()

    await task_run_recorder.record_bulk_task_run_events(events)

    for i in range(_NUM_EVENTS):
        task_run_id = events[i].resource["prefect.resource.id"].split(".")[-1]
        task_run = await read_task_run(
            session=session,
            task_run_id=task_run_id,
        )
        assert task_run is not None
        assert task_run.state_type == StateType.COMPLETED

        states = await read_task_run_states(session, task_run.id)
        assert len(states) == 2

        completed_state = next(
            state for state in states if state.type == StateType.COMPLETED
        )
        assert completed_state is not None
        assert completed_state.name == "Completed"


async def test_record_bulk_task_run_events_with_coalescing(session: AsyncSession):
    """Check that bulk recording of task run events coalesces multiple events for the same task run, keeping only the latest."""

    _NUM_EVENTS = 100
    base_time = datetime(2022, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)

    events = []
    for i in range(_NUM_EVENTS):
        running_event = make_event(i, base_time)
        events.append(running_event)

        completed_event = ReceivedEvent(**running_event.model_dump())
        completed_time = base_time + timedelta(minutes=15)
        completed_event.occurred = completed_time.isoformat()
        completed_event.id = UUID(generate_uuid_with_number(i + _NUM_EVENTS))
        completed_event.resource["prefect.state-timestamp"] = completed_time.isoformat()
        completed_event.resource["prefect.state-type"] = "COMPLETED"
        completed_event.resource["prefect.state-name"] = "Completed"
        completed_event.payload["validated_state"] = {
            "type": "COMPLETED",
            "name": "Completed",
            "message": "",
        }
        completed_event.event = "prefect.task-run.Completed"
        completed_event.received = completed_time.isoformat()
        events.append(completed_event)

    await task_run_recorder.record_bulk_task_run_events(events)

    for event in events:
        task_run_id = event.resource["prefect.resource.id"].split(".")[-1]
        task_run = await read_task_run(
            session=session,
            task_run_id=task_run_id,
        )
        assert task_run is not None
        assert task_run.state_type == StateType.COMPLETED

        states = await read_task_run_states(session, task_run.id)
        assert len(states) == 2
        assert set(state.type for state in states) == {
            StateType.RUNNING,
            StateType.COMPLETED,
        }


async def test_record_bulk_task_run_events_with_different_column_sets(
    session: AsyncSession,
):
    _NUM_EVENTS = 50
    base_time = datetime(2022, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)

    events = []
    for i in range(_NUM_EVENTS):
        if i % 4 == 0:
            events.append(
                make_event(i, base_time + timedelta(minutes=2), StateType.COMPLETED)
            )
        elif i % 2 == 0:
            events.append(
                make_event(i, base_time + timedelta(minutes=1), StateType.RUNNING)
            )
        else:
            events.append(make_event(i, base_time, StateType.PENDING))

    await task_run_recorder.record_bulk_task_run_events(events)

    for i, event in enumerate(events):
        task_run_id = event.resource["prefect.resource.id"].split(".")[-1]
        task_run = await read_task_run(
            session=session,
            task_run_id=task_run_id,
        )
        assert task_run is not None

        states = await read_task_run_states(session, task_run.id)
        assert len(states) == 1

        if i % 4 == 0:
            assert states[0].type == StateType.COMPLETED
        elif i % 2 == 0:
            assert states[0].type == StateType.RUNNING
        else:
            assert states[0].type == StateType.PENDING


async def test_subsequent_updates_move_update_timestamp(session: AsyncSession):
    # Note this timestamp is not what we're asserting on - we're checking the DB insert time via the updated field
    frozen_now = now("UTC")
    first_event = make_event(1, frozen_now, StateType.PENDING)
    second_event = make_event(1, frozen_now, StateType.RUNNING)

    await task_run_recorder.record_bulk_task_run_events([first_event])
    task_run = await read_task_run(
        session=session,
        task_run_id=first_event.resource["prefect.resource.id"].split(".")[-1],
    )
    assert task_run is not None
    first_update_timestamp = task_run.updated
    assert first_update_timestamp is not None

    await asyncio.sleep(0.1)  # Ensure time difference for updated timestamp
    await task_run_recorder.record_bulk_task_run_events([second_event])
    task_run = await read_task_run(
        session=session,
        task_run_id=second_event.resource["prefect.resource.id"].split(".")[-1],
    )
    assert task_run is not None
    second_update_timestamp = task_run.updated
    assert second_update_timestamp is not None

    assert second_update_timestamp > first_update_timestamp


async def test_event_retried_on_persist_failure(
    pending_event: ReceivedEvent,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Test that events are retried when record_bulk_task_run_events fails."""
    call_count = 0

    async def mock_record_bulk(events):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise Exception("Simulated DB failure")

    monkeypatch.setattr(
        "prefect.server.services.task_run_recorder.record_bulk_task_run_events",
        mock_record_bulk,
    )

    async with task_run_recorder.consumer(
        write_batch_size=1, flush_every=1, max_persist_retries=2
    ) as handler:
        with caplog.at_level("ERROR"):
            await handler(message(pending_event))
            await asyncio.sleep(1.5)

    assert call_count == 2
    assert "1 to retry" in caplog.text
    assert "0 dropped" in caplog.text


async def test_event_dropped_after_max_retries_exceeded(
    pending_event: ReceivedEvent,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Test that events are dropped after exceeding max_persist_retries."""
    call_count = 0

    async def mock_record_bulk(events):
        nonlocal call_count
        call_count += 1
        raise Exception("Simulated persistent DB failure")

    monkeypatch.setattr(
        "prefect.server.services.task_run_recorder.record_bulk_task_run_events",
        mock_record_bulk,
    )

    async with task_run_recorder.consumer(
        write_batch_size=1, flush_every=1, max_persist_retries=1
    ) as handler:
        with caplog.at_level("ERROR"):
            await handler(message(pending_event))
            await asyncio.sleep(1.5)

    assert call_count == 2
    assert "Dropping event" in caplog.text
    assert "after 2 failed attempts" in caplog.text
    assert "1 dropped" in caplog.text


async def test_periodic_flush_survives_dropped_events(
    pending_event: ReceivedEvent,
    monkeypatch: pytest.MonkeyPatch,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/21057

    `flush()` re-raises when an event is dropped after exhausting persist
    retries. If that exception propagates out of `flush_periodically`, the
    periodic flush task dies silently (it is only cancelled, never awaited)
    and queued events are stranded until the next incoming message — or
    forever, once the queue backlog exceeds the write batch size.
    """
    poison = pending_event
    good = pending_event.model_copy(update={"id": uuid4()})
    recorded: list[ReceivedEvent] = []
    flush_attempts = 0

    async def mock_record_bulk(events: list[ReceivedEvent]):
        nonlocal flush_attempts
        flush_attempts += 1
        if any(e.id == poison.id for e in events):
            raise Exception("Simulated persistent DB failure")
        recorded.extend(events)

    monkeypatch.setattr(
        "prefect.server.services.task_run_recorder.record_bulk_task_run_events",
        mock_record_bulk,
    )

    # write_batch_size > 1 so message_handler never flushes; only the
    # periodic flush task can persist these events
    async with task_run_recorder.consumer(
        write_batch_size=10, flush_every=1, max_persist_retries=0
    ) as handler:
        await handler(message(poison))

        # first periodic flush drops the poison event and re-raises
        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                assert flush_attempts >= 1
        assert len(recorded) == 0

        await handler(message(good))

        # the periodic flush task must still be alive to persist this event;
        # assert before exiting the context, since teardown also flushes
        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                assert [e.id for e in recorded] == [good.id]


async def test_periodic_flush_survives_cancelled_error_from_database(
    pending_event: ReceivedEvent,
    monkeypatch: pytest.MonkeyPatch,
):
    """During a database outage, the driver can raise CancelledError from a
    write. That must not end periodic flushing or lose the batch."""
    first = pending_event
    second = pending_event.model_copy(update={"id": uuid4()})
    recorded: list[ReceivedEvent] = []
    flush_attempts = 0

    async def mock_record_bulk(events: list[ReceivedEvent]):
        nonlocal flush_attempts
        flush_attempts += 1
        if flush_attempts == 1:
            raise asyncio.CancelledError()
        recorded.extend(events)

    monkeypatch.setattr(
        "prefect.server.services.task_run_recorder.record_bulk_task_run_events",
        mock_record_bulk,
    )

    # write_batch_size > 1 so message_handler never flushes; only the
    # periodic flush task can persist these events
    async with task_run_recorder.consumer(
        write_batch_size=10, flush_every=1
    ) as handler:
        await handler(message(first))

        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                assert [e.id for e in recorded] == [first.id]

        await handler(message(second))

        # assert before exiting the context, since teardown also flushes
        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                assert [e.id for e in recorded] == [first.id, second.id]


async def test_cancelled_error_from_database_counts_toward_retry_limit(
    pending_event: ReceivedEvent,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    flush_attempts = 0

    async def mock_record_bulk(events: list[ReceivedEvent]):
        nonlocal flush_attempts
        flush_attempts += 1
        raise asyncio.CancelledError()

    monkeypatch.setattr(
        "prefect.server.services.task_run_recorder.record_bulk_task_run_events",
        mock_record_bulk,
    )

    async with task_run_recorder.consumer(
        write_batch_size=10, flush_every=1, max_persist_retries=1
    ) as handler:
        await handler(message(pending_event))

        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                assert f"Dropping event {pending_event.id}" in caplog.text

    assert flush_attempts == 2


async def test_inline_flush_survives_cancelled_error_from_database(
    pending_event: ReceivedEvent,
    monkeypatch: pytest.MonkeyPatch,
):
    """A CancelledError raised by the database during a batch-triggered flush
    must not escape the handler, since that would stop the consumer task that
    called it. The batch must be kept and recorded by a later flush."""
    first = pending_event
    second = pending_event.model_copy(update={"id": uuid4()})
    recorded: list[ReceivedEvent] = []
    flush_attempts = 0

    async def mock_record_bulk(events: list[ReceivedEvent]):
        nonlocal flush_attempts
        flush_attempts += 1
        if flush_attempts == 1:
            raise asyncio.CancelledError()
        recorded.extend(events)

    monkeypatch.setattr(
        "prefect.server.services.task_run_recorder.record_bulk_task_run_events",
        mock_record_bulk,
    )

    # write_batch_size=1 so every message flushes inline; the periodic flush
    # never runs
    async with task_run_recorder.consumer(
        write_batch_size=1, flush_every=3600
    ) as handler:
        await handler(message(first))
        await handler(message(second))

        # assert before exiting the context, since teardown also flushes
        assert [e.id for e in recorded] == [first.id]

    assert [e.id for e in recorded] == [first.id, second.id]


async def test_inline_flush_propagates_task_cancellation(
    pending_event: ReceivedEvent,
    monkeypatch: pytest.MonkeyPatch,
):
    """Cancelling the task running a batch-triggered flush must still cancel it,
    and the batch it was writing must be recorded by the final flush."""
    write_started = asyncio.Event()
    recorded: list[ReceivedEvent] = []
    flush_attempts = 0

    async def mock_record_bulk(events: list[ReceivedEvent]):
        nonlocal flush_attempts
        flush_attempts += 1
        if flush_attempts == 1:
            write_started.set()
            await asyncio.sleep(100)
        recorded.extend(events)

    monkeypatch.setattr(
        "prefect.server.services.task_run_recorder.record_bulk_task_run_events",
        mock_record_bulk,
    )

    async with task_run_recorder.consumer(
        write_batch_size=1, flush_every=3600
    ) as handler:
        handling = asyncio.create_task(handler(message(pending_event)))
        await asyncio.wait_for(write_started.wait(), timeout=5)

        handling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handling

    assert [e.id for e in recorded] == [pending_event.id]


def make_event_with_flow_run(
    task_run_id: str,
    flow_run_id: Optional[str],
    task_key: str,
    dynamic_key: str,
    state_ts: datetime,
    state_type: StateType = StateType.RUNNING,
    task_run_fields: Optional[dict[str, Any]] = None,
) -> ReceivedEvent:
    """`flow_run_id=None` omits the `flow-run` related resource entirely, which is
    how an event for a task run with no flow run arrives.
    """
    state_ts_str = state_ts.isoformat()
    return ReceivedEvent(
        occurred=state_ts_str,
        event=f"prefect.task-run.{state_type.name.title()}",
        resource={
            "prefect.resource.id": f"prefect.task-run.{task_run_id}",
            "prefect.resource.name": "test-task-run",
            "prefect.state-message": "",
            "prefect.state-name": state_type.name.title(),
            "prefect.state-timestamp": state_ts_str,
            "prefect.state-type": state_type.name,
            "prefect.orchestration": "client",
        },
        related=[
            {
                "prefect.resource.id": f"prefect.flow-run.{flow_run_id}",
                "prefect.resource.role": "flow-run",
            },
        ]
        if flow_run_id is not None
        else [],
        payload={
            "intended": {"from": "PENDING", "to": state_type.name},
            "validated_state": {
                "type": state_type.name,
                "name": state_type.name.title(),
                "message": "",
            },
            "task_run": {
                "name": "test-task-run",
                "task_key": task_key,
                "dynamic_key": dynamic_key,
                **(task_run_fields or {}),
            },
        },
        account=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        workspace=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        received=state_ts_str,
        id=uuid4(),
        follows=None,
    )


BASE_TIME = datetime(2024, 1, 1, tzinfo=timezone.utc)


def upsert_event(
    flow_run_id: Optional[str],
    key: Any = 0,
    *,
    task_run_id: Optional[str] = None,
    minutes: int = 0,
    state_type: StateType = StateType.RUNNING,
    **task_run_fields: Any,
) -> ReceivedEvent:
    """A task run event whose natural key is derived from `key`."""
    return make_event_with_flow_run(
        task_run_id=task_run_id or str(uuid4()),
        flow_run_id=flow_run_id,
        task_key=f"task-{key}",
        dynamic_key=f"dyn-{key}",
        state_ts=BASE_TIME + timedelta(minutes=minutes),
        state_type=state_type,
        task_run_fields=task_run_fields or None,
    )


async def test_bulk_upsert_natural_key_conflict_updates_existing_task_run(
    session: AsyncSession,
    flow_run,
):
    """When two sequential bulk upserts have different task_run_ids but the
    same (flow_run_id, task_key, dynamic_key), record_bulk_task_run_events
    updates the existing task run and attaches the state to its canonical id."""

    flow_run_id = str(flow_run.id)
    task_key = "my_task-abcdefg"
    dynamic_key = "1"
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)

    first_task_run_id = str(uuid4())
    second_task_run_id = str(uuid4())

    first_event = make_event_with_flow_run(
        task_run_id=first_task_run_id,
        flow_run_id=flow_run_id,
        task_key=task_key,
        dynamic_key=dynamic_key,
        state_ts=base_time,
        state_type=StateType.PENDING,
    )

    await task_run_recorder.record_bulk_task_run_events([first_event])

    task_run = await read_task_run(session=session, task_run_id=first_task_run_id)
    assert task_run is not None
    assert task_run.state_type == StateType.PENDING

    later_time = base_time + timedelta(minutes=1)
    second_event = make_event_with_flow_run(
        task_run_id=second_task_run_id,
        flow_run_id=flow_run_id,
        task_key=task_key,
        dynamic_key=dynamic_key,
        state_ts=later_time,
        state_type=StateType.RUNNING,
    )

    await task_run_recorder.record_bulk_task_run_events([second_event])

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=first_task_run_id)
    assert task_run is not None
    assert task_run.state_type == StateType.RUNNING

    duplicate_task_run = await read_task_run(
        session=session, task_run_id=second_task_run_id
    )
    assert duplicate_task_run is None

    states = await read_task_run_states(session, task_run.id)
    assert [state.type for state in states] == [StateType.PENDING, StateType.RUNNING]
    assert {state.task_run_id for state in states} == {task_run.id}
    assert {state.state_details.task_run_id for state in states} == {task_run.id}


async def test_single_upsert_with_natural_key_conflict_does_not_raise(
    session: AsyncSession,
    flow_run,
):
    """Same as the bulk test but for the single-event record_task_run_event path."""

    flow_run_id = str(flow_run.id)
    task_key = "my_task-abcdefg"
    dynamic_key = "2"
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)

    first_task_run_id = str(uuid4())
    second_task_run_id = str(uuid4())

    first_event = make_event_with_flow_run(
        task_run_id=first_task_run_id,
        flow_run_id=flow_run_id,
        task_key=task_key,
        dynamic_key=dynamic_key,
        state_ts=base_time,
        state_type=StateType.PENDING,
    )

    await task_run_recorder.record_task_run_event(first_event)

    task_run = await read_task_run(session=session, task_run_id=first_task_run_id)
    assert task_run is not None
    assert task_run.state_type == StateType.PENDING

    later_time = base_time + timedelta(minutes=1)
    second_event = make_event_with_flow_run(
        task_run_id=second_task_run_id,
        flow_run_id=flow_run_id,
        task_key=task_key,
        dynamic_key=dynamic_key,
        state_ts=later_time,
        state_type=StateType.RUNNING,
    )

    await task_run_recorder.record_task_run_event(second_event)

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=first_task_run_id)
    assert task_run is not None
    assert task_run.state_type == StateType.RUNNING

    duplicate_task_run = await read_task_run(
        session=session, task_run_id=second_task_run_id
    )
    assert duplicate_task_run is None

    states = await read_task_run_states(session, task_run.id)
    assert [state.type for state in states] == [StateType.PENDING, StateType.RUNNING]
    assert {state.task_run_id for state in states} == {task_run.id}
    assert {state.state_details.task_run_id for state in states} == {task_run.id}


async def test_bulk_upsert_id_conflict_updates_existing_task_run(
    session: AsyncSession,
    flow_run,
):
    """Task run recorder events can arrive after the task run row already exists."""

    flow_run_id = str(flow_run.id)
    task_run_id = str(uuid4())
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)

    first_event = make_event_with_flow_run(
        task_run_id=task_run_id,
        flow_run_id=flow_run_id,
        task_key="old-task-key",
        dynamic_key="old-dynamic-key",
        state_ts=base_time,
        state_type=StateType.PENDING,
    )

    await task_run_recorder.record_bulk_task_run_events([first_event])

    later_time = base_time + timedelta(minutes=1)
    second_event = make_event_with_flow_run(
        task_run_id=task_run_id,
        flow_run_id=flow_run_id,
        task_key="say_hello-8dfe6dff",
        dynamic_key="02130dc3-eae9-4d10-94b7-78e81c9e6724",
        state_ts=later_time,
        state_type=StateType.RUNNING,
    )

    await task_run_recorder.record_bulk_task_run_events([second_event])

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=task_run_id)
    assert task_run is not None
    assert task_run.task_key == "say_hello-8dfe6dff"
    assert task_run.dynamic_key == "02130dc3-eae9-4d10-94b7-78e81c9e6724"
    assert task_run.state_type == StateType.RUNNING

    states = await read_task_run_states(session, task_run.id)
    assert [state.type for state in states] == [StateType.PENDING, StateType.RUNNING]
    assert {state.task_run_id for state in states} == {task_run.id}
    assert {state.state_details.task_run_id for state in states} == {task_run.id}


async def test_bulk_upsert_ignores_stale_rows_without_skipping_other_rows(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """A stale row must not prevent other rows in the batch from being written."""
    flow_run_id = str(flow_run.id)
    task_run_ids = {key: str(uuid4()) for key in ("stale", "updated", "inserted")}

    await task_run_recorder.record_bulk_task_run_events(
        [
            upsert_event(
                flow_run_id,
                key,
                task_run_id=task_run_ids[key],
                minutes=minutes,
                state_type=state_type,
            )
            for key, minutes, state_type in (
                ("stale", 2, StateType.COMPLETED),
                ("updated", 0, StateType.PENDING),
            )
        ]
    )

    await task_run_recorder.record_bulk_task_run_events(
        [
            upsert_event(
                flow_run_id,
                key,
                task_run_id=task_run_ids[key],
                minutes=1,
                state_type=StateType.RUNNING,
            )
            for key in task_run_ids
        ]
    )

    session.expire_all()
    expected = {
        "stale": StateType.COMPLETED,
        "updated": StateType.RUNNING,
        "inserted": StateType.RUNNING,
    }
    for key, state_type in expected.items():
        task_run = await read_task_run(session=session, task_run_id=task_run_ids[key])
        assert task_run is not None
        assert task_run.state_type == state_type


async def test_bulk_upsert_coalesces_id_conflicts_in_same_batch(
    session: AsyncSession,
    flow_run,
):
    flow_run_id = str(flow_run.id)
    task_run_id = str(uuid4())
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)

    first_event = make_event_with_flow_run(
        task_run_id=task_run_id,
        flow_run_id=flow_run_id,
        task_key="old-task-key",
        dynamic_key="old-dynamic-key",
        state_ts=base_time,
        state_type=StateType.PENDING,
    )
    second_event = make_event_with_flow_run(
        task_run_id=task_run_id,
        flow_run_id=flow_run_id,
        task_key="say_hello-8dfe6dff",
        dynamic_key="02130dc3-eae9-4d10-94b7-78e81c9e6724",
        state_ts=base_time + timedelta(minutes=1),
        state_type=StateType.RUNNING,
    )
    extra_events = [
        make_event_with_flow_run(
            task_run_id=str(uuid4()),
            flow_run_id=flow_run_id,
            task_key=f"other-task-{i}",
            dynamic_key=f"other-dynamic-key-{i}",
            state_ts=base_time + timedelta(seconds=i),
            state_type=StateType.PENDING,
        )
        for i in range(25)
    ]

    await task_run_recorder.record_bulk_task_run_events(
        [first_event, *extra_events, second_event]
    )

    task_run = await read_task_run(session=session, task_run_id=task_run_id)
    assert task_run is not None
    assert task_run.task_key == "say_hello-8dfe6dff"
    assert task_run.dynamic_key == "02130dc3-eae9-4d10-94b7-78e81c9e6724"
    assert task_run.state_type == StateType.RUNNING

    states = await read_task_run_states(session, task_run.id)
    assert [state.type for state in states] == [StateType.PENDING, StateType.RUNNING]
    assert {state.task_run_id for state in states} == {task_run.id}
    assert {state.state_details.task_run_id for state in states} == {task_run.id}


async def test_bulk_upsert_keeps_existing_id_hidden_by_same_batch_conflict(
    session: AsyncSession,
    flow_run,
):
    flow_run_id = str(flow_run.id)
    task_run_id = str(uuid4())
    duplicate_task_run_id = str(uuid4())
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)

    first_event = make_event_with_flow_run(
        task_run_id=task_run_id,
        flow_run_id=flow_run_id,
        task_key="old-task-key",
        dynamic_key="old-dynamic-key",
        state_ts=base_time,
        state_type=StateType.PENDING,
    )

    await task_run_recorder.record_bulk_task_run_events([first_event])

    await task_run_recorder.record_bulk_task_run_events(
        [
            make_event_with_flow_run(
                task_run_id=task_run_id,
                flow_run_id=flow_run_id,
                task_key="new-task-key",
                dynamic_key="new-dynamic-key",
                state_ts=base_time + timedelta(minutes=1),
                state_type=StateType.RUNNING,
            ),
            make_event_with_flow_run(
                task_run_id=duplicate_task_run_id,
                flow_run_id=flow_run_id,
                task_key="new-task-key",
                dynamic_key="new-dynamic-key",
                state_ts=base_time + timedelta(minutes=2),
                state_type=StateType.COMPLETED,
            ),
        ]
    )

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=task_run_id)
    assert task_run is not None
    assert task_run.task_key == "new-task-key"
    assert task_run.dynamic_key == "new-dynamic-key"
    assert task_run.state_type == StateType.COMPLETED

    duplicate_task_run = await read_task_run(
        session=session, task_run_id=duplicate_task_run_id
    )
    assert duplicate_task_run is None

    states = await read_task_run_states(session, task_run.id)
    assert [state.type for state in states] == [
        StateType.PENDING,
        StateType.RUNNING,
        StateType.COMPLETED,
    ]
    assert {state.task_run_id for state in states} == {task_run.id}
    assert {state.state_details.task_run_id for state in states} == {task_run.id}


async def test_bulk_upsert_canonical_id_rewrite_does_not_raise_key_error(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """A conflict-target rewrite must not strand the row's canonical-id lookup.

    The rewrite changes `task_run.id`, and so the upsert key of a winning row
    that has no flow run. That raised `KeyError`, which is not an `IntegrityError`
    and so was never retried: `flush()` requeued the batch and eventually dropped
    every event in it.
    """
    flow_run_id = str(flow_run.id)
    canonical, orphan = str(uuid4()), str(uuid4())

    # An existing task run holds the natural key under an id this flush never sees.
    await task_run_recorder.record_bulk_task_run_events(
        [upsert_event(flow_run_id, task_run_id=canonical, state_type=StateType.PENDING)]
    )

    # Two events share an id but disagree about the flow run. The later one wins
    # the coalesce, and it has no flow run, so it keys on ("id", orphan).
    await task_run_recorder.record_bulk_task_run_events(
        [
            upsert_event(flow_run_id, task_run_id=orphan, minutes=1),
            upsert_event(
                None, task_run_id=orphan, minutes=2, state_type=StateType.COMPLETED
            ),
        ]
    )

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=canonical)
    assert task_run is not None
    assert task_run.state_type == StateType.COMPLETED
    assert await read_task_run(session=session, task_run_id=orphan) is None

    states = await read_task_run_states(session, task_run.id)
    assert [state.type for state in states] == [
        StateType.PENDING,
        StateType.RUNNING,
        StateType.COMPLETED,
    ]


async def test_bulk_upsert_coalesces_natural_key_conflicts_in_same_batch(
    session: AsyncSession,
    flow_run,
):
    flow_run_id = str(flow_run.id)
    task_key = "my_task-abcdefg"
    dynamic_key = "3"
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)

    first_task_run_id = str(uuid4())
    second_task_run_id = str(uuid4())

    first_event = make_event_with_flow_run(
        task_run_id=first_task_run_id,
        flow_run_id=flow_run_id,
        task_key=task_key,
        dynamic_key=dynamic_key,
        state_ts=base_time,
        state_type=StateType.PENDING,
    )
    second_event = make_event_with_flow_run(
        task_run_id=second_task_run_id,
        flow_run_id=flow_run_id,
        task_key=task_key,
        dynamic_key=dynamic_key,
        state_ts=base_time + timedelta(minutes=1),
        state_type=StateType.RUNNING,
    )

    await task_run_recorder.record_bulk_task_run_events([first_event, second_event])

    task_run = await read_task_run(session=session, task_run_id=second_task_run_id)
    assert task_run is not None
    assert task_run.state_type == StateType.RUNNING

    duplicate_task_run = await read_task_run(
        session=session, task_run_id=first_task_run_id
    )
    assert duplicate_task_run is None

    states = await read_task_run_states(session, task_run.id)
    assert [state.type for state in states] == [StateType.PENDING, StateType.RUNNING]
    assert {state.task_run_id for state in states} == {task_run.id}
    assert {state.state_details.task_run_id for state in states} == {task_run.id}


async def test_bulk_insert_handles_shuffled_interleaved_events(
    session: AsyncSession,
    flow_run,
):
    """Bulk insert with shuffled, interleaved events for multiple tasks —
    including causal `follows` chains and a duplicate event — produces the
    correct final state for every task."""
    import random

    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    flow_run_id = str(flow_run.id)
    all_events: list[ReceivedEvent] = []
    task_run_ids: list[str] = []

    for i in range(5):
        task_run_id = str(uuid4())
        task_run_ids.append(task_run_id)
        pending_id, running_id, completed_id = uuid4(), uuid4(), uuid4()

        for event_id, follows, state_type, offset in [
            (pending_id, None, StateType.PENDING, 0),
            (running_id, pending_id, StateType.RUNNING, 1),
            (completed_id, running_id, StateType.COMPLETED, 2),
        ]:
            event = make_event_with_flow_run(
                task_run_id=task_run_id,
                flow_run_id=flow_run_id,
                task_key=f"task-{i}",
                dynamic_key=f"task-{i}-dyn",
                state_ts=base_time + timedelta(seconds=i * 10 + offset),
                state_type=state_type,
            )
            event.id = event_id
            event.follows = follows
            all_events.append(event)

    random.seed(42)
    random.shuffle(all_events)
    all_events.append(all_events[0].model_copy())  # duplicate event

    await task_run_recorder.record_bulk_task_run_events(all_events)

    for task_run_id in task_run_ids:
        task_run = await read_task_run(session=session, task_run_id=task_run_id)
        assert task_run is not None
        assert task_run.state_type == StateType.COMPLETED

        states = await read_task_run_states(session, task_run.id)
        assert {s.type for s in states} == {
            StateType.PENDING,
            StateType.RUNNING,
            StateType.COMPLETED,
        }


TASK_RUN_INSERT = re.compile(
    r"INSERT INTO task_run \((?P<columns>[^)]*)\) VALUES (?P<values>.*?)"
    r"(?: ON CONFLICT|$)",
    re.DOTALL,
)
VALUES_ROW = re.compile(r"\(([^()]*)\)")


@dataclass(frozen=True)
class ExecutedUpsert:
    """One `task_run` upsert, as the database driver received it."""

    sql: str
    parameters: Sequence[Any] | Mapping[str, Any]

    @property
    def columns(self) -> list[str]:
        """The single column list every row of the statement shares."""
        return [column.strip() for column in self._match["columns"].split(",")]

    @property
    def rows(self) -> list[dict[str, Any]]:
        """The `VALUES` rows, re-read from the statement and its bind values.

        Values are the ones the driver was given, so a column carrying a
        database type decorator (`id`, `flow_run_id`) arrives in its stored
        form. A driver taking positional parameters gets them flattened, in the
        order the placeholders appear.
        """
        columns = self.columns
        remaining = (
            None
            if isinstance(self.parameters, Mapping)
            else iter(self.parameters)  # positional paramstyle
        )

        rows: list[dict[str, Any]] = []
        for row in VALUES_ROW.findall(self._match["values"]):
            placeholders = [placeholder.strip() for placeholder in row.split(",")]
            assert len(placeholders) == len(columns), self.sql
            if remaining is None:
                assert isinstance(self.parameters, Mapping)
                # a value SQLAlchemy repeats across rows keeps one bind, so read
                # each row through its own placeholders rather than by column
                values = [
                    self.parameters[placeholder.removeprefix(":")]
                    for placeholder in placeholders
                ]
            else:
                values = [next(remaining) for _ in placeholders]
            rows.append(dict(zip(columns, values)))
        return rows

    @property
    def _match(self) -> re.Match[str]:
        match = TASK_RUN_INSERT.search(self.sql)
        assert match is not None, self.sql
        return match


@asynccontextmanager
async def capture_task_run_upserts() -> AsyncGenerator[list[ExecutedUpsert], None]:
    """Every `task_run` upsert the recorder executes, in order.

    Listens for SQLAlchemy's `before_cursor_execute` event, which is documented
    engine instrumentation and fires with the final SQL text and bind values,
    after compilation. So these are the statements the database ran, whatever
    they were built from.
    """
    captured: list[ExecutedUpsert] = []
    engine = await provide_database_interface().engine()

    def before_cursor_execute(
        conn: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        if TASK_RUN_INSERT.search(statement):
            snapshot = (
                dict(parameters)
                if isinstance(parameters, Mapping)
                else list(parameters)
            )
            captured.append(ExecutedUpsert(statement, snapshot))

    sa.event.listen(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield captured
    finally:
        sa.event.remove(
            engine.sync_engine, "before_cursor_execute", before_cursor_execute
        )


async def test_bulk_upserts_are_sorted_by_conflict_key(
    session: AsyncSession,
    flow_run,
):
    """Bulk upsert VALUES are sorted by conflict key so concurrent recorders
    acquire row-level locks in the same order, preventing deadlocks."""
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    flow_run_id = str(flow_run.id)
    task_run_ids = [str(uuid4()) for _ in range(10)]

    events = [
        make_event_with_flow_run(
            task_run_id=tid,
            flow_run_id=flow_run_id,
            task_key=f"task-{tid}",
            dynamic_key=f"dyn-{tid}",
            state_ts=base_time,
            state_type=StateType.RUNNING,
        )
        for tid in task_run_ids
    ]

    async with capture_task_run_upserts() as statements:
        await task_run_recorder.record_bulk_task_run_events(events)

    assert len(statements) > 0
    for statement in statements:
        keys = [
            (row["flow_run_id"], row["task_key"], row["dynamic_key"])
            for row in statement.rows
        ]
        assert keys == sorted(keys)


async def test_bulk_upserts_preserve_global_conflict_key_order_across_column_groups(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """Rows with different insert column signatures still execute in global order.

    Bulk inserts must split rows by column signature, but collecting all matching
    signatures together can reorder already-sorted conflict keys and reintroduce
    lock-order inversions across concurrent recorders.
    """
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    flow_run_id = str(flow_run.id)
    events: list[ReceivedEvent] = []

    for i in reversed(range(6)):
        event = make_event_with_flow_run(
            task_run_id=str(uuid4()),
            flow_run_id=flow_run_id,
            task_key=f"task-{i:02d}",
            dynamic_key=f"dyn-{i:02d}",
            state_ts=base_time,
            state_type=StateType.RUNNING,
        )
        if i % 2 == 0:
            event.payload["task_run"]["run_count"] = i + 1
        events.append(event)

    async with capture_task_run_upserts() as statements:
        await task_run_recorder.record_bulk_task_run_events(events)

    captured_keys = [
        (row["flow_run_id"], row["task_key"], row["dynamic_key"])
        for statement in statements
        for row in statement.rows
    ]
    assert [key[1] for key in captured_keys] == [f"task-{i:02d}" for i in range(6)]
    assert captured_keys == sorted(captured_keys)


async def test_bulk_upsert_retries_once_on_integrity_error(
    session: AsyncSession,
    flow_run: FlowRun,
    monkeypatch: pytest.MonkeyPatch,
):
    """Regression test for #21807.

    Two concurrent recorder instances can race when one batch's existence-check
    SELECT runs before the other batch's INSERT commits, causing the second
    batch to choose the wrong ON CONFLICT target and raise an IntegrityError on
    the primary key. `record_bulk_task_run_events` retries once on
    `IntegrityError` so the SELECT re-runs against the now-visible row and the
    upsert resolves to the correct conflict target.
    """
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    event = make_event_with_flow_run(
        task_run_id=str(uuid4()),
        flow_run_id=str(flow_run.id),
        task_key="my_task-abcdefg",
        dynamic_key="1",
        state_ts=base_time,
        state_type=StateType.RUNNING,
    )

    call_count = 0
    real = task_run_recorder._record_bulk_task_run_events

    async def flaky(events: list[ReceivedEvent]) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise IntegrityError("simulated", None, Exception("pk_task_run"))
        await real(events)

    monkeypatch.setattr(task_run_recorder, "_record_bulk_task_run_events", flaky)

    await task_run_recorder.record_bulk_task_run_events([event])

    assert call_count == 2
    task_run_id = UUID(event.resource["prefect.resource.id"].split(".")[-1])
    persisted = await read_task_run(session=session, task_run_id=task_run_id)
    assert persisted is not None
    assert persisted.state_type == StateType.RUNNING


async def test_bulk_upsert_raises_after_max_retries_on_integrity_error(
    flow_run: FlowRun,
    monkeypatch: pytest.MonkeyPatch,
):
    """If the IntegrityError persists across retries, propagate it so the
    consumer can re-queue the batch via its own retry loop."""
    base_time = datetime(2024, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
    event = make_event_with_flow_run(
        task_run_id=str(uuid4()),
        flow_run_id=str(flow_run.id),
        task_key="my_task-abcdefg",
        dynamic_key="1",
        state_ts=base_time,
        state_type=StateType.RUNNING,
    )

    call_count = 0

    async def always_fails(events: list[ReceivedEvent]) -> None:
        nonlocal call_count
        call_count += 1
        raise IntegrityError("simulated", None, Exception("pk_task_run"))

    monkeypatch.setattr(task_run_recorder, "_record_bulk_task_run_events", always_fails)

    with pytest.raises(IntegrityError):
        await task_run_recorder.record_bulk_task_run_events([event])

    assert call_count == 2


def upsert_sort_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """The conflict key the recorder sorts by, recovered from an inserted row."""
    if row.get("flow_run_id") is None:
        return ("id", row["id"])
    return ("natural-key", row["flow_run_id"], row["task_key"], row["dynamic_key"])


async def test_bulk_upsert_never_repeats_a_conflict_target_in_one_statement(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """Two distinct conflict groups can resolve to the same canonical id.

    Merged into one statement, PostgreSQL raises `ON CONFLICT DO UPDATE command
    cannot affect row a second time`, which is not an `IntegrityError` and so is
    never retried. SQLite silently applies last-write-wins instead.
    """
    flow_run_id = str(flow_run.id)
    canonical, orphan = str(uuid4()), str(uuid4())

    await task_run_recorder.record_bulk_task_run_events(
        [upsert_event(flow_run_id, task_run_id=canonical, state_type=StateType.PENDING)]
    )

    async with capture_task_run_upserts() as statements:
        await task_run_recorder.record_bulk_task_run_events(
            [
                # already exists under its own id; `start_time` keeps the column
                # sets apart, so only the repeated-target rule can split these
                upsert_event(
                    None,
                    task_run_id=canonical,
                    minutes=1,
                    start_time=BASE_TIME.isoformat(),
                ),
                # a separate group, rewritten onto `canonical` because its
                # sibling contributes the natural key that already exists
                upsert_event(flow_run_id, task_run_id=orphan, minutes=2),
                upsert_event(
                    None,
                    task_run_id=orphan,
                    minutes=3,
                    state_type=StateType.COMPLETED,
                ),
            ]
        )

    assert len(statements) == 2
    for statement in statements:
        ids = [row["id"] for row in statement.rows]
        assert len(set(ids)) == len(ids)

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=canonical)
    assert task_run is not None
    assert task_run.state_type == StateType.COMPLETED
    assert await read_task_run(session=session, task_run_id=orphan) is None
    assert len(await read_task_run_states(session, task_run.id)) == 4


async def test_bulk_upsert_detaches_a_task_run_from_its_flow_run(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """`flow_run_id` is held out of `fillable`, so it keeps a plain
    `excluded.flow_run_id` and an event that drops its `flow-run` related
    resource still clears the column rather than coalescing the old value back.
    """
    task_run_id = str(uuid4())

    await task_run_recorder.record_bulk_task_run_events(
        [upsert_event(str(flow_run.id), task_run_id=task_run_id)]
    )
    await task_run_recorder.record_bulk_task_run_events(
        [upsert_event(None, task_run_id=task_run_id, minutes=1)]
    )

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=task_run_id)
    assert task_run is not None
    assert task_run.flow_run_id is None


async def test_bulk_upsert_drops_events_for_missing_flow_runs(
    session: AsyncSession,
    flow_run: FlowRun,
    caplog: pytest.LogCaptureFixture,
):
    """An event whose flow run does not exist would violate the `flow_run_id`
    foreign key and fail the whole batch, so it is dropped on its own and the
    rest of the batch is recorded.
    """
    flow_run_id = flow_run.id
    valid_task_run_id = str(uuid4())
    orphan_task_run_id = str(uuid4())
    missing_flow_run_id = str(uuid4())
    orphan = upsert_event(missing_flow_run_id, 1, task_run_id=orphan_task_run_id)

    with caplog.at_level("WARNING"):
        await task_run_recorder.record_bulk_task_run_events(
            [
                upsert_event(str(flow_run_id), 0, task_run_id=valid_task_run_id),
                orphan,
                upsert_event(None, 2),
            ]
        )

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=valid_task_run_id)
    assert task_run is not None
    assert task_run.flow_run_id == flow_run_id
    assert len(await read_task_run_states(session, task_run.id)) == 1

    assert await read_task_run(session=session, task_run_id=orphan_task_run_id) is None
    assert str(orphan.id) in caplog.text
    assert missing_flow_run_id in caplog.text


async def test_bulk_upsert_with_only_events_for_missing_flow_runs(
    session: AsyncSession,
):
    task_run_id = str(uuid4())

    await task_run_recorder.record_bulk_task_run_events(
        [upsert_event(str(uuid4()), task_run_id=task_run_id)]
    )

    assert await read_task_run(session=session, task_run_id=task_run_id) is None


async def test_consumer_records_batch_containing_event_for_missing_flow_run(
    session: AsyncSession,
    flow_run: FlowRun,
    caplog: pytest.LogCaptureFixture,
):
    """Regression test for https://github.com/PrefectHQ/prefect/issues/23663"""
    valid_task_run_id = str(uuid4())

    async with task_run_recorder.consumer(
        write_batch_size=2, flush_every=1, max_persist_retries=0
    ) as handler:
        with caplog.at_level("ERROR"):
            await handler(message(upsert_event(str(uuid4()), 0)))
            await handler(
                message(
                    upsert_event(str(flow_run.id), 1, task_run_id=valid_task_run_id)
                )
            )

    assert "Error flushing" not in caplog.text
    session.expire_all()
    assert await read_task_run(session=session, task_run_id=valid_task_run_id)


async def test_bulk_upsert_statements_stay_within_the_parameter_budget(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """`max_rows` must bound the bind parameters a statement carries, not rows
    times keys.

    SQLAlchemy renders a parameter for every column carrying a Python-side
    default whether or not the row supplies it, so a budget derived from the
    keys actually inserted would be breached silently.
    """
    budget = 200

    with patch.object(task_run_recorder, "get_max_query_parameters", lambda: budget):
        async with capture_task_run_upserts() as statements:
            await task_run_recorder.record_bulk_task_run_events(
                [upsert_event(str(flow_run.id), i) for i in range(20)]
            )

    assert len(statements) > 1, "the flush must be split for this to prove anything"
    for statement in statements:
        assert len(statement.parameters) <= budget


async def test_bulk_upserts_preserve_global_order_across_conflict_targets(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """Segments are contiguous blocks, so mixed conflict targets stay in order."""
    events = [
        upsert_event(
            # every other event has no flow run, so takes an "id" conflict target
            str(flow_run.id) if i % 2 else None,
            f"{i:02d}",
            **({"start_time": BASE_TIME.isoformat()} if i % 3 else {}),
        )
        for i in range(12)
    ]

    async with capture_task_run_upserts() as statements:
        await task_run_recorder.record_bulk_task_run_events(events)

    assert {
        "id" if statement.rows[0].get("flow_run_id") is None else "natural-key"
        for statement in statements
    } == {"id", "natural-key"}, "the flush must exercise both conflict targets"

    keys = [upsert_sort_key(row) for statement in statements for row in statement.rows]
    assert len(keys) == 12
    assert keys == sorted(keys)


async def test_bulk_upsert_unions_fillable_columns_and_splits_on_defaulted_ones(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """`task_version` is fillable, so it widens a segment. SQLAlchemy builds a
    statement's column list from its first row, so the value only the second row
    supplies would otherwise vanish. `run_count` is NOT NULL with a Python-side
    default, so filling it would raise instead, and that segment has to close.
    """
    flow_run_id = str(flow_run.id)
    bare, versioned, counted = str(uuid4()), str(uuid4()), str(uuid4())

    async with capture_task_run_upserts() as statements:
        await task_run_recorder.record_bulk_task_run_events(
            [
                upsert_event(flow_run_id, 0, task_run_id=bare),
                upsert_event(flow_run_id, 1, task_run_id=versioned, task_version="v2"),
                upsert_event(flow_run_id, 2, task_run_id=counted, run_count=3),
            ]
        )

    assert [len(statement.rows) for statement in statements] == [2, 1]
    assert "task_version" in statements[0].columns

    session.expire_all()
    persisted = {
        task_run_id: await read_task_run(session=session, task_run_id=task_run_id)
        for task_run_id in (bare, versioned, counted)
    }
    assert persisted[versioned].task_version == "v2"
    assert persisted[bare].task_version is None
    # the omitted column took its default rather than a NULL fill
    assert persisted[bare].run_count == 0
    assert persisted[counted].run_count == 3


async def test_bulk_upsert_does_not_clobber_values_a_sibling_row_omits(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """Sharing a segment must not let one row's missing keys wipe another row's
    stored values. `labels` is the only fillable JSON column: SQLAlchemy would persist
    a `None` fill as JSON `null`, defeating `coalesce`, were it not for
    Prefect's `JSON` type setting `none_as_null=True`.
    """
    flow_run_id = str(flow_run.id)
    established, sibling = str(uuid4()), str(uuid4())
    stored = {"labels": {"team": "platform"}, "task_version": "v1"}
    overwrites = {"labels": {"team": "infra"}, "task_version": "v9"}

    await task_run_recorder.record_bulk_task_run_events(
        [upsert_event(flow_run_id, 0, task_run_id=established, **stored)]
    )

    async with capture_task_run_upserts() as statements:
        await task_run_recorder.record_bulk_task_run_events(
            [
                # carries neither of those...
                upsert_event(
                    flow_run_id,
                    0,
                    task_run_id=established,
                    minutes=1,
                    state_type=StateType.COMPLETED,
                ),
                # ...but shares a segment with a row that sets both
                upsert_event(
                    flow_run_id, 1, task_run_id=sibling, minutes=1, **overwrites
                ),
            ]
        )

    # pin the composition: without both rows in one statement this asserts nothing
    assert [len(statement.rows) for statement in statements] == [2]

    session.expire_all()
    task_run = await read_task_run(session=session, task_run_id=established)
    assert task_run is not None
    assert task_run.state_type == StateType.COMPLETED
    assert {key: getattr(task_run, key) for key in stored} == stored


async def test_bulk_upsert_clears_a_column_a_payload_sets_to_null(
    session: AsyncSession,
    flow_run: FlowRun,
):
    """`coalesce` must not swallow a real NULL.

    A row that omits `cache_key` has it NULL-filled and coalesced back, but a row
    that sets it to `null` is asking to clear it. With both in one flush the
    batch has to split, since one statement cannot mean both.
    """
    flow_run_id = str(flow_run.id)
    clears, keeps = str(uuid4()), str(uuid4())

    await task_run_recorder.record_bulk_task_run_events(
        [
            upsert_event(flow_run_id, 0, task_run_id=clears, cache_key="cache-000"),
            upsert_event(flow_run_id, 1, task_run_id=keeps, cache_key="cache-001"),
        ]
    )

    async with capture_task_run_upserts() as statements:
        await task_run_recorder.record_bulk_task_run_events(
            [
                upsert_event(
                    flow_run_id, 0, task_run_id=clears, minutes=1, cache_key=None
                ),
                upsert_event(flow_run_id, 1, task_run_id=keeps, minutes=1),
            ]
        )

    assert len(statements) == 2, "a real NULL and a NULL fill cannot share a statement"

    session.expire_all()
    cleared = await read_task_run(session=session, task_run_id=clears)
    kept = await read_task_run(session=session, task_run_id=keeps)
    assert cleared is not None and cleared.cache_key is None
    assert kept is not None and kept.cache_key == "cache-001"
