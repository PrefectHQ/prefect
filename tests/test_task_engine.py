import asyncio
import concurrent.futures
import logging
import os
import random
import time
from contextlib import AsyncExitStack
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Generator, List, Literal, Optional
from unittest import mock
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch
from uuid import UUID, uuid4

import anyio
import pydantic
import pytest

from prefect import Task, flow, tags, task
from prefect.cache_policies import FLOW_PARAMETERS, INPUTS, TASK_SOURCE
from prefect.client.orchestration import PrefectClient, SyncPrefectClient
from prefect.client.schemas import StateDetails
from prefect.client.schemas.filters import TaskRunFilter, TaskRunFilterName
from prefect.client.schemas.objects import FlowRun, StateType, TaskRun
from prefect.concurrency.asyncio import concurrency as aconcurrency
from prefect.concurrency.sync import concurrency
from prefect.context import (
    EngineContext,
    FlowRunContext,
    TaskRunContext,
    get_run_context,
)
from prefect.exceptions import CrashedRun, MissingResult, Pause, PrefectException
from prefect.filesystems import LocalFileSystem
from prefect.flow_engine import run_flow_async, run_flow_sync
from prefect.flow_runs import suspend_flow_run
from prefect.futures import PrefectConcurrentFuture
from prefect.locking.memory import MemoryLockManager
from prefect.logging import get_run_logger
from prefect.results import ResultRecord, ResultStore
from prefect.server.schemas.core import ConcurrencyLimitV2
from prefect.settings import PREFECT_TASK_DEFAULT_RETRIES, temporary_settings
from prefect.states import (
    AwaitingRetry,
    Completed,
    Failed,
    Pending,
    Running,
    State,
    Suspended,
    to_state_create,
)
from prefect.task_engine import (
    AsyncTaskRunEngine,
    SyncTaskRunEngine,
    run_task_async,
    run_task_sync,
)
from prefect.task_runners import ThreadPoolTaskRunner
from prefect.testing.utilities import exceptions_equal
from prefect.transactions import (
    AsyncTransaction,
    CommitMode,
    IsolationLevel,
    Transaction,
    atransaction,
    get_transaction,
    transaction,
)
from prefect.types._datetime import now
from prefect.utilities.annotations import opaque, quote
from prefect.utilities.callables import get_call_parameters
from prefect.utilities.engine import propose_state
from prefect.utilities.math import clamped_poisson_interval


@task
async def foo():
    return 42


class TestSyncTaskRunEngine:
    async def test_basic_init(self):
        engine = SyncTaskRunEngine(task=foo)
        assert isinstance(engine.task, Task)
        assert engine.task.name == "foo"
        assert engine.parameters == {}

    async def test_client_attribute_raises_informative_error(self):
        engine = SyncTaskRunEngine(task=foo)
        with pytest.raises(RuntimeError, match="not started"):
            engine.client

    async def test_client_attr_returns_client_after_starting(self):
        engine = SyncTaskRunEngine(task=foo)
        with engine.initialize_run():
            client = engine.client
            assert isinstance(client, SyncPrefectClient)

        with pytest.raises(RuntimeError, match="not started"):
            engine.client

    async def test_set_task_run_state(self):
        engine = SyncTaskRunEngine(task=foo)
        with engine.initialize_run():
            running_state = Running()

            new_state = engine.set_state(running_state)
            assert new_state == running_state

            completed_state = Completed()
            new_state = engine.set_state(completed_state)
            assert new_state == completed_state

    async def test_set_task_run_state_duplicated_timestamp(self):
        engine = SyncTaskRunEngine(task=foo)
        with engine.initialize_run():
            running_state = Running()
            completed_state = Completed()
            completed_state.timestamp = running_state.timestamp

            new_state = engine.set_state(running_state)
            assert new_state == running_state

            new_state = engine.set_state(completed_state)
            assert new_state == completed_state
            assert new_state.timestamp > running_state.timestamp

    def test_logs_message_when_submitted_tasks_end_in_pending(self, caplog):
        """
        If submitted tasks aren't waited on before a flow exits, they may fail to run
        because they're transition from PENDING to RUNNING is denied. This test ensures
        that a message is logged when this happens.
        """
        engine = SyncTaskRunEngine(task=foo)
        with engine.initialize_run():
            assert engine.state.is_pending()

        assert (
            "Please wait for all submitted tasks to complete before exiting your flow"
            in caplog.text
        )

    def test_doesnt_log_message_when_submitted_tasks_end_in_not_ready(self, caplog):
        """
        Regression test for tasks that didn't run because of upstream issues, not because of
        a lack of wait call. See https://github.com/PrefectHQ/prefect/issues/16848
        """

        engine = SyncTaskRunEngine(task=foo)
        with engine.initialize_run():
            assert engine.state.is_pending()
            engine.set_state(Pending(name="NotReady"))

        assert (
            "Please wait for all submitted tasks to complete before exiting your flow"
            not in caplog.text
        )


class TestAsyncTaskRunEngine:
    async def test_basic_init(self):
        engine = AsyncTaskRunEngine(task=foo)
        assert isinstance(engine.task, Task)
        assert engine.task.name == "foo"
        assert engine.parameters == {}

    async def test_client_attribute_raises_informative_error(self):
        engine = AsyncTaskRunEngine(task=foo)
        with pytest.raises(RuntimeError, match="not started"):
            engine.client

    async def test_client_attr_returns_client_after_starting(self):
        engine = AsyncTaskRunEngine(task=foo)
        async with engine.initialize_run():
            client = engine.client
            assert isinstance(client, PrefectClient)

        with pytest.raises(RuntimeError, match="not started"):
            engine.client

    async def test_set_task_run_state(self):
        engine = AsyncTaskRunEngine(task=foo)
        async with engine.initialize_run():
            running_state = Running()

            new_state = await engine.set_state(running_state)
            assert new_state == running_state

            completed_state = Completed()
            new_state = await engine.set_state(completed_state)
            assert new_state == completed_state

    async def test_set_task_run_state_duplicated_timestamp(self):
        engine = AsyncTaskRunEngine(task=foo)
        async with engine.initialize_run():
            running_state = Running()
            completed_state = Completed()
            completed_state.timestamp = running_state.timestamp

            new_state = await engine.set_state(running_state)
            assert new_state == running_state

            new_state = await engine.set_state(completed_state)
            assert new_state == completed_state
            assert new_state.timestamp > running_state.timestamp


class TestRunTask:
    def test_run_task_with_client_provided_uuid(
        self, sync_prefect_client, events_pipeline
    ):
        @task
        def foo():
            return 42

        task_run_id = uuid4()

        run_task_sync(foo, task_run_id=task_run_id)

        events_pipeline.process_events(_sync=True)

        task_run = sync_prefect_client.read_task_run(task_run_id)
        assert task_run.id == task_run_id

    async def test_with_provided_context(self, prefect_client):
        @flow
        def f():
            pass

        test_task_runner = ThreadPoolTaskRunner()
        flow_run = await prefect_client.create_flow_run(f)
        await propose_state(prefect_client, Running(), flow_run_id=flow_run.id)
        result_store = await ResultStore().update_for_flow(f)
        flow_run_context = EngineContext(
            flow=f,
            flow_run=flow_run,
            client=prefect_client,
            task_runner=test_task_runner,
            result_store=result_store,
            parameters={"x": "y"},
        )

        @task
        def foo():
            return FlowRunContext.get().flow_run.id

        context = {"flow_run_context": flow_run_context.serialize()}

        result = run_task_sync(foo, context=context)

        assert result == flow_run.id


class TestTaskRunsAsync:
    async def test_run_task_async_with_client_provided_uuid(
        self,
        prefect_client: PrefectClient,
        events_pipeline,
    ):
        @task
        async def foo():
            return 42

        task_run_id = uuid4()

        await run_task_async(foo, task_run_id=task_run_id)

        await events_pipeline.process_events()

        task_run = await prefect_client.read_task_run(task_run_id)
        assert task_run.id == task_run_id

    async def test_with_provided_context(self, prefect_client):
        @flow
        def f():
            pass

        test_task_runner = ThreadPoolTaskRunner()
        flow_run = await prefect_client.create_flow_run(f)
        await propose_state(prefect_client, Running(), flow_run_id=flow_run.id)
        result_store = await ResultStore().update_for_flow(f)
        flow_run_context = EngineContext(
            flow=f,
            flow_run=flow_run,
            client=prefect_client,
            task_runner=test_task_runner,
            result_store=result_store,
            parameters={"x": "y"},
        )

        @task
        async def foo():
            return FlowRunContext.get().flow_run.id

        context = {"flow_run_context": flow_run_context.serialize()}

        result = await run_task_async(foo, context=context)

        assert result == flow_run.id

    async def test_basic(self):
        @task
        async def foo():
            return 42

        result = await run_task_async(foo)

        assert result == 42

    async def test_with_params(self):
        @task
        async def bar(x: int, y: Optional[str] = None):
            return x, y

        parameters = get_call_parameters(bar.fn, (42,), dict(y="nate"))
        result = await run_task_async(bar, parameters=parameters)

        assert result == (42, "nate")

    async def test_with_args(self):
        @task
        async def f(*args):
            return args

        args = (42, "nate")
        result = await f(*args)
        assert result == args

    async def test_with_kwargs(self):
        @task
        async def f(**kwargs):
            return kwargs

        kwargs = dict(x=42, y="nate")
        result = await f(**kwargs)
        assert result == kwargs

    async def test_with_args_kwargs(self):
        @task
        async def f(*args, x, **kwargs):
            return args, x, kwargs

        result = await f(1, 2, x=5, y=6, z=7)
        assert result == ((1, 2), 5, dict(y=6, z=7))

    async def test_task_run_name(self, prefect_client, events_pipeline):
        @task(task_run_name="name is {x}")
        async def foo(x):
            return TaskRunContext.get().task_run.id

        result = await run_task_async(foo, parameters=dict(x="blue"))
        await events_pipeline.process_events()

        run = await prefect_client.read_task_run(result)

        assert run.name == "name is blue"

    async def test_get_run_logger(self, caplog):
        caplog.set_level(logging.CRITICAL)

        @task(task_run_name="test-run")
        async def my_log_task():
            get_run_logger().critical("hey yall")

        result = await run_task_async(my_log_task)

        assert result is None
        record = next((r for r in caplog.records if r.message == "hey yall"), None)
        assert record is not None, "Couldn't find expected log record"

        assert record.task_name == "my_log_task"
        assert record.task_run_name == "test-run"
        assert UUID(record.task_run_id)
        assert record.message == "hey yall"
        assert record.levelname == "CRITICAL"

    async def test_flow_run_id_is_set(self, prefect_client):
        flow_run_id = None

        @task
        async def foo():
            return TaskRunContext.get().task_run.flow_run_id

        @flow
        async def workflow():
            nonlocal flow_run_id
            flow_run_id = get_run_context().flow_run.id
            return await run_task_async(foo)

        assert await workflow() == flow_run_id

    async def test_task_ends_in_completed(self, prefect_client, events_pipeline):
        @task
        async def foo():
            return TaskRunContext.get().task_run.id

        result = await run_task_async(foo)
        await events_pipeline.process_events()

        run = await prefect_client.read_task_run(result)

        assert run.state_type == StateType.COMPLETED

    async def test_task_ends_in_failed(self, prefect_client, events_pipeline):
        ID = None

        @task
        async def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id
            raise ValueError("xyz")

        with pytest.raises(ValueError, match="xyz"):
            await run_task_async(foo)

        await events_pipeline.process_events()

        run = await prefect_client.read_task_run(ID)

        assert run.state_type == StateType.FAILED

    async def test_task_ends_in_failed_after_retrying(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task(retries=1)
        async def foo():
            nonlocal ID
            if ID is None:
                ID = TaskRunContext.get().task_run.id
                raise ValueError("xyz")
            else:
                return ID

        result = await run_task_async(foo)

        await events_pipeline.process_events()

        run = await prefect_client.read_task_run(result)

        assert run.state_type == StateType.COMPLETED

    async def test_task_tracks_nested_parent_as_dependency(
        self, prefect_client, events_pipeline
    ):
        @task
        async def inner():
            return TaskRunContext.get().task_run.id

        @task
        async def outer():
            id1 = await inner()
            return (id1, TaskRunContext.get().task_run.id)

        a, b = await run_task_async(outer)
        assert a != b

        await events_pipeline.process_events()

        # assertions on outer
        outer_run = await prefect_client.read_task_run(b)
        assert outer_run.task_inputs == {}

        # assertions on inner
        inner_run = await prefect_client.read_task_run(a)
        assert "__parents__" in inner_run.task_inputs
        assert inner_run.task_inputs["__parents__"][0].id == b

    async def test_multiple_nested_tasks_track_parent(
        self, prefect_client, events_pipeline
    ):
        @task
        def level_3():
            return TaskRunContext.get().task_run.id

        @task
        def level_2():
            id_3 = level_3()
            return TaskRunContext.get().task_run.id, id_3

        @task
        def level_1():
            id_2, id_3 = level_2()
            return TaskRunContext.get().task_run.id, id_2, id_3

        @flow
        def f():
            return level_1()

        id1, id2, id3 = f()
        assert id1 != id2 != id3

        await events_pipeline.process_events()

        for id_, parent_id in [(id3, id2), (id2, id1)]:
            run = await prefect_client.read_task_run(id_)
            assert "__parents__" in run.task_inputs
            assert run.task_inputs["__parents__"][0].id == parent_id

        run = await prefect_client.read_task_run(id1)
        assert "__parents__" not in run.task_inputs

    async def test_tasks_in_subflow_do_not_track_subflow_dummy_task_as_parent(
        self, prefect_client, events_pipeline
    ):
        """
        Ensures that tasks in a subflow do not track the subflow's dummy task as
        a parent.


        Setup:
            Flow (level_1)
            -> calls a subflow (level_2)
            -> which calls a task (level_3)

        We want to make sure that level_3 does not track level_2's dummy task as
        a parent.

        This shouldn't happen in the current engine because no context is
        actually opened for the dummy task.
        """

        @task
        def level_3():
            return TaskRunContext.get().task_run.id

        @flow
        def level_2():
            return level_3()

        @flow
        def level_1():
            return level_2()

        level_3_id = level_1()

        await events_pipeline.process_events()

        tr = await prefect_client.read_task_run(level_3_id)
        assert "__parents__" not in tr.task_inputs

    async def test_tasks_in_subflow_do_not_track_subflow_dummy_task_parent_as_parent(
        self, prefect_client, events_pipeline
    ):
        """
        Ensures that tasks in a subflow do not track the subflow's dummy task as
        a parent.

        Setup:
            Flow (level_1)
            -> calls a task (level_2)
            -> which calls a subflow (level_3)
            -> which calls a task (level_4)

        We want to make sure that level_4 does not track level_2 as a parent.
        """

        @task
        def level_4():
            return TaskRunContext.get().task_run.id

        @flow
        def level_3():
            return level_4()

        @task
        def level_2():
            return level_3()

        @flow
        def level_1():
            return level_2()

        level_4_id = level_1()

        await events_pipeline.process_events()

        tr = await prefect_client.read_task_run(level_4_id)

        assert "__parents__" not in tr.task_inputs

    async def test_task_runs_respect_result_persistence(
        self, prefect_client, events_pipeline
    ):
        @task(persist_result=False)
        async def no_persist():
            return TaskRunContext.get().task_run.id

        @task(persist_result=True)
        async def persist():
            return TaskRunContext.get().task_run.id

        # assert no persistence
        run_id = await run_task_async(no_persist)
        await events_pipeline.process_events()
        task_run = await prefect_client.read_task_run(run_id)
        api_state = task_run.state

        with pytest.raises(MissingResult):
            await api_state.result()

        # assert persistence
        run_id = await run_task_async(persist)
        await events_pipeline.process_events()
        task_run = await prefect_client.read_task_run(run_id)
        api_state = task_run.state

        assert await api_state.result() == run_id

    async def test_task_runs_respect_cache_key(self):
        @task(cache_key_fn=lambda *args, **kwargs: "key", persist_result=True)
        async def first():
            return 42

        @task(cache_key_fn=lambda *args, **kwargs: "key", persist_result=True)
        async def second():
            return 500

        one = await run_task_async(first)
        two = await run_task_async(second)

        assert one == 42
        assert two == 42

    async def test_task_run_states(
        self,
        prefect_client: PrefectClient,
        events_pipeline,
    ):
        @task
        async def foo():
            assert (ctx := TaskRunContext.get()) is not None
            return ctx.task_run.id

        task_run_id = await run_task_async(foo)
        assert isinstance(task_run_id, UUID)
        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "Completed",
        ]

    async def test_task_run_states_with_equal_timestamps(
        self,
        prefect_client,
        events_pipeline,
    ):
        @task
        async def foo():
            return TaskRunContext.get().task_run.id

        original_set_state = AsyncTaskRunEngine.set_state

        async def alter_new_state_timestamp(engine, state, force=False):
            """Give the new state the same timestamp as the current state."""
            state.timestamp = engine.task_run.state.timestamp
            return await original_set_state(engine, state, force=force)

        with patch.object(AsyncTaskRunEngine, "set_state", alter_new_state_timestamp):
            task_run_id = await run_task_async(foo)

            await events_pipeline.process_events()
            states = await prefect_client.read_task_run_states(task_run_id)

            state_names = [state.name for state in states]
            assert state_names == [
                "Pending",
                "Running",
                "Completed",
            ]
            assert states[0].timestamp < states[1].timestamp < states[2].timestamp


class TestTaskRunsSync:
    def test_basic(self):
        @task
        def foo():
            return 42

        result = run_task_sync(foo)
        assert result == 42

    def test_with_params(self):
        @task
        def bar(x: int, y: Optional[str] = None):
            return x, y

        parameters = get_call_parameters(bar.fn, (42,), dict(y="nate"))
        result = run_task_sync(bar, parameters=parameters)
        assert result == (42, "nate")

    def test_with_args(self):
        @task
        def f(*args):
            return args

        args = (42, "nate")
        result = f(*args)
        assert result == args

    def test_with_kwargs(self):
        @task
        def f(**kwargs):
            return kwargs

        kwargs = dict(x=42, y="nate")
        result = f(**kwargs)
        assert result == kwargs

    def test_with_args_kwargs(self):
        @task
        def f(*args, x, **kwargs):
            return args, x, kwargs

        result = f(1, 2, x=5, y=6, z=7)
        assert result == ((1, 2), 5, dict(y=6, z=7))

    async def test_task_run_name(self, prefect_client, events_pipeline):
        @task(task_run_name="name is {x}")
        def foo(x):
            return TaskRunContext.get().task_run.id

        result = run_task_sync(foo, parameters=dict(x="blue"))
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(result)
        assert run.name == "name is blue"

    def test_get_run_logger(self, caplog):
        caplog.set_level(logging.CRITICAL)

        @task(task_run_name="test-run")
        def my_log_task():
            get_run_logger().critical("hey yall")

        result = run_task_sync(my_log_task)

        assert result is None
        record = next((r for r in caplog.records if r.message == "hey yall"), None)
        assert record is not None, "Couldn't find expected log record"

        assert record.task_name == "my_log_task"
        assert record.task_run_name == "test-run"
        assert UUID(record.task_run_id)
        assert record.message == "hey yall"
        assert record.levelname == "CRITICAL"

    def test_flow_run_id_is_set(self, prefect_client):
        flow_run_id = None

        @task
        def foo():
            return TaskRunContext.get().task_run.flow_run_id

        @flow
        def workflow():
            nonlocal flow_run_id
            flow_run_id = get_run_context().flow_run.id
            return run_task_sync(foo)

        assert workflow() == flow_run_id

    async def test_task_ends_in_completed(self, prefect_client, events_pipeline):
        @task
        def foo():
            return TaskRunContext.get().task_run.id

        result = run_task_sync(foo)
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(result)

        assert run.state_type == StateType.COMPLETED

    async def test_task_ends_in_failed(self, prefect_client, events_pipeline):
        ID = None

        @task
        def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id
            raise ValueError("xyz")

        with pytest.raises(ValueError, match="xyz"):
            run_task_sync(foo)

        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(ID)

        assert run.state_type == StateType.FAILED

    async def test_task_ends_in_failed_after_retrying(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task(retries=1)
        def foo():
            nonlocal ID
            if ID is None:
                ID = TaskRunContext.get().task_run.id
                raise ValueError("xyz")
            else:
                return ID

        result = run_task_sync(foo)

        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(result)

        assert run.state_type == StateType.COMPLETED

    async def test_task_tracks_nested_parent_as_dependency(
        self, prefect_client, events_pipeline
    ):
        @task
        def inner():
            return TaskRunContext.get().task_run.id

        @task
        def outer():
            id1 = inner()
            return (id1, TaskRunContext.get().task_run.id)

        a, b = run_task_sync(outer)
        assert a != b
        await events_pipeline.process_events()

        # assertions on outer
        outer_run = await prefect_client.read_task_run(b)
        assert outer_run.task_inputs == {}

        # assertions on inner
        inner_run = await prefect_client.read_task_run(a)
        assert "__parents__" in inner_run.task_inputs
        assert inner_run.task_inputs["__parents__"][0].id == b

    async def test_task_runs_respect_result_persistence(
        self, prefect_client, events_pipeline
    ):
        @task(persist_result=False)
        def no_persist():
            ctx = TaskRunContext.get()
            assert ctx
            return ctx.task_run.id

        @task(persist_result=True)
        def persist():
            ctx = TaskRunContext.get()
            assert ctx
            return ctx.task_run.id

        # assert no persistence
        run_id = run_task_sync(no_persist)
        await events_pipeline.process_events()
        task_run = await prefect_client.read_task_run(run_id)
        api_state = task_run.state

        with pytest.raises(MissingResult):
            await api_state.result()

        # assert persistence
        run_id = run_task_sync(persist)
        await events_pipeline.process_events()
        task_run = await prefect_client.read_task_run(run_id)
        api_state = task_run.state

        assert await api_state.result() == run_id

    async def test_task_runs_respect_cache_key(self):
        @task(cache_key_fn=lambda *args, **kwargs: "key", persist_result=True)
        def first():
            return 42

        @task(cache_key_fn=lambda *args, **kwargs: "key", persist_result=True)
        def second():
            return 500

        one = run_task_sync(first)
        two = run_task_sync(second)

        assert one == 42
        assert two == 42

    async def test_task_run_states(
        self,
        prefect_client,
        events_pipeline,
    ):
        @task
        def foo():
            return TaskRunContext.get().task_run.id

        task_run_id = run_task_sync(foo)
        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "Completed",
        ]

    async def test_task_run_states_with_equal_timestamps(
        self,
        prefect_client,
        events_pipeline,
    ):
        @task
        def foo():
            return TaskRunContext.get().task_run.id

        original_set_state = SyncTaskRunEngine.set_state

        def alter_new_state_timestamp(engine, state, force=False):
            """Give the new state the same timestamp as the current state."""
            state.timestamp = engine.task_run.state.timestamp
            return original_set_state(engine, state, force=force)

        with patch.object(SyncTaskRunEngine, "set_state", alter_new_state_timestamp):
            task_run_id = run_task_sync(foo)

            await events_pipeline.process_events()
            states = await prefect_client.read_task_run_states(task_run_id)

            state_names = [state.name for state in states]
            assert state_names == [
                "Pending",
                "Running",
                "Completed",
            ]
            assert states[0].timestamp < states[1].timestamp < states[2].timestamp


class TestReturnState:
    async def test_return_state(self, prefect_client):
        @task
        async def foo():
            return 42

        state = await run_task_async(foo, return_type="state")

        assert isinstance(state, State)

        assert state.is_completed()

        assert await state.result() == 42

    async def test_return_state_even_on_failure(self, prefect_client):
        @task
        async def foo():
            raise ValueError("xyz")

        state = await run_task_async(foo, return_type="state")

        assert isinstance(state, State)

        assert state.is_failed()

        with pytest.raises(ValueError, match="xyz"):
            await state.result()


class TestTaskRetries:
    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize(
        "retry_delay_seconds,jitter_factor,expected_delays",
        [
            (10, 0.5, [7.864312, 7.864312, 7.864312]),
            ([10, 20], 3, [3.741129, 7.482257, 7.482257]),
            ([0, 10], 0.5, [0, 7.864312, 7.864312]),
            (0, 0.5, [0, 0, 0]),
            (10, 0, [10, 10, 10]),
        ],
    )
    async def test_task_respects_retry_jitter_factor(
        self,
        is_async: bool,
        retry_delay_seconds: float | list[float] | None,
        jitter_factor: float | None,
        expected_delays: list[float],
        prefect_client: PrefectClient,
        monkeypatch: pytest.MonkeyPatch,
    ):
        def fail() -> None:
            raise ValueError("retry me")

        async def async_fail() -> None:
            fail()

        flaky_task = task(
            retries=3,
            retry_delay_seconds=retry_delay_seconds,
            retry_jitter_factor=jitter_factor,
        )(async_fail if is_async else fail)
        sleep = AsyncMock() if is_async else Mock()
        monkeypatch.setattr(anyio if is_async else time, "sleep", sleep)
        monkeypatch.setattr(
            "prefect.utilities.math.random.uniform",
            lambda lower, upper: lower + (upper - lower) / 4,
        )
        jitter = Mock(wraps=clamped_poisson_interval)
        monkeypatch.setattr("prefect.task_engine.clamped_poisson_interval", jitter)

        if is_async:
            state = await flaky_task(return_state=True)
        else:
            state = flaky_task(return_state=True)

        assert state.is_failed()
        assert sleep.call_args_list == [
            call(pytest.approx(delay, abs=1))
            for delay in expected_delays
            if retry_delay_seconds
        ]
        assert jitter.call_count == (
            sum(delay > 0 for delay in expected_delays) if jitter_factor else 0
        )
        for jitter_call in jitter.call_args_list:
            assert jitter_call.kwargs == {"clamping_factor": jitter_factor}

    @pytest.mark.parametrize("always_fail", [True, False])
    async def test_task_respects_retry_count(
        self, always_fail, prefect_client, events_pipeline
    ):
        mock = MagicMock()
        exc = ValueError()

        @task(retries=3)
        async def flaky_function():
            mock()

            # 3 retries means 4 attempts
            # Succeed on the final retry unless we're ending in a failure
            if not always_fail and mock.call_count == 4:
                return True

            raise exc

        @flow
        async def test_flow():
            # return a tuple to avoid unpacking the state which would raise
            return await flaky_function(return_state=True), ...

        task_run_state, _ = await test_flow()
        task_run_id = task_run_state.state_details.task_run_id

        if always_fail:
            assert task_run_state.is_failed()
            assert exceptions_equal(
                await task_run_state.result(raise_on_failure=False), exc
            )
            assert mock.call_count == 4
        else:
            assert task_run_state.is_completed()
            assert await task_run_state.result() is True
            assert mock.call_count == 4

        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "Retrying",
            "Retrying",
            "Retrying",
            "Failed" if always_fail else "Completed",
        ]

    @pytest.mark.parametrize("always_fail", [True, False])
    async def test_task_respects_retry_count_sync(
        self, always_fail, prefect_client, events_pipeline
    ):
        mock = MagicMock()
        exc = ValueError()

        @task(retries=3)
        def flaky_function():
            mock()

            # 3 retries means 4 attempts
            # Succeed on the final retry unless we're ending in a failure
            if not always_fail and mock.call_count == 4:
                return True

            raise exc

        @flow
        def test_flow():
            # return a tuple to avoid unpacking the state which would raise
            return flaky_function(return_state=True), ...

        task_run_state, _ = test_flow()
        task_run_id = task_run_state.state_details.task_run_id

        if always_fail:
            assert task_run_state.is_failed()
            assert exceptions_equal(
                await task_run_state.result(raise_on_failure=False),  # type: ignore
                exc,
            )
            assert mock.call_count == 4
        else:
            assert task_run_state.is_completed()
            assert await task_run_state.result() is True  # type: ignore
            assert mock.call_count == 4

        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "Retrying",
            "Retrying",
            "Retrying",
            "Failed" if always_fail else "Completed",
        ]

    async def test_task_only_uses_necessary_retries(
        self, prefect_client, events_pipeline
    ):
        mock = MagicMock()
        exc = ValueError()

        @task(retries=3)
        async def flaky_function():
            mock()
            if mock.call_count == 2:
                return True
            raise exc

        @flow
        async def test_flow():
            return await flaky_function(return_state=True)

        task_run_state = await test_flow()
        task_run_id = task_run_state.state_details.task_run_id

        assert task_run_state.is_completed()
        assert await task_run_state.result() is True
        assert mock.call_count == 2

        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "Retrying",
            "Completed",
        ]

    async def test_task_passes_failed_state_to_retry_fn(
        self, prefect_client, events_pipeline
    ):
        mock = MagicMock()
        exc = SyntaxError("oops")
        handler_mock = MagicMock()

        async def handler(task, task_run, state):
            handler_mock()
            assert state.is_failed()
            try:
                await state.result()
            except SyntaxError:
                return True
            return False

        @task(retries=3, retry_condition_fn=handler)
        async def flaky_function():
            mock()
            if mock.call_count == 2:
                return True
            raise exc

        @flow
        async def test_flow():
            return await flaky_function(return_state=True)

        task_run_state = await test_flow()
        task_run_id = task_run_state.state_details.task_run_id

        assert task_run_state.is_completed()
        assert await task_run_state.result() is True
        assert mock.call_count == 2
        assert handler_mock.call_count == 1

        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "Retrying",
            "Completed",
        ]

    async def test_task_passes_failed_state_to_retry_fn_sync(
        self, prefect_client, events_pipeline
    ):
        mock = MagicMock()
        exc = SyntaxError("oops")
        handler_mock = MagicMock()

        def handler(task, task_run, state):
            handler_mock()
            assert state.is_failed()
            try:
                state.result()
            except SyntaxError:
                return True
            return False

        @task(retries=3, retry_condition_fn=handler)
        def flaky_function():
            mock()
            if mock.call_count == 2:
                return True
            raise exc

        @flow
        def test_flow():
            return flaky_function(return_state=True)

        task_run_state = test_flow()
        task_run_id = task_run_state.state_details.task_run_id

        assert task_run_state.is_completed()
        assert await task_run_state.result() is True
        assert mock.call_count == 2
        assert handler_mock.call_count == 1

        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "Retrying",
            "Completed",
        ]

    @pytest.mark.parametrize("async_task", [False, True])
    @pytest.mark.parametrize("async_condition", [False, True])
    async def test_retry_condition_receives_custom_failed_state(
        self, async_task: bool, async_condition: bool
    ):
        failure = Failed(
            name="RateLimited",
            message="Try again",
            state_details=StateDetails(retriable=True),
        )
        expected_state_details = failure.state_details.model_copy(deep=True)
        received_states: list[State] = []
        attempts = 0

        def retry_condition(task: Task, task_run: TaskRun, state: State) -> bool:
            received_states.append(state.model_copy(deep=True))
            return state.name == "RateLimited"

        async def async_retry_condition(
            task: Task, task_run: TaskRun, state: State
        ) -> bool:
            return retry_condition(task, task_run, state)

        def flaky_function() -> State | str:
            nonlocal attempts
            attempts += 1
            return failure if attempts == 1 else "success"

        async def async_flaky_function() -> State | str:
            return flaky_function()

        flaky_task = task(
            async_flaky_function if async_task else flaky_function,
            retries=1,
            retry_condition_fn=(
                async_retry_condition if async_condition else retry_condition
            ),
        )
        if async_task:
            final_state = await flaky_task(return_state=True)
        else:
            final_state = flaky_task(return_state=True)

        assert len(received_states) == 1
        assert received_states[0].name == "RateLimited"
        assert received_states[0].message == "Try again"
        assert received_states[0].state_details == expected_state_details
        assert attempts == 2
        assert final_state.is_completed()
        assert await final_state.result() == "success"

    @pytest.mark.parametrize("async_task", [False, True])
    @pytest.mark.parametrize("async_predicate", [False, True])
    @pytest.mark.parametrize(
        "predicate_type, should_retry",
        [
            ("function", False),
            ("function", True),
            ("method", True),
            ("partial", True),
            ("instance", True),
        ],
    )
    async def test_retry_condition_accepts_callable_types(
        self,
        async_task: bool,
        async_predicate: bool,
        should_retry: bool,
        predicate_type: Literal["function", "method", "partial", "instance"],
    ):
        attempts = 0
        predicate_calls = 0

        def retry_condition(task: Task, task_run: TaskRun, state: State) -> bool:
            nonlocal predicate_calls
            predicate_calls += 1
            assert state.is_failed()
            return should_retry

        async def async_retry_condition(
            task: Task, task_run: TaskRun, state: State
        ) -> bool:
            return retry_condition(task, task_run, state)

        class RetryPolicy:
            def should_retry(self, task: Task, task_run: TaskRun, state: State) -> bool:
                return retry_condition(task, task_run, state)

            __call__ = should_retry

        class AsyncRetryPolicy:
            async def should_retry(
                self, task: Task, task_run: TaskRun, state: State
            ) -> bool:
                return await async_retry_condition(task, task_run, state)

            __call__ = should_retry

        policy = AsyncRetryPolicy() if async_predicate else RetryPolicy()
        predicate = async_retry_condition if async_predicate else retry_condition
        predicates = {
            "function": predicate,
            "method": policy.should_retry,
            "partial": partial(predicate),
            "instance": policy,
        }

        def flaky_function() -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ValueError("Temporary failure")
            return "success"

        async def async_flaky_function() -> str:
            return flaky_function()

        flaky_task = task(
            async_flaky_function if async_task else flaky_function,
            retries=1,
            retry_condition_fn=predicates[predicate_type],
        )
        if async_task:
            final_state = await flaky_task(return_state=True)
        else:
            final_state = flaky_task(return_state=True)

        assert predicate_calls == 1
        assert attempts == (2 if should_retry else 1)
        assert final_state.is_completed() == should_retry
        assert final_state.is_failed() == (not should_retry)

    @pytest.mark.parametrize("async_task", [False, True])
    @pytest.mark.parametrize("should_retry", [False, True])
    async def test_retry_condition_returns_custom_awaitable(
        self, async_task: bool, should_retry: bool
    ):
        attempts = 0
        predicate_calls = 0

        class RetryDecision(Awaitable[bool]):
            def __await__(self) -> Generator[Any, None, bool]:
                async def resolve() -> bool:
                    nonlocal predicate_calls
                    predicate_calls += 1
                    return should_retry

                return resolve().__await__()

        def retry_condition(
            task: Task, task_run: TaskRun, state: State
        ) -> Awaitable[bool]:
            assert state.is_failed()
            return RetryDecision()

        def flaky_function() -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ValueError("Temporary failure")
            return "success"

        async def async_flaky_function() -> str:
            return flaky_function()

        flaky_task = task(
            async_flaky_function if async_task else flaky_function,
            retries=1,
            retry_condition_fn=retry_condition,
        )
        if async_task:
            final_state = await flaky_task(return_state=True)
        else:
            final_state = flaky_task(return_state=True)

        assert predicate_calls == 1
        assert attempts == (2 if should_retry else 1)
        assert final_state.is_completed() == should_retry
        assert final_state.is_failed() == (not should_retry)

    async def test_task_retries_receive_latest_task_run_in_context(self):
        state_names: List[str] = []
        run_counts = []
        start_times = []

        @task(retries=3)
        async def flaky_function():
            ctx = TaskRunContext.get()
            state_names.append(ctx.task_run.state_name)
            run_counts.append(ctx.task_run.run_count)
            start_times.append(ctx.start_time)
            raise ValueError()

        @flow
        async def test_flow():
            await flaky_function()

        with pytest.raises(ValueError):
            await test_flow()

        expected_state_names = [
            "Running",
            "Retrying",
            "Retrying",
            "Retrying",
        ]
        assert len(state_names) == len(expected_state_names) == len(run_counts)
        for i in range(len(state_names)):
            assert run_counts[i] == i + 1
            assert state_names[i] == expected_state_names[i]

            if i > 0:
                last_start_time = start_times[i - 1]
                assert last_start_time < start_times[i], (
                    "Timestamps should be increasing"
                )

    async def test_global_task_retry_config(self):
        with temporary_settings(updates={PREFECT_TASK_DEFAULT_RETRIES: "1"}):
            mock = MagicMock()
            exc = ValueError()

            @task()
            async def flaky_function():
                mock()
                if mock.call_count == 2:
                    return True
                raise exc

            @flow
            async def test_flow():
                return await flaky_function()

            await test_flow()
            assert mock.call_count == 2

    async def test_task_retries_with_explicit_failed_state(self):
        mock = MagicMock()

        @task(retries=3)
        async def flaky_function():
            mock()
            if mock.call_count == 2:
                return True
            return Failed(message="oops", data=ValueError("oops"))

        @flow
        async def test_flow():
            return await flaky_function()

        await test_flow()

        assert mock.call_count == 2

    async def test_sync_task_retries_with_explicit_failed_state(self):
        mock = MagicMock()

        @task(retries=3)
        def flaky_function():
            mock()
            if mock.call_count == 2:
                return True
            return Failed(message="oops", data=ValueError("oops"))

        @flow
        def test_flow():
            return flaky_function()

        test_flow()

        assert mock.call_count == 2

    @pytest.mark.parametrize(
        "retry_delay_seconds,expected_delay_sequence",
        [
            (1, [1, 1, 1]),
            ([1, 2, 3], [1, 2, 3]),
            (
                [1, 2],
                [1, 2, 2],
            ),  # repeat last value if len(retry_delay_seconds) < retries
        ],
    )
    async def test_async_task_respects_retry_delay_seconds(
        self,
        retry_delay_seconds,
        expected_delay_sequence,
        prefect_client,
        events_pipeline,
        monkeypatch,
    ):
        mock_sleep = AsyncMock()
        monkeypatch.setattr(anyio, "sleep", mock_sleep)

        @task(retries=3, retry_delay_seconds=retry_delay_seconds)
        async def flaky_function():
            raise ValueError()

        task_run_state = await flaky_function(return_state=True)
        task_run_id = task_run_state.state_details.task_run_id

        assert task_run_state.is_failed()
        assert mock_sleep.call_count == 3
        assert mock_sleep.call_args_list == [
            call(pytest.approx(delay, abs=1)) for delay in expected_delay_sequence
        ]

        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)
        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "AwaitingRetry",
            "Retrying",
            "AwaitingRetry",
            "Retrying",
            "AwaitingRetry",
            "Retrying",
            "Failed",
        ]

    @pytest.mark.parametrize(
        "retry_delay_seconds,expected_delay_sequence",
        [
            (1, [1, 1, 1]),
            ([1, 2, 3], [1, 2, 3]),
            (
                [1, 2],
                [1, 2, 2],
            ),  # repeat last value if len(retry_delay_seconds) < retries
        ],
    )
    async def test_sync_task_respects_retry_delay_seconds(
        self,
        retry_delay_seconds,
        expected_delay_sequence,
        prefect_client,
        events_pipeline,
        monkeypatch,
    ):
        mock_sleep = Mock()
        monkeypatch.setattr(time, "sleep", mock_sleep)

        @task(retries=3, retry_delay_seconds=retry_delay_seconds)
        def flaky_function():
            raise ValueError()

        task_run_state = flaky_function(return_state=True)
        task_run_id = task_run_state.state_details.task_run_id

        assert task_run_state.is_failed()
        assert mock_sleep.call_count == 3
        assert mock_sleep.call_args_list == [
            call(pytest.approx(delay, abs=1)) for delay in expected_delay_sequence
        ]
        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(task_run_id)
        state_names = [state.name for state in states]
        assert state_names == [
            "Pending",
            "Running",
            "AwaitingRetry",
            "Retrying",
            "AwaitingRetry",
            "Retrying",
            "AwaitingRetry",
            "Retrying",
            "Failed",
        ]


class TestTaskCrashDetection:
    @pytest.mark.parametrize("interrupt_type", [KeyboardInterrupt, SystemExit])
    async def test_interrupt_in_task_function_crashes_task(
        self, prefect_client, interrupt_type, events_pipeline
    ):
        task_name = f"my-task-{uuid4()}"

        @task(name=task_name)
        async def my_task():
            raise interrupt_type()

        with pytest.raises(interrupt_type):
            await my_task()

        await events_pipeline.process_events()
        task_runs = await prefect_client.read_task_runs(
            task_run_filter=TaskRunFilter(name=TaskRunFilterName(any_=[task_name]))
        )
        assert len(task_runs) == 1
        task_run = task_runs[0]
        assert task_run.state.is_crashed()
        assert task_run.state.type == StateType.CRASHED
        assert "Execution was aborted" in task_run.state.message
        with pytest.raises(CrashedRun, match="Execution was aborted"):
            await task_run.state.result()

    @pytest.mark.parametrize("interrupt_type", [KeyboardInterrupt, SystemExit])
    async def test_interrupt_in_task_function_crashes_task_sync(
        self, prefect_client, events_pipeline, interrupt_type
    ):
        task_name = f"my-task-{uuid4()}"

        @task(name=task_name)
        def my_task():
            raise interrupt_type()

        with pytest.raises(interrupt_type):
            my_task()

        await events_pipeline.process_events()
        task_runs = await prefect_client.read_task_runs(
            task_run_filter=TaskRunFilter(name=TaskRunFilterName(any_=[task_name]))
        )
        assert len(task_runs) == 1
        task_run = task_runs[0]
        assert task_run.state.is_crashed()
        assert task_run.state.type == StateType.CRASHED
        assert "Execution was aborted" in task_run.state.message
        with pytest.raises(CrashedRun, match="Execution was aborted"):
            await task_run.state.result()

    @pytest.mark.parametrize("interrupt_type", [KeyboardInterrupt, SystemExit])
    async def test_interrupt_in_task_orchestration_crashes_task_and_flow_sync(
        self, prefect_client, events_pipeline, interrupt_type, monkeypatch
    ):
        monkeypatch.setattr(
            SyncTaskRunEngine, "begin_run", MagicMock(side_effect=interrupt_type)
        )
        task_name = f"my-task-{uuid4()}"

        @task(name=task_name)
        def my_task():
            pass

        with pytest.raises(interrupt_type):
            my_task()

        await events_pipeline.process_events()
        task_runs = await prefect_client.read_task_runs(
            task_run_filter=TaskRunFilter(name=TaskRunFilterName(any_=[task_name]))
        )
        assert len(task_runs) == 1
        task_run = task_runs[0]
        assert task_run.state.is_crashed()
        assert task_run.state.type == StateType.CRASHED
        assert "Execution was aborted" in task_run.state.message
        with pytest.raises(CrashedRun, match="Execution was aborted"):
            await task_run.state.result()

    @pytest.mark.parametrize("interrupt_type", [KeyboardInterrupt, SystemExit])
    async def test_interrupt_in_task_orchestration_crashes_task_and_flow_async(
        self, prefect_client, events_pipeline, interrupt_type, monkeypatch
    ):
        monkeypatch.setattr(
            AsyncTaskRunEngine, "begin_run", MagicMock(side_effect=interrupt_type)
        )
        task_name = f"my-task-{uuid4()}"

        @task(name=task_name)
        async def my_task():
            pass

        with pytest.raises(interrupt_type):
            await my_task()

        await events_pipeline.process_events()
        task_runs = await prefect_client.read_task_runs(
            task_run_filter=TaskRunFilter(name=TaskRunFilterName(any_=[task_name]))
        )
        assert len(task_runs) == 1
        task_run = task_runs[0]
        assert task_run.state.is_crashed()
        assert task_run.state.type == StateType.CRASHED
        assert "Execution was aborted" in task_run.state.message
        with pytest.raises(CrashedRun, match="Execution was aborted"):
            await task_run.state.result()


class TestTaskTimeTracking:
    async def test_sync_task_sets_start_time_on_running(
        self, prefect_client, events_pipeline
    ):
        @task
        def foo():
            return TaskRunContext.get().task_run.id

        task_run_id = run_task_sync(foo)
        await events_pipeline.process_events()

        run = await prefect_client.read_task_run(task_run_id)

        states = await prefect_client.read_task_run_states(task_run_id)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        assert run.start_time
        assert run.start_time == running.timestamp

    async def test_async_task_sets_start_time_on_running(
        self, prefect_client, events_pipeline
    ):
        @task
        async def foo():
            return TaskRunContext.get().task_run.id

        task_run_id = await run_task_async(foo)
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(task_run_id)

        states = await prefect_client.read_task_run_states(task_run_id)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        assert run.start_time
        assert run.start_time == running.timestamp

    async def test_sync_task_sets_end_time_on_completed(
        self, prefect_client, events_pipeline
    ):
        @task
        def foo():
            return TaskRunContext.get().task_run.id

        task_run_id = run_task_sync(foo)
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(task_run_id)

        states = await prefect_client.read_task_run_states(task_run_id)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        completed = [state for state in states if state.type == StateType.COMPLETED][0]

        assert run.end_time
        assert run.end_time == completed.timestamp
        assert run.total_run_time == completed.timestamp - running.timestamp

    async def test_async_task_sets_end_time_on_completed(
        self, prefect_client, events_pipeline
    ):
        @task
        async def foo():
            return TaskRunContext.get().task_run.id

        task_run_id = await run_task_async(foo)
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(task_run_id)
        states = await prefect_client.read_task_run_states(task_run_id)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        completed = [state for state in states if state.type == StateType.COMPLETED][0]

        assert run.end_time
        assert run.end_time == completed.timestamp
        assert run.total_run_time == completed.timestamp - running.timestamp

    async def test_sync_task_sets_end_time_on_failed(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task
        def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id
            raise ValueError("failure!!!")

        with pytest.raises(ValueError):
            run_task_sync(foo)

        await events_pipeline.process_events()

        run = await prefect_client.read_task_run(ID)

        states = await prefect_client.read_task_run_states(ID)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        failed = [state for state in states if state.type == StateType.FAILED][0]

        assert run.end_time
        assert run.end_time == failed.timestamp
        assert run.total_run_time == failed.timestamp - running.timestamp

    async def test_async_task_sets_end_time_on_failed(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task
        async def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id
            raise ValueError("failure!!!")

        with pytest.raises(ValueError):
            await run_task_async(foo)

        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(ID)
        states = await prefect_client.read_task_run_states(ID)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        failed = [state for state in states if state.type == StateType.FAILED][0]

        assert run.end_time
        assert run.end_time == failed.timestamp
        assert run.total_run_time == failed.timestamp - running.timestamp

    async def test_sync_task_sets_end_time_on_failed_timedout(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task
        def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id
            raise TimeoutError

        with pytest.raises(TimeoutError):
            run_task_sync(foo)

        await events_pipeline.process_events()

        run = await prefect_client.read_task_run(ID)

        states = await prefect_client.read_task_run_states(ID)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        failed = [state for state in states if state.type == StateType.FAILED][0]

        assert failed.name == "TimedOut"
        assert run.end_time
        assert run.end_time == failed.timestamp
        assert run.total_run_time == failed.timestamp - running.timestamp

    async def test_async_task_sets_end_time_on_failed_timedout(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task
        async def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id
            raise TimeoutError

        with pytest.raises(TimeoutError):
            await run_task_async(foo)

        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(ID)
        states = await prefect_client.read_task_run_states(ID)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        failed = [state for state in states if state.type == StateType.FAILED][0]

        assert failed.name == "TimedOut"
        assert run.end_time
        assert run.end_time == failed.timestamp
        assert run.total_run_time == failed.timestamp - running.timestamp

    async def test_sync_task_sets_end_time_on_crashed(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task
        def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id
            raise SystemExit

        with pytest.raises(SystemExit):
            run_task_sync(foo)
        await events_pipeline.process_events()

        run = await prefect_client.read_task_run(ID)
        states = await prefect_client.read_task_run_states(ID)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        crashed = [state for state in states if state.type == StateType.CRASHED][0]

        assert run.end_time
        assert run.end_time == crashed.timestamp
        assert run.total_run_time == crashed.timestamp - running.timestamp

    async def test_async_task_sets_end_time_on_crashed(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task
        async def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id
            raise SystemExit

        with pytest.raises(SystemExit):
            await run_task_async(foo)

        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(ID)
        states = await prefect_client.read_task_run_states(ID)
        running = [state for state in states if state.type == StateType.RUNNING][0]
        crashed = [state for state in states if state.type == StateType.CRASHED][0]

        assert run.end_time
        assert run.end_time == crashed.timestamp
        assert run.total_run_time == crashed.timestamp - running.timestamp

    async def test_sync_task_does_not_set_end_time_on_crash_pre_runnning(
        self, monkeypatch, prefect_client, events_pipeline
    ):
        monkeypatch.setattr(
            SyncTaskRunEngine, "begin_run", MagicMock(side_effect=SystemExit)
        )
        task_name = f"my-task-{uuid4()}"

        @task(name=task_name)
        def my_task():
            pass

        with pytest.raises(SystemExit):
            my_task()

        await events_pipeline.process_events()
        task_runs = await prefect_client.read_task_runs(
            task_run_filter=TaskRunFilter(name=TaskRunFilterName(any_=[task_name]))
        )
        assert len(task_runs) == 1
        run = task_runs[0]

        assert run.end_time is None

    async def test_async_task_does_not_set_end_time_on_crash_pre_running(
        self, monkeypatch, prefect_client, events_pipeline
    ):
        monkeypatch.setattr(
            AsyncTaskRunEngine, "begin_run", MagicMock(side_effect=SystemExit)
        )
        task_name = f"my-task-{uuid4()}"

        @task(name=task_name)
        async def my_task():
            pass

        with pytest.raises(SystemExit):
            await my_task()

        await events_pipeline.process_events()

        task_runs = await prefect_client.read_task_runs(
            task_run_filter=TaskRunFilter(name=TaskRunFilterName(any_=[task_name]))
        )
        assert len(task_runs) == 1
        run = task_runs[0]

        assert run.end_time is None

    async def test_sync_task_sets_expected_start_time_on_pending(
        self, prefect_client, events_pipeline
    ):
        @task
        def foo():
            return TaskRunContext.get().task_run.id

        task_run_id = run_task_sync(foo)
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(task_run_id)

        states = await prefect_client.read_task_run_states(task_run_id)
        pending = [state for state in states if state.type == StateType.PENDING][0]

        assert run.expected_start_time
        assert run.expected_start_time == pending.timestamp

    async def test_async_task_sets_expected_start_time_on_pending(
        self, prefect_client, events_pipeline
    ):
        @task
        async def foo():
            return TaskRunContext.get().task_run.id

        task_run_id = await run_task_async(foo)
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(task_run_id)
        states = await prefect_client.read_task_run_states(task_run_id)
        pending = [state for state in states if state.type == StateType.PENDING][0]
        assert run.expected_start_time
        assert run.expected_start_time == pending.timestamp

    async def test_sync_tasks_have_correct_total_run_time_with_retries(
        self, prefect_client: PrefectClient, events_pipeline
    ):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/18751
        """
        attempts = 0

        @task(retries=1)
        async def foo():
            time.sleep(1)
            nonlocal attempts
            if attempts < 1:
                attempts += 1
                raise RuntimeError()
            return TaskRunContext.get().task_run.id

        task_run_id = await foo()
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(task_run_id)

        assert run.total_run_time > timedelta(seconds=2)

    async def test_async_tasks_have_correct_total_run_time_with_retries(
        self, prefect_client: PrefectClient, events_pipeline
    ):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/18751
        """
        attempts = 0

        @task(retries=1)
        def foo():
            time.sleep(1)
            nonlocal attempts
            if attempts < 1:
                attempts += 1
                raise RuntimeError()
            return TaskRunContext.get().task_run.id

        task_run_id = foo()
        await events_pipeline.process_events()
        run = await prefect_client.read_task_run(task_run_id)

        assert run.total_run_time > timedelta(seconds=2)


class TestRunCountTracking:
    @pytest.fixture
    async def flow_run_context(self, prefect_client: PrefectClient):
        @flow
        def f():
            pass

        test_task_runner = ThreadPoolTaskRunner()
        flow_run = await prefect_client.create_flow_run(f)
        await propose_state(prefect_client, Running(), flow_run_id=flow_run.id)

        flow_run = await prefect_client.read_flow_run(flow_run.id)
        assert flow_run.run_count == 1

        result_store = await ResultStore().update_for_flow(f)
        return EngineContext(
            flow=f,
            flow_run=flow_run,
            client=prefect_client,
            task_runner=test_task_runner,
            result_store=result_store,
            parameters={"x": "y"},
        )

    def test_sync_task_run_counts(
        self, flow_run_context: EngineContext, sync_prefect_client, events_pipeline
    ):
        ID = None
        proof_that_i_ran = uuid4()

        @task
        def foo():
            task_run = TaskRunContext.get().task_run

            nonlocal ID
            ID = task_run.id

            assert task_run
            assert task_run.state
            assert task_run.state.type == StateType.RUNNING

            assert task_run.run_count == 1
            assert task_run.flow_run_run_count == flow_run_context.flow_run.run_count

            return proof_that_i_ran

        with flow_run_context:
            assert run_task_sync(foo) == proof_that_i_ran

        events_pipeline.process_events(_sync=True)
        task_run = sync_prefect_client.read_task_run(ID)
        assert task_run
        assert task_run.run_count == 1
        assert task_run.flow_run_run_count == flow_run_context.flow_run.run_count

    async def test_async_task_run_counts(
        self, flow_run_context: EngineContext, prefect_client, events_pipeline
    ):
        ID = None
        proof_that_i_ran = uuid4()

        @task
        async def foo():
            task_run = TaskRunContext.get().task_run

            nonlocal ID
            ID = task_run.id

            assert task_run
            assert task_run.state
            assert task_run.state.type == StateType.RUNNING

            assert task_run.run_count == 1
            assert task_run.flow_run_run_count == flow_run_context.flow_run.run_count

            return proof_that_i_ran

        with flow_run_context:
            assert await run_task_async(foo) == proof_that_i_ran

        await events_pipeline.process_events()
        task_run = await prefect_client.read_task_run(ID)
        assert task_run
        assert task_run.run_count == 1
        assert task_run.flow_run_run_count == flow_run_context.flow_run.run_count


class TestSyncAsyncTasks:
    async def test_sync_task_in_async_task(self):
        @task
        def sync_task():
            return 42

        @task
        async def async_task():
            return sync_task()

        result = await run_task_async(async_task)
        assert result == 42


class TestTimeout:
    async def test_timeout_async_task(self):
        @task(timeout_seconds=0.1)
        async def async_task():
            await asyncio.sleep(2)

        with pytest.raises(TimeoutError, match=".*timed out after 0.1 second(s)*"):
            await run_task_async(async_task)

    async def test_timeout_sync_task(self):
        @task(timeout_seconds=0.1)
        def sync_task():
            time.sleep(2)

        with pytest.raises(TimeoutError, match=".*timed out after 0.1 second(s)*"):
            run_task_sync(sync_task)

    async def test_timeout_concurrency_slot_released_sync(
        self, concurrency_limit_v2: ConcurrencyLimitV2, prefect_client: PrefectClient
    ):
        @task(timeout_seconds=2)
        def expensive_task():
            with concurrency(concurrency_limit_v2.name):
                time.sleep(10)

        with pytest.raises(TimeoutError):
            expensive_task()

        response = await prefect_client.read_global_concurrency_limit_by_name(
            concurrency_limit_v2.name
        )
        assert response.active_slots == 0

    async def test_timeout_concurrency_slot_released_async(
        self, concurrency_limit_v2: ConcurrencyLimitV2, prefect_client: PrefectClient
    ):
        @task(timeout_seconds=0.5)
        async def expensive_task():
            async with aconcurrency(concurrency_limit_v2.name):
                await asyncio.sleep(1)

        with pytest.raises(TimeoutError):
            await expensive_task()

        response = await prefect_client.read_global_concurrency_limit_by_name(
            concurrency_limit_v2.name
        )
        assert response.active_slots == 0

    async def test_does_not_raise_timeout_error_when_async_task_is_cancelled(self):
        @task(timeout_seconds=10)
        async def async_task():
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await async_task()


class TestSyncTaskTimeoutWarning:
    """Tests for the warning emitted when a sync task with timeout runs in a worker thread."""

    def test_warning_emitted_when_sync_task_with_timeout_runs_in_worker_thread(
        self, caplog
    ):
        """Test that a warning is emitted when a sync task with timeout runs in a worker thread."""

        @task(timeout_seconds=10)
        def my_task():
            return "result"

        @flow
        def my_flow():
            # Submit runs the task in a thread pool
            future = my_task.submit()
            return future.result()

        with caplog.at_level(logging.WARNING):
            result = my_flow()

        # Check that warning was emitted
        assert any(
            "running in a worker thread" in record.message for record in caplog.records
        )
        assert result == "result"

    def test_no_warning_when_sync_task_with_timeout_runs_on_main_thread(self, caplog):
        """Test that no warning is emitted when a sync task with timeout runs on main thread."""

        @task(timeout_seconds=10)
        def my_task():
            return "result"

        @flow
        def my_flow():
            # Direct call runs on main thread
            return my_task()

        with caplog.at_level(logging.WARNING):
            result = my_flow()

        # Check that no timeout warning was emitted
        assert not any(
            "running in a worker thread" in record.message for record in caplog.records
        )
        assert result == "result"

    def test_no_warning_when_sync_task_has_no_timeout(self, caplog):
        """Test that no warning is emitted when a sync task has no timeout."""

        @task
        def my_task():
            return "result"

        @flow
        def my_flow():
            future = my_task.submit()
            return future.result()

        with caplog.at_level(logging.WARNING):
            result = my_flow()

        assert not any(
            "running in a worker thread" in record.message for record in caplog.records
        )
        assert result == "result"

    async def test_no_warning_for_async_task_with_timeout(self, caplog):
        """Test that no warning is emitted for async tasks with timeout."""

        @task(timeout_seconds=10)
        async def my_task():
            return "result"

        @flow
        async def my_flow():
            future = my_task.submit()
            return future.result()

        with caplog.at_level(logging.WARNING):
            result = await my_flow()

        assert not any(
            "running in a worker thread" in record.message for record in caplog.records
        )
        assert result == "result"


class TestPersistence:
    @pytest.mark.parametrize("is_async", [False, True])
    async def test_returned_failure_survives_persistence_error(
        self, is_async: bool, caplog: pytest.LogCaptureFixture
    ):
        @task(persist_result=True)
        def fail() -> State:
            return Failed(data=ValueError("original failure"))

        @task(persist_result=True)
        async def async_fail() -> State:
            return Failed(data=ValueError("original failure"))

        method = "apersist_result_record" if is_async else "persist_result_record"
        with patch.object(
            ResultStore, method, side_effect=OSError("storage unavailable")
        ):
            state = (
                await async_fail(return_state=True)
                if is_async
                else fail(return_state=True)
            )
        assert state.is_failed()
        with pytest.raises(ValueError, match="original failure"):
            await state.result()
        assert "storage unavailable" in caplog.text

    async def test_task_can_return_result_record(self):
        @task
        async def async_task():
            store = ResultStore()
            record = store.create_result_record(42)
            store.persist_result_record(record)
            return record

        assert await async_task() == 42
        state = await async_task(return_state=True)
        assert await state.result() == 42

    async def test_task_loads_result_if_exists_using_result_storage_key(self):
        store = ResultStore()
        store.write(obj=-92, key="foo-bar")

        @task(result_storage_key="foo-bar", persist_result=True)
        async def async_task():
            return 42

        state = await run_task_async(async_task, return_type="state")
        assert state.is_completed()
        assert await state.result() == -92
        assert isinstance(state.data, ResultRecord)
        key_path = Path(state.data.metadata.storage_key)
        assert key_path.name == "foo-bar"

    async def test_task_result_persistence_references_absolute_path(self):
        @task(result_storage_key="test-absolute-path", persist_result=True)
        async def async_task():
            return 42

        state = await run_task_async(async_task, return_type="state")
        assert state.is_completed()
        assert await state.result() == 42
        assert isinstance(state.data, ResultRecord)

        key_path = Path(state.data.metadata.storage_key)
        assert key_path.is_absolute()
        assert key_path.name == "test-absolute-path"


class TestCachePolicy:
    @pytest.mark.parametrize("is_async", [False, True])
    # Aggregate states do not participate in the explicit-state retry path.
    @pytest.mark.parametrize("aggregate, retries", [(False, 0), (False, 1), (True, 0)])
    @pytest.mark.parametrize("named_result", [False, True])
    async def test_returned_failed_state_is_not_cached(
        self,
        tmp_path: Path,
        is_async: bool,
        retries: int,
        aggregate: bool,
        named_result: bool,
    ):
        attempts = 0

        def flaky(order_id: int) -> State | list[State] | str:
            nonlocal attempts
            attempts += 1
            if attempts <= retries + 1:
                failure = Failed(data=ValueError("temporary"))
                return [failure] if aggregate else failure
            return "recovered"

        async def async_flaky(order_id: int) -> State | list[State] | str:
            return flaky(order_id)

        flaky_task = task(
            async_flaky if is_async else flaky,
            cache_policy=None if named_result else INPUTS,
            result_storage_key="named-result" if named_result else None,
            persist_result=True,
            result_storage=tmp_path,
            retries=retries,
        )
        run = run_task_async if is_async else run_task_sync

        first = run(flaky_task, parameters={"order_id": 1}, return_type="state")
        if is_async:
            first = await first
        assert first.is_failed()
        assert attempts == retries + 1

        second = run(flaky_task, parameters={"order_id": 1}, return_type="state")
        if is_async:
            second = await second
        assert second.is_completed()
        assert second.name == "Completed"
        assert await second.result() == "recovered"
        assert attempts == retries + 2

        third = run(flaky_task, parameters={"order_id": 1}, return_type="state")
        if is_async:
            third = await third
        assert third.name == "Cached"
        assert await third.result() == "recovered"
        assert attempts == retries + 2

        # The original failure must remain persisted after a successful call.
        persisted_failure = ResultStore(
            result_storage=LocalFileSystem(basepath=tmp_path)
        )
        record = await persisted_failure.aread(first.data.metadata.storage_key)
        failure = record.result[0].data if aggregate else record.result
        assert isinstance(failure, ValueError)
        assert str(failure) == "temporary"

    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize("persist_result", [False, True])
    @pytest.mark.parametrize("data_type", ["metadata", "record"])
    async def test_returned_failure_preserves_persisted_result(
        self, tmp_path: Path, is_async: bool, persist_result: bool, data_type: str
    ):
        store = ResultStore(result_storage=LocalFileSystem(basepath=tmp_path))
        record = store.create_result_record(ValueError("temporary"), key="failure")
        await store.apersist_result_record(record)
        data = record.metadata if data_type == "metadata" else record
        attempts = 0

        def flaky(order_id: int) -> State | str:
            nonlocal attempts
            attempts += 1
            return Failed(data=data) if attempts == 1 else "recovered"

        async def async_flaky(order_id: int) -> State | str:
            return flaky(order_id)

        flaky_task = task(
            async_flaky if is_async else flaky,
            cache_policy=INPUTS,
            persist_result=persist_result,
            result_storage=tmp_path,
        )
        run = run_task_async if is_async else run_task_sync
        first = run(flaky_task, parameters={"order_id": 42}, return_type="state")
        if is_async:
            first = await first
        assert first.is_failed()
        assert first.data is data
        assert attempts == 1
        assert list(tmp_path.iterdir()) == [tmp_path / "failure"]
        with pytest.raises(ValueError, match="temporary"):
            await first.result()
        if data_type == "record":
            assert first.data.is_persisted
            assert to_state_create(first).data == record.metadata

        second = run(flaky_task, parameters={"order_id": 42}, return_type="state")
        if is_async:
            second = await second
        assert second.name == "Completed"
        assert await second.result() == "recovered"
        assert attempts == 2
        stored = await store.aread(record.metadata.storage_key)
        assert isinstance(stored.result, ValueError)
        assert str(stored.result) == "temporary"

    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize("persist_result", [False, True])
    @pytest.mark.parametrize("cache_enabled", [False, True])
    async def test_returned_failure_diagnostics_survive_parent_rollback(
        self,
        tmp_path: Path,
        is_async: bool,
        persist_result: bool,
        cache_enabled: bool,
    ):
        def fail() -> State:
            return Failed(data=ValueError("temporary"))

        async def async_fail() -> State:
            return fail()

        failing_task = task(
            async_fail if is_async else fail,
            cache_policy=INPUTS if cache_enabled else None,
            persist_result=persist_result,
            result_storage=tmp_path,
        )
        async with AsyncExitStack() as stack:
            if is_async:
                parent = await stack.enter_async_context(
                    atransaction(commit_mode=CommitMode.EAGER)
                )
                state = await run_task_async(failing_task, return_type="state")
            else:
                parent = stack.enter_context(transaction(commit_mode=CommitMode.EAGER))
                state = run_task_sync(failing_task, return_type="state")
            assert state.is_failed()
            assert parent.is_rolled_back()
            record = state.data
            assert record.is_persisted is persist_result

        if persist_result:
            assert record.is_persisted
            stored = await ResultStore(
                result_storage=LocalFileSystem(basepath=tmp_path)
            ).aread(record.metadata.storage_key)
            assert isinstance(stored.result, ValueError)
            assert str(stored.result) == "temporary"
        else:
            assert not record.is_persisted
            assert not list(tmp_path.iterdir())

    def test_tasks_without_source_reuse_their_own_cached_results(self, tmp_path: Path):
        tasks = []
        for fee in (1, 100):
            namespace: dict[str, Any] = {}
            exec(  # noqa: S102
                f"def calculate_total(amount):\n    return amount + {fee}\n",
                namespace,
            )
            dynamic_task = task(persist_result=True, result_storage=tmp_path)(
                namespace["calculate_total"]
            )
            assert dynamic_task.source_code is None
            tasks.append(dynamic_task)

        @flow
        def calculate_totals() -> list[State]:
            return [
                dynamic_task(10, return_state=True)
                for _ in range(2)
                for dynamic_task in tasks
            ]

        states = calculate_totals()

        assert [(state.result(), state.name) for state in states] == [
            (11, "Completed"),
            (110, "Completed"),
            (11, "Cached"),
            (110, "Cached"),
        ]

    async def test_result_stored_with_storage_key_if_no_policy_set(
        self, prefect_client
    ):
        # avoid conflicts
        key = f"foo-bar-{random.randint(0, 10000)}"

        @task(persist_result=True, result_storage_key=key)
        async def async_task():
            return 1800

        state = await async_task(return_state=True)

        assert state.is_completed()
        assert await state.result() == 1800
        assert Path(state.data.metadata.storage_key).name == key

    async def test_cache_expiration_is_respected(self, advance_time, tmp_path):
        fs = LocalFileSystem(basepath=tmp_path)
        await fs.save("local-fs", overwrite=True)

        # Use a deterministic counter rather than random.randint() so re-execution
        # after expiration can never collide with the previously cached value.
        call_count = 0

        @task(
            persist_result=True,
            result_storage_key="expiring-foo-bar",
            cache_expiration=timedelta(seconds=1.0),
            result_storage=fs,
        )
        async def async_task():
            nonlocal call_count
            call_count += 1
            return call_count

        first_state = await async_task(return_state=True)
        assert first_state.is_completed()
        first_result = await first_state.result()

        second_state = await async_task(return_state=True)
        assert second_state.is_completed()
        second_result = await second_state.result()

        assert first_result == second_result, "Cache was not used"

        # let cache expire...
        advance_time(timedelta(seconds=1.1))

        third_state = await async_task(return_state=True)
        assert third_state.is_completed()
        third_result = await third_state.result()

        # cache expired, new result
        assert third_result not in [first_result, second_result], "Cache did not expire"

    async def test_cache_expiration_expires(self, advance_time, tmp_path):
        fs = LocalFileSystem(basepath=tmp_path)
        await fs.save("test-once", overwrite=True)

        call_count = 0

        @task(
            persist_result=True,
            result_storage_key="expiring-foo-bar",
            cache_expiration=timedelta(seconds=1.0),
            result_storage=fs,
        )
        async def async_task():
            nonlocal call_count
            call_count += 1
            return call_count

        first_state = await async_task(return_state=True)
        assert first_state.is_completed()

        # Use deterministic time advancement instead of asyncio.sleep to
        # avoid race conditions under CI load
        advance_time(timedelta(seconds=1.1))

        second_state = await async_task(return_state=True)
        assert second_state.is_completed()

        assert await first_state.result() != await second_state.result(), (
            "Cache did not expire"
        )

    async def test_none_policy_with_persist_result_false(self, prefect_client):
        @task(cache_policy=None, result_storage_key=None, persist_result=False)
        async def async_task():
            return 1800

        assert async_task.cache_policy is None
        state = await async_task(return_state=True)

        assert state.is_completed()
        assert await state.result() == 1800
        assert isinstance(state.data, ResultRecord)
        assert not Path(state.data.metadata.storage_key).exists()

    async def test_none_return_value_does_persist(self, prefect_client, tmp_path):
        fs = LocalFileSystem(basepath=tmp_path)
        await fs.save("none-test")

        FIRST_RUN = True

        @task(
            persist_result=True,
            cache_key_fn=lambda *args, **kwargs: "test-none-caches",
            result_storage=fs,
        )
        async def async_task():
            nonlocal FIRST_RUN

            if FIRST_RUN:
                FIRST_RUN = False
                return None
            else:
                return 42

        first_val = await async_task()
        # make sure test is behaving
        assert FIRST_RUN is False

        second_val = await async_task()

        assert first_val is None
        assert second_val is None

    async def test_error_handling_on_cache_policies(self, prefect_client, tmp_path):
        fs = LocalFileSystem(basepath=tmp_path)
        await fs.save("error-handling-test")

        @task(
            cache_policy=TASK_SOURCE + INPUTS,
            result_storage=fs,
        )
        def my_random_task(x: int, cmplx_input):
            return random.randint(0, x)

        @flow
        def my_param_flow(x: int):
            import threading

            thread = threading.Thread()

            first_val = my_random_task(x, cmplx_input=thread, return_state=True)
            second_val = my_random_task(x, cmplx_input=thread, return_state=True)
            return first_val, second_val

        first, second = my_param_flow(1_000_000_000)
        assert first.name == "Completed"
        assert second.name == "Completed"

        first_result = await first.result()
        second_result = await second.result()
        assert first_result != second_result

    async def test_flow_parameter_caching(self, prefect_client, tmp_path):
        fs = LocalFileSystem(basepath=tmp_path)
        await fs.save("param-test")

        call_count = 0

        @task(
            cache_policy=FLOW_PARAMETERS,
            result_storage=fs,
            persist_result=True,
        )
        def my_counting_task(x: int):
            nonlocal call_count
            call_count += 1
            return call_count

        @flow
        def my_param_flow(x: int, other_val: str):
            first_val = my_counting_task(x, return_state=True)
            second_val = my_counting_task(x, return_state=True)
            return first_val, second_val

        first, second = my_param_flow(4200, other_val="foo")
        assert first.name == "Completed"
        assert second.name == "Cached"

        first_result = await first.result()
        second_result = await second.result()
        assert first_result == second_result

        third, fourth = my_param_flow(4200, other_val="bar")
        assert third.name == "Completed"
        assert fourth.name == "Cached"

        third_result = await third.result()
        fourth_result = await fourth.result()

        assert third_result not in [first_result, second_result]
        assert fourth_result not in [first_result, second_result]

    async def test_bad_api_result_references_cause_reruns(self, tmp_path: Path):
        fs = LocalFileSystem(basepath=tmp_path)
        await fs.save("badapi")

        PAYLOAD = {"return": 42}

        @task(result_storage=fs, result_storage_key="tmp-first", persist_result=True)
        async def first():
            return PAYLOAD["return"], get_run_context().task_run

        result, task_run = await run_task_async(first)

        assert result == 42
        assert await fs.read_path("tmp-first")

        # delete record
        path = fs._resolve_path("tmp-first")
        os.unlink(path)
        with pytest.raises(ValueError, match="does not exist"):
            assert await fs.read_path("tmp-first")

        # rerun with same task run ID
        PAYLOAD["return"] = "bar"
        result, task_run = await run_task_async(first, task_run=task_run)

        assert result == "bar"
        assert await fs.read_path("tmp-first")


class TestGenerators:
    async def test_generator_task(self):
        """
        Test for generator behavior including StopIteration
        """

        @task
        def g():
            yield 1
            yield 2

        gen = g()
        assert next(gen) == 1
        assert next(gen) == 2
        with pytest.raises(StopIteration):
            next(gen)

    async def test_generator_task_requires_return_type_result(self):
        @task
        def g():
            yield 1

        with pytest.raises(
            ValueError, match="The return_type for a generator task must be 'result'"
        ):
            for i in g(return_state=True):
                pass

    async def test_generator_task_states(
        self, prefect_client: PrefectClient, events_pipeline
    ):
        """
        Test for generator behavior including StopIteration
        """

        @task
        def g():
            yield TaskRunContext.get().task_run.id
            yield 2

        gen = g()
        tr_id = next(gen)
        events_pipeline.process_events(_sync=True)
        tr = await prefect_client.read_task_run(tr_id)
        assert tr.state.is_running()

        # exhaust the generator
        for _ in gen:
            pass

        events_pipeline.process_events(_sync=True)
        tr = await prefect_client.read_task_run(tr_id)
        assert tr.state.is_completed()

    async def test_generator_task_with_return(self):
        """
        If a generator returns, the return value is trapped
        in its StopIteration error
        """

        @task
        def g():
            yield 1
            return 2

        gen = g()
        assert next(gen) == 1
        with pytest.raises(StopIteration) as exc_info:
            next(gen)
        assert exc_info.value.value == 2

    async def test_generator_task_with_exception(self):
        @task
        def g():
            yield 1
            raise ValueError("xyz")

        gen = g()
        assert next(gen) == 1
        with pytest.raises(ValueError, match="xyz"):
            next(gen)

    async def test_generator_task_with_exception_is_failed(
        self, prefect_client: PrefectClient, events_pipeline
    ):
        @task
        def g():
            yield TaskRunContext.get().task_run.id
            raise ValueError("xyz")

        gen = g()
        tr_id = next(gen)
        with pytest.raises(ValueError, match="xyz"):
            next(gen)
        await events_pipeline.process_events()
        tr = await prefect_client.read_task_run(tr_id)
        assert tr.state.is_failed()

    async def test_generator_parent_tracking(
        self, prefect_client: PrefectClient, events_pipeline
    ):
        """ """

        @task(task_run_name="gen-1000")
        def g():
            yield 1000

        @task
        def f(x):
            return TaskRunContext.get().task_run.id

        @flow
        def parent_tracking():
            for val in g():
                tr_id = f(val)
            return tr_id

        tr_id = parent_tracking()
        await events_pipeline.process_events()
        tr = await prefect_client.read_task_run(tr_id)
        assert "x" in tr.task_inputs
        assert "__parents__" in tr.task_inputs
        # the parent run and upstream 'x' run are the same
        assert tr.task_inputs["__parents__"][0].id == tr.task_inputs["x"][0].id
        # the parent run is "gen-1000"
        gen_id = tr.task_inputs["__parents__"][0].id
        await events_pipeline.process_events()
        gen_tr = await prefect_client.read_task_run(gen_id)
        assert gen_tr.name == "gen-1000"

    async def test_generator_retries(self):
        """
        Test that a generator can retry and will re-emit its events
        """

        @task(retries=2)
        def g():
            yield 1
            yield 2
            raise ValueError()

        values = []
        try:
            for v in g():
                values.append(v)
        except ValueError:
            pass
        assert values == [1, 2, 1, 2, 1, 2]

    async def test_generator_timeout(self):
        """
        Test that a generator can timeout
        """

        @task(timeout_seconds=1)
        def g():
            yield 1
            time.sleep(2)
            yield 2

        values = []
        with pytest.raises(TimeoutError):
            for v in g():
                values.append(v)
        assert values == [1]

    async def test_generator_doesnt_retry_on_generator_exception(self):
        """
        Test that a generator doesn't retry for normal generator exceptions like StopIteration
        """

        @task(retries=2)
        def g():
            yield 1
            yield 2

        values = []
        try:
            for v in g():
                values.append(v)
        except ValueError:
            pass
        assert values == [1, 2]

    async def test_generator_finalizer_failure_on_close_does_not_restart(
        self, prefect_client: PrefectClient
    ):
        """
        A finalizer that raises while the consumer closes the generator must not
        restart the task body (regression test for #23592).
        """

        @task(retries=1)
        async def generator():
            starts.append("start")
            try:
                yield 1
                yield 2
            finally:
                cleanups.append(TaskRunContext.get() is not None)
                raise ValueError("cleanup failed")

        starts = []
        cleanups = []

        gen = generator()
        assert await anext(gen) == 1
        try:
            with pytest.raises(ValueError, match="^cleanup failed$"):
                await gen.aclose()
        finally:
            # Disposal only; the observations above are from the first close.
            try:
                await gen.aclose()
            except (RuntimeError, StopAsyncIteration):
                pass

        assert starts == ["start"]
        assert cleanups == [True]

    async def test_generator_clean_close_with_retries_runs_cleanup_once(
        self, prefect_client: PrefectClient
    ):
        """
        Early closure with retries enabled runs successful cleanup exactly once
        without restarting the task body.
        """

        @task(retries=1)
        async def generator():
            starts.append("start")
            try:
                yield 1
                yield 2
            finally:
                cleanups.append(TaskRunContext.get() is not None)

        starts = []
        cleanups = []

        gen = generator()
        assert await anext(gen) == 1
        await gen.aclose()

        assert starts == ["start"]
        assert cleanups == [True]

    async def test_generator_suppressed_exit_on_close_closes_cleanly(
        self, prefect_client: PrefectClient
    ):
        """
        A generator that suppresses GeneratorExit (e.g. `return` in its finally
        block) closes cleanly, like an undecorated async generator.
        """

        @task(retries=1)
        async def generator():
            starts.append("start")
            try:
                yield 1
            except GeneratorExit:
                # suppress the close and fall off the end
                cleanups.append(TaskRunContext.get() is not None)

        starts = []
        cleanups = []

        gen = generator()
        assert await anext(gen) == 1
        await gen.aclose()

        assert starts == ["start"]
        assert cleanups == [True]

    async def test_sync_generator_finalizer_failure_on_close_does_not_restart(
        self, prefect_client: PrefectClient
    ):
        """
        Sync mirror of the finalizer-failure regression test for #23592.
        """

        @task(retries=1)
        def generator():
            starts.append("start")
            try:
                yield 1
                yield 2
            finally:
                cleanups.append(TaskRunContext.get() is not None)
                raise ValueError("cleanup failed")

        starts = []
        cleanups = []

        gen = generator()
        assert next(gen) == 1
        try:
            with pytest.raises(ValueError, match="^cleanup failed$"):
                gen.close()
        finally:
            try:
                gen.close()
            except (RuntimeError, StopIteration):
                pass

        assert starts == ["start"]
        assert cleanups == [True]

    async def test_sync_generator_clean_close_with_retries_runs_cleanup_once(
        self, prefect_client: PrefectClient
    ):
        """
        Sync mirror of the clean early-close test.
        """

        @task(retries=1)
        def generator():
            starts.append("start")
            try:
                yield 1
                yield 2
            finally:
                cleanups.append(TaskRunContext.get() is not None)

        starts = []
        cleanups = []

        gen = generator()
        assert next(gen) == 1
        gen.close()

        assert starts == ["start"]
        assert cleanups == [True]

    async def test_generator_yields_during_close_raises(
        self, prefect_client: PrefectClient
    ):
        """
        A generator that yields while handling GeneratorExit makes aclose raise
        RuntimeError, matching plain async generator semantics.
        """

        @task(retries=1)
        async def generator():
            starts.append("start")
            try:
                yield 1
            finally:
                yield 99

        starts = []

        gen = generator()
        assert await anext(gen) == 1
        with pytest.raises(
            RuntimeError, match="^async generator ignored GeneratorExit$"
        ):
            await gen.aclose()

        assert starts == ["start"]

    async def test_sync_generator_yields_during_close_raises(
        self, prefect_client: PrefectClient
    ):
        """
        Sync mirror: yielding while handling GeneratorExit makes close raise.
        """

        @task(retries=1)
        def generator():
            starts.append("start")
            try:
                yield 1
            finally:
                yield 99

        starts = []

        gen = generator()
        assert next(gen) == 1
        with pytest.raises(RuntimeError, match="^generator ignored GeneratorExit$"):
            gen.close()

        assert starts == ["start"]

    async def test_generator_finalizer_failure_on_close_rolls_back_transaction(
        self, prefect_client: PrefectClient
    ):
        """
        A finalizer failure while closing the generator must roll the staged
        transaction back rather than committing it.
        """

        events = []

        @task(retries=1)
        async def generator():
            events.append("start")
            try:
                yield 1
            finally:
                raise ValueError("cleanup failed")

        @generator.on_commit
        def commit(txn):
            events.append("commit")

        @generator.on_rollback
        def rollback(txn):
            events.append("rollback")

        gen = generator()
        assert await anext(gen) == 1
        try:
            with pytest.raises(ValueError, match="^cleanup failed$"):
                await gen.aclose()
        finally:
            try:
                await gen.aclose()
            except (RuntimeError, StopAsyncIteration):
                pass

        assert events == ["start", "rollback"]

    def test_generators_can_be_yielded_without_being_consumed(self):
        CONSUMED = []

        @task
        def g():
            CONSUMED.append("g")
            yield 1
            yield 2

        @task
        def f_return():
            return g()

        @task
        def f_yield():
            yield g()

        # returning a generator automatically consumes it
        # because it can't be serialized
        f_return()
        assert CONSUMED == ["g"]
        CONSUMED.clear()

        gen = next(f_yield())
        assert CONSUMED == []
        list(gen)
        assert CONSUMED == ["g"]


class TestAsyncGenerators:
    async def test_generator_task(self):
        """
        Test for generator behavior including StopIteration
        """

        @task
        async def g():
            yield 1
            yield 2

        counter = 0
        async for val in g():
            if counter == 0:
                assert val == 1
            if counter == 1:
                assert val == 2
            assert counter <= 1
            counter += 1

    async def test_generator_task_requires_return_type_result(self):
        @task
        async def g():
            yield 1

        with pytest.raises(
            ValueError, match="The return_type for a generator task must be 'result'"
        ):
            async for i in g(return_state=True):
                pass

    async def test_generator_task_states(
        self, prefect_client: PrefectClient, events_pipeline
    ):
        """
        Test for generator behavior including StopIteration
        """

        @task
        async def g():
            yield TaskRunContext.get().task_run.id

        async for val in g():
            tr_id = val
            await events_pipeline.process_events()
            tr = await prefect_client.read_task_run(tr_id)
            assert tr.state.is_running()

        await events_pipeline.process_events()
        tr = await prefect_client.read_task_run(tr_id)
        assert tr.state.is_completed()

    async def test_generator_task_with_exception(self):
        @task
        async def g():
            yield 1
            raise ValueError("xyz")

        with pytest.raises(ValueError, match="xyz"):
            async for val in g():
                assert val == 1

    async def test_generator_task_with_exception_is_failed(
        self, prefect_client: PrefectClient, events_pipeline
    ):
        @task
        async def g():
            yield TaskRunContext.get().task_run.id
            raise ValueError("xyz")

        with pytest.raises(ValueError, match="xyz"):
            async for val in g():
                tr_id = val
        await events_pipeline.process_events()
        tr = await prefect_client.read_task_run(tr_id)
        assert tr.state.is_failed()

    async def test_generator_parent_tracking(
        self, prefect_client: PrefectClient, events_pipeline
    ):
        """ """

        @task(task_run_name="gen-1000")
        async def g():
            yield 1000

        @task
        async def f(x):
            return TaskRunContext.get().task_run.id

        @flow
        async def parent_tracking():
            async for val in g():
                tr_id = await f(val)
            return tr_id

        tr_id = await parent_tracking()
        await events_pipeline.process_events()
        tr = await prefect_client.read_task_run(tr_id)
        assert "x" in tr.task_inputs
        assert "__parents__" in tr.task_inputs
        # the parent run and upstream 'x' run are the same
        assert tr.task_inputs["__parents__"][0].id == tr.task_inputs["x"][0].id
        # the parent run is "gen-1000"
        gen_id = tr.task_inputs["__parents__"][0].id
        await events_pipeline.process_events()
        gen_tr = await prefect_client.read_task_run(gen_id)
        assert gen_tr.name == "gen-1000"

    async def test_generator_retries(self):
        """
        Test that a generator can retry and will re-emit its events
        """

        @task(retries=2)
        async def g():
            yield 1
            yield 2
            raise ValueError()

        values = []
        try:
            async for v in g():
                values.append(v)
        except ValueError:
            pass
        assert values == [1, 2, 1, 2, 1, 2]

    async def test_generator_timeout_with_async_sleep(self):
        """
        Test that a generator can timeout
        """

        @task(timeout_seconds=0.1)
        async def g():
            yield 1
            await asyncio.sleep(2)
            yield 2

        values = []
        with pytest.raises(TimeoutError):
            async for v in g():
                values.append(v)
        assert values == [1]

    async def test_generator_doesnt_retry_on_generator_exception(self):
        """
        Test that a generator doesn't retry for normal generator exceptions like StopIteration
        """

        @task(retries=2)
        async def g():
            yield 1
            yield 2

        values = []
        try:
            async for v in g():
                values.append(v)
        except ValueError:
            pass
        assert values == [1, 2]


class TestTaskConcurrencyLimits:
    async def test_tag_concurrency(self):
        task_run_id = None

        @task(tags=["limit-tag"])
        async def bar():
            nonlocal task_run_id
            task_run_id = TaskRunContext.get().task_run.id
            return 42

        with mock.patch("prefect.task_engine._aconcurrency") as mock_aconcurrency:
            # Set up the mock to act as an async context manager
            mock_aconcurrency.return_value.__aenter__ = mock.AsyncMock(
                return_value=None
            )
            mock_aconcurrency.return_value.__aexit__ = mock.AsyncMock(return_value=None)

            await bar()

            # Check that aconcurrency was called with the correct V2 limit names and holder
            mock_aconcurrency.assert_called_once()
            args, kwargs = mock_aconcurrency.call_args
            assert args == ()  # No positional args in new implementation
            assert kwargs["names"] == ["tag:limit-tag"]
            assert kwargs["occupy"] == 1
            assert kwargs["holder"] is not None
            assert kwargs["holder"].type == "task_run"
            assert kwargs["holder"].id == task_run_id

    def test_tag_concurrency_sync(self):
        task_run_id = None

        @task(tags=["limit-tag"])
        def bar():
            nonlocal task_run_id
            task_run_id = TaskRunContext.get().task_run.id
            return 42

        with mock.patch("prefect.task_engine._concurrency") as mock_concurrency:
            # Set up the mock to act as a context manager
            mock_concurrency.return_value.__enter__ = mock.Mock(return_value=None)
            mock_concurrency.return_value.__exit__ = mock.Mock(return_value=None)

            bar()

            # Check that concurrency was called with the correct V2 limit names and holder
            mock_concurrency.assert_called_once()
            args, kwargs = mock_concurrency.call_args
            assert args == ()  # No positional args in new implementation
            assert kwargs["names"] == ["tag:limit-tag"]
            assert kwargs["occupy"] == 1
            assert kwargs["holder"] is not None
            assert kwargs["holder"].type == "task_run"
            assert kwargs["holder"].id == task_run_id

    async def test_tag_concurrency_is_taken_prior_to_running_state(
        self, events_pipeline, prefect_client
    ):
        """
        Tests that the synchronous engine attempts concurrency acquisition
        *after* entering the Running state (specifically, during call_task_fn).
        Mocking the acquisition function to raise ensures the task crashes
        *after* being marked as Running.
        """
        task_run_id = None

        @task(tags=["limit-tag"])
        def bar():
            # This task function body might not even run if the mocked
            # concurrency context raises immediately in call_task_fn
            pass

        def side_effect(*args, **kwargs):
            # This side effect simulates the concurrency context raising an error
            # when acquire_concurrency_slots is called.
            nonlocal task_run_id
            # Capture the task_run_id when acquire is attempted
            if task_run_context := TaskRunContext.get():
                if task_run_context.task_run:
                    task_run_id = task_run_context.task_run.id
            raise BaseException("stop concurrency")  # Simulate acquisition failure

        # Mock the V2 concurrency function at the task_engine level
        with mock.patch(
            "prefect.task_engine._concurrency",
            side_effect=side_effect,
        ):
            # The task call itself should raise because the mocked function raises
            with pytest.raises(BaseException, match="stop concurrency"):
                bar()

            # Ensure task_run_id was captured (meaning acquire was attempted)
            assert task_run_id is not None

            # Wait for events to process
            await events_pipeline.process_events()

            # Read the final states from the API
            task_run_states = await prefect_client.read_task_run_states(task_run_id)

            # EXPECTED SEQUENCE: Pending -> Crashed
            # The engine catches the BaseException and transitions to Crashed.
            assert [state.name for state in task_run_states] == [
                "Pending",
                "Crashed",
            ]

    async def test_tag_concurrency_is_taken_prior_to_running_state_async(
        self, events_pipeline, prefect_client
    ):
        """
        Tests that the asynchronous engine attempts concurrency acquisition
        *before* entering the Running state (within the start method).
        Mocking the acquisition function to raise ensures the task crashes
        *before* being marked as Running.
        """
        task_run_id = None

        @task(tags=["limit-tag"])
        async def bar():
            pass

        def side_effect(*args, **kwargs):
            # This side effect simulates the aconcurrency context raising an error
            # when acquire_concurrency_slots is called.
            nonlocal task_run_id
            # Capture the task_run_id when acquire is attempted
            if task_run_context := TaskRunContext.get():
                if task_run_context.task_run:
                    task_run_id = task_run_context.task_run.id
            raise BaseException("stop concurrency")  # Simulate acquisition failure

        # Mock the V2 async concurrency function at the task_engine level
        with mock.patch(
            "prefect.task_engine._aconcurrency",
            side_effect=side_effect,
        ):
            # The task call itself should raise because the mocked function raises
            with pytest.raises(BaseException, match="stop concurrency"):
                await bar()

            # Ensure task_run_id was captured (meaning acquire was attempted)
            assert task_run_id is not None

            # Wait for events to process
            await events_pipeline.process_events()

            # Read the final states from the API
            task_run_states = await prefect_client.read_task_run_states(task_run_id)

            assert [state.name for state in task_run_states] == [
                "Pending",
                "Crashed",
            ]

    def test_tag_concurrency_sync_with_tags_context(self):
        task_run_id = None

        @task
        def bar():
            nonlocal task_run_id
            task_run_id = TaskRunContext.get().task_run.id
            return 42

        with mock.patch("prefect.task_engine._concurrency") as mock_concurrency:
            # Set up the mock to act as a context manager
            mock_concurrency.return_value.__enter__ = mock.Mock(return_value=None)
            mock_concurrency.return_value.__exit__ = mock.Mock(return_value=None)

            with tags("limit-tag"):
                bar()

            # Check that concurrency was called with the correct V2 limit names and holder
            mock_concurrency.assert_called_once()
            args, kwargs = mock_concurrency.call_args
            assert args == ()  # No positional args in new implementation
            assert kwargs["names"] == ["tag:limit-tag"]
            assert kwargs["occupy"] == 1
            assert kwargs["holder"] is not None
            assert kwargs["holder"].type == "task_run"
            assert kwargs["holder"].id == task_run_id

    async def test_tag_concurrency_with_tags_context(self):
        task_run_id = None

        @task
        async def bar():
            nonlocal task_run_id
            task_run_id = TaskRunContext.get().task_run.id
            return 42

        with mock.patch("prefect.task_engine._aconcurrency") as mock_aconcurrency:
            # Set up the mock to act as an async context manager
            mock_aconcurrency.return_value.__aenter__ = mock.AsyncMock(
                return_value=None
            )
            mock_aconcurrency.return_value.__aexit__ = mock.AsyncMock(return_value=None)

            with tags("limit-tag"):
                await bar()

            # Check that aconcurrency was called with the correct V2 limit names and holder
            mock_aconcurrency.assert_called_once()
            args, kwargs = mock_aconcurrency.call_args
            assert args == ()
            assert kwargs["names"] == ["tag:limit-tag"]
            assert kwargs["occupy"] == 1
            assert kwargs["holder"] is not None
            assert kwargs["holder"].type == "task_run"
            assert kwargs["holder"].id == task_run_id

    async def test_no_tags_no_concurrency(self):
        @task
        async def bar():
            return 42

        with mock.patch("prefect.task_engine._aconcurrency") as mock_aconcurrency:
            # Set up the mock to act as an async context manager
            mock_aconcurrency.return_value.__aenter__ = mock.AsyncMock(
                return_value=None
            )
            mock_aconcurrency.return_value.__aexit__ = mock.AsyncMock(return_value=None)

            await bar()

            # Should be called with empty names when there are no tags
            mock_aconcurrency.assert_called_once()
            args, kwargs = mock_aconcurrency.call_args
            assert args == ()
            assert kwargs["names"] == []
            assert kwargs["occupy"] == 1
            assert kwargs["holder"] is not None
            assert kwargs["holder"].type == "task_run"

    def test_no_tags_no_concurrency_sync(self):
        @task
        def bar():
            return 42

        with mock.patch("prefect.task_engine._concurrency") as mock_concurrency:
            # Set up the mock to act as a sync context manager
            mock_concurrency.return_value.__enter__ = mock.MagicMock(return_value=None)
            mock_concurrency.return_value.__exit__ = mock.MagicMock(return_value=None)

            bar()

            # Should be called with empty names when there are no tags
            mock_concurrency.assert_called_once()
            args, kwargs = mock_concurrency.call_args
            assert args == ()
            assert kwargs["names"] == []
            assert kwargs["occupy"] == 1
            assert kwargs["holder"] is not None
            assert kwargs["holder"].type == "task_run"

    async def test_tag_concurrency_does_not_create_limits(self, prefect_client):
        task_run_id = None

        @task(tags=["limit-tag"])
        async def bar():
            nonlocal task_run_id
            task_run_id = TaskRunContext.get().task_run.id
            return 42

        with mock.patch("prefect.task_engine._aconcurrency") as mock_aconcurrency:
            # Set up the mock to act as an async context manager
            mock_aconcurrency.return_value.__aenter__ = mock.AsyncMock(
                return_value=None
            )
            mock_aconcurrency.return_value.__aexit__ = mock.AsyncMock(return_value=None)

            await bar()

            # Check that aconcurrency was called with the correct V2 limit names and holder
            mock_aconcurrency.assert_called_once()
            args, kwargs = mock_aconcurrency.call_args
            assert args == ()
            assert kwargs["names"] == ["tag:limit-tag"]
            assert kwargs["occupy"] == 1
            assert kwargs["holder"] is not None
            assert kwargs["holder"].type == "task_run"
            assert kwargs["holder"].id == task_run_id

            # V2 global concurrency limits are different from V1 limits
            # We don't expect V1 limits to be created
            limits = await prefect_client.read_concurrency_limits(10, 0)
            assert len(limits) == 0


class TestRunStateIsDenormalized:
    async def test_state_attributes_are_denormalized_async_success(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task
        async def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id

            task_run = TaskRunContext.get().task_run

            # while we are Running, we should have the state attributes copied onto the
            # current task run instance
            assert task_run.state
            assert task_run.state_id == task_run.state.id
            assert task_run.state_type == task_run.state.type == StateType.RUNNING
            assert task_run.state_name == task_run.state.name == "Running"

        await run_task_async(foo)
        await events_pipeline.process_events()
        task_run = await prefect_client.read_task_run(ID)

        assert task_run
        assert task_run.state

        assert task_run.state_id == task_run.state.id
        assert task_run.state_type == task_run.state.type == StateType.COMPLETED
        assert task_run.state_name == task_run.state.name == "Completed"

    async def test_state_attributes_are_denormalized_async_failure(
        self, prefect_client, events_pipeline
    ):
        ID = None

        @task
        async def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id

            task_run = TaskRunContext.get().task_run

            # while we are Running, we should have the state attributes copied onto the
            # current task run instance
            assert task_run.state
            assert task_run.state_id == task_run.state.id
            assert task_run.state_type == task_run.state.type == StateType.RUNNING
            assert task_run.state_name == task_run.state.name == "Running"

            raise ValueError("woops!")

        with pytest.raises(ValueError, match="woops!"):
            await run_task_async(foo)

        await events_pipeline.process_events()
        task_run = await prefect_client.read_task_run(ID)

        assert task_run
        assert task_run.state

        assert task_run.state_id == task_run.state.id
        assert task_run.state_type == task_run.state.type == StateType.FAILED
        assert task_run.state_name == task_run.state.name == "Failed"

    def test_state_attributes_are_denormalized_sync_success(
        self, sync_prefect_client, events_pipeline
    ):
        ID = None

        @task
        def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id

            task_run = TaskRunContext.get().task_run

            # while we are Running, we should have the state attributes copied onto the
            # current task run instance
            assert task_run.state
            assert task_run.state_id == task_run.state.id
            assert task_run.state_type == task_run.state.type == StateType.RUNNING
            assert task_run.state_name == task_run.state.name == "Running"

        run_task_sync(foo)
        events_pipeline.process_events(_sync=True)
        task_run = sync_prefect_client.read_task_run(ID)

        assert task_run
        assert task_run.state

        assert task_run.state_id == task_run.state.id
        assert task_run.state_type == task_run.state.type == StateType.COMPLETED
        assert task_run.state_name == task_run.state.name == "Completed"

    def test_state_attributes_are_denormalized_sync_failure(
        self, sync_prefect_client, events_pipeline
    ):
        ID = None

        @task
        def foo():
            nonlocal ID
            ID = TaskRunContext.get().task_run.id

            task_run = TaskRunContext.get().task_run

            # while we are Running, we should have the state attributes copied onto the
            # current task run instance
            assert task_run.state
            assert task_run.state_id == task_run.state.id
            assert task_run.state_type == task_run.state.type == StateType.RUNNING
            assert task_run.state_name == task_run.state.name == "Running"

            raise ValueError("woops!")

        with pytest.raises(ValueError, match="woops!"):
            run_task_sync(foo)

        events_pipeline.process_events(_sync=True)
        task_run = sync_prefect_client.read_task_run(ID)

        assert task_run
        assert task_run.state

        assert task_run.state_id == task_run.state.id
        assert task_run.state_type == task_run.state.type == StateType.FAILED
        assert task_run.state_name == task_run.state.name == "Failed"

    async def test_state_details_have_denormalized_task_run_id_async(self):
        proof_that_i_ran = uuid4()

        @task
        async def foo():
            task_run = TaskRunContext.get().task_run

            assert task_run
            assert task_run.state
            assert task_run.state.state_details

            assert task_run.state.state_details.flow_run_id is None
            assert task_run.state.state_details.task_run_id == task_run.id

            return proof_that_i_ran

        assert await run_task_async(foo) == proof_that_i_ran

    async def test_state_details_have_denormalized_flow_run_id_async(self):
        proof_that_i_ran = uuid4()

        @flow
        async def the_flow():
            return foo()

        @task
        async def foo():
            task_run = TaskRunContext.get().task_run

            assert task_run
            assert task_run.state
            assert task_run.state.state_details

            assert task_run.state.state_details.flow_run_id == task_run.flow_run_id
            assert task_run.state.state_details.task_run_id == task_run.id

            return proof_that_i_ran

        assert await the_flow() == proof_that_i_ran

    def test_state_details_have_denormalized_task_run_id_sync(self):
        proof_that_i_ran = uuid4()

        @task
        def foo():
            task_run = TaskRunContext.get().task_run

            assert task_run
            assert task_run.state
            assert task_run.state.state_details

            assert task_run.state.state_details.flow_run_id is None
            assert task_run.state.state_details.task_run_id == task_run.id

            return proof_that_i_ran

        assert run_task_sync(foo) == proof_that_i_ran

    def test_state_details_have_denormalized_flow_run_id_sync(self):
        proof_that_i_ran = uuid4()

        @flow
        def the_flow():
            return foo()

        @task
        def foo():
            task_run = TaskRunContext.get().task_run

            assert task_run
            assert task_run.state
            assert task_run.state.state_details

            assert task_run.state.state_details.flow_run_id == task_run.flow_run_id
            assert task_run.state.state_details.task_run_id == task_run.id

            return proof_that_i_ran

        assert the_flow() == proof_that_i_ran


class TestTransactionHooks:
    @pytest.mark.parametrize("is_async", [False, True])
    async def test_returned_failure_keeps_failed_state_after_rollback(
        self, is_async: bool, prefect_client: PrefectClient, events_pipeline: Any
    ):
        @task
        def fail() -> State:
            return Failed(data=ValueError("temporary"))

        @task
        async def async_fail() -> State:
            return Failed(data=ValueError("temporary"))

        state = (
            await async_fail(return_state=True) if is_async else fail(return_state=True)
        )
        await events_pipeline.process_events()
        states = await prefect_client.read_task_run_states(
            state.state_details.task_run_id
        )
        assert [s.name for s in states] == ["Pending", "Running", "Failed"]

    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize("return_state", [False, True])
    @pytest.mark.parametrize("has_parent", [False, True])
    @pytest.mark.parametrize("retries,recover", [(0, False), (1, False), (1, True)])
    async def test_returned_failure_transaction_hooks(
        self,
        is_async: bool,
        return_state: bool,
        has_parent: bool,
        retries: int,
        recover: bool,
    ):
        attempts = 0
        events: list[str] = []
        transactions: list[Transaction | AsyncTransaction] = []

        def fail() -> State | str:
            nonlocal attempts
            attempts += 1
            txn = get_transaction()
            assert txn is not None
            transactions.append(txn)
            if recover and attempts > 1:
                return "recovered"
            return Failed(data=ValueError("temporary"))

        async def async_fail() -> State | str:
            return fail()

        failing_task = task(
            async_fail if is_async else fail,
            retries=retries,
            persist_result=False,
        )

        @failing_task.on_commit
        def commit(txn: Transaction) -> None:
            events.append("task_commit")

        @failing_task.on_rollback
        def rollback(txn: Transaction) -> None:
            events.append("task_rollback")

        async with AsyncExitStack() as stack:
            if has_parent:
                parent = (
                    await stack.enter_async_context(atransaction())
                    if is_async
                    else stack.enter_context(transaction())
                )
                parent.stage(
                    None,
                    on_commit_hooks=[lambda txn: events.append("parent_commit")],
                    on_rollback_hooks=[lambda txn: events.append("parent_rollback")],
                )
            result = (
                await failing_task(return_state=return_state)
                if is_async
                else failing_task(return_state=return_state)
            )
            assert attempts == retries + 1
            if recover:
                assert not transactions[-1].is_rolled_back()
                if return_state:
                    assert result.is_completed()
                    assert await result.result() == "recovered"
                else:
                    assert result == "recovered"
            else:
                assert transactions[-1].is_rolled_back()
                assert result.is_failed()
                with pytest.raises(ValueError, match="temporary"):
                    await result.result()
            if has_parent:
                assert parent.is_rolled_back() is (not recover)

        expected = ["task_commit" if recover else "task_rollback"]
        if has_parent:
            expected.append("parent_commit" if recover else "parent_rollback")
        assert events == expected

    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize("retries,recover", [(0, False), (1, False), (1, True)])
    async def test_raised_exception_retry_transaction_hooks(
        self,
        is_async: bool,
        retries: int,
        recover: bool,
    ):
        attempts = 0
        events: list[str] = []

        def write_report() -> str:
            return "42 rows"

        async def async_write_report() -> str:
            return write_report()

        writer = task(
            async_write_report if is_async else write_report,
            persist_result=False,
        )

        @writer.on_rollback
        def undo_report(txn: Transaction) -> None:
            events.append("writer_rollback")

        @writer.on_commit
        def commit_report(txn: Transaction) -> None:
            events.append("writer_commit")

        def notify() -> str:
            nonlocal attempts
            attempts += 1
            if recover and attempts > 1:
                return "notified"
            raise ConnectionError("temporary")

        async def async_notify() -> str:
            return notify()

        notifier = task(
            async_notify if is_async else notify,
            retries=retries,
            persist_result=False,
        )

        @notifier.on_commit
        def commit_notify(txn: Transaction) -> None:
            events.append("notifier_commit")

        if is_async:

            @flow
            async def pipeline() -> str:
                async with atransaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    await writer()
                    return await notifier()

            state = await pipeline(return_state=True)
        else:

            @flow
            def pipeline() -> str:
                with transaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    writer()
                    return notifier()

            state = pipeline(return_state=True)

        assert attempts == retries + 1
        if recover:
            assert state.is_completed()
            assert await state.result() == "notified"
            assert events == ["writer_commit", "notifier_commit", "parent_commit"]
        else:
            assert state.is_failed()
            assert events == ["parent_rollback", "writer_rollback"]

    @pytest.mark.parametrize("is_async", [False, True])
    async def test_retry_condition_fn_false_rolls_back_parent(self, is_async: bool):
        attempts = 0
        events: list[str] = []

        def setup_step() -> str:
            return "done"

        async def async_setup_step() -> str:
            return setup_step()

        setup_task = task(
            async_setup_step if is_async else setup_step,
            persist_result=False,
        )

        @setup_task.on_rollback
        def undo_setup(txn: Transaction) -> None:
            events.append("setup_rollback")

        def fail_once() -> str:
            nonlocal attempts
            attempts += 1
            raise ValueError("non-retryable")

        async def async_fail_once() -> str:
            return fail_once()

        failing_task = task(
            async_fail_once if is_async else fail_once,
            retries=2,
            retry_condition_fn=lambda t, tr, s: False,
            persist_result=False,
        )

        if is_async:

            @flow
            async def pipeline() -> None:
                async with atransaction() as parent:
                    parent.stage(
                        None,
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    await setup_task()
                    await failing_task()

            state = await pipeline(return_state=True)
        else:

            @flow
            def pipeline() -> None:
                with transaction() as parent:
                    parent.stage(
                        None,
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    setup_task()
                    failing_task()

            state = pipeline(return_state=True)

        assert attempts == 1
        assert state.is_failed()
        assert events == ["parent_rollback", "setup_rollback"]

    @pytest.mark.parametrize("is_async", [False, True])
    async def test_keyed_transaction_commits_after_task_retry(self, is_async: bool):
        key = f"keyed-retry-txn-{uuid4()}"
        work_runs = 0
        flaky_attempts = 0

        def do_work() -> str:
            nonlocal work_runs
            work_runs += 1
            return f"work-{work_runs}"

        async def async_do_work() -> str:
            return do_work()

        worker = task(async_do_work if is_async else do_work)

        def flaky() -> str:
            nonlocal flaky_attempts
            flaky_attempts += 1
            if flaky_attempts == 1:
                raise RuntimeError("transient")
            return "ok"

        async def async_flaky() -> str:
            return flaky()

        flaky_task = task(async_flaky if is_async else flaky, retries=1)

        if is_async:

            @flow
            async def pipeline() -> bool:
                async with atransaction(key=key) as txn:
                    if txn.is_committed():
                        return True
                    await worker()
                    await flaky_task()
                    return False

            assert await pipeline() is False
            assert await pipeline() is True
        else:

            @flow
            def pipeline() -> bool:
                with transaction(key=key) as txn:
                    if txn.is_committed():
                        return True
                    worker()
                    flaky_task()
                    return False

            assert pipeline() is False
            assert pipeline() is True

        assert flaky_attempts == 2
        assert work_runs == 1

    @pytest.mark.parametrize("is_async", [False, True])
    async def test_later_failure_rolls_back_recovered_task(self, is_async: bool):
        attempts = 0
        recovered_rollback_ran = False

        def recoverable() -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient")
            return "recovered"

        async def async_recoverable() -> str:
            return recoverable()

        recoverable_task = task(
            async_recoverable if is_async else recoverable,
            retries=1,
            persist_result=False,
        )

        @recoverable_task.on_rollback
        def undo_recoverable(txn: Transaction) -> None:
            nonlocal recovered_rollback_ran
            recovered_rollback_ran = True

        def fail_later() -> None:
            raise ValueError("permanent")

        async def async_fail_later() -> None:
            fail_later()

        later_task = task(
            async_fail_later if is_async else fail_later,
            persist_result=False,
        )

        if is_async:

            @flow
            async def pipeline() -> None:
                async with atransaction():
                    await recoverable_task()
                    await later_task()

            state = await pipeline(return_state=True)
        else:

            @flow
            def pipeline() -> None:
                with transaction():
                    recoverable_task()
                    later_task()

            state = pipeline(return_state=True)

        assert attempts == 2
        assert state.is_failed()
        assert recovered_rollback_ran is True

    @pytest.mark.parametrize("is_async", [False, True])
    async def test_outer_cached_task_with_inner_retrying_task(self, is_async: bool):
        inner_attempts = 0
        outer_runs = 0
        outer_rollback_ran = False

        def inner() -> str:
            nonlocal inner_attempts
            inner_attempts += 1
            if inner_attempts == 1:
                raise RuntimeError("transient inner")
            return "inner-ok"

        async def async_inner() -> str:
            return inner()

        inner_task = task(async_inner if is_async else inner, retries=1)

        if is_async:

            @task(cache_policy=INPUTS)
            async def outer(x: str) -> str:
                nonlocal outer_runs
                outer_runs += 1
                return await inner_task()

            @outer.on_rollback
            def undo_outer(txn: Transaction) -> None:
                nonlocal outer_rollback_ran
                outer_rollback_ran = True

            @flow
            async def pipeline() -> tuple[str, str]:
                key = str(uuid4())
                return await outer(key), await outer(key)

            state = await pipeline(return_state=True)
        else:

            @task(cache_policy=INPUTS)
            def outer(x: str) -> str:
                nonlocal outer_runs
                outer_runs += 1
                return inner_task()

            @outer.on_rollback
            def undo_outer(txn: Transaction) -> None:
                nonlocal outer_rollback_ran
                outer_rollback_ran = True

            @flow
            def pipeline() -> tuple[str, str]:
                key = str(uuid4())
                return outer(key), outer(key)

            state = pipeline(return_state=True)

        assert state.is_completed()
        assert await state.result() == ("inner-ok", "inner-ok")
        assert inner_attempts == 2
        assert outer_runs == 1
        assert outer_rollback_ran is False

    @pytest.mark.parametrize("is_async", [False, True])
    async def test_retrying_task_rolls_back_own_child_without_rolling_back_parent(
        self,
        is_async: bool,
    ):
        attempts = 0
        events: list[str] = []

        def child_step(attempt: int) -> str:
            return f"child-{attempt}"

        async def async_child_step(attempt: int) -> str:
            return child_step(attempt)

        child_task = task(
            async_child_step if is_async else child_step,
            persist_result=False,
        )

        @child_task.on_rollback
        def undo_child(txn: Transaction) -> None:
            events.append("child_rollback")

        @child_task.on_commit
        def commit_child(txn: Transaction) -> None:
            events.append("child_commit")

        if is_async:

            @task(retries=1, persist_result=False)
            async def retrying_parent_step() -> str:
                nonlocal attempts
                attempts += 1
                await child_task(attempts)
                if attempts == 1:
                    raise RuntimeError("transient")
                return "ok"

            @flow
            async def pipeline() -> str:
                async with atransaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    return await retrying_parent_step()

            state = await pipeline(return_state=True)
        else:

            @task(retries=1, persist_result=False)
            def retrying_parent_step() -> str:
                nonlocal attempts
                attempts += 1
                child_task(attempts)
                if attempts == 1:
                    raise RuntimeError("transient")
                return "ok"

            @flow
            def pipeline() -> str:
                with transaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    return retrying_parent_step()

            state = pipeline(return_state=True)

        assert state.is_completed()
        assert attempts == 2
        assert events == ["child_rollback", "child_commit", "parent_commit"]

    @pytest.mark.timeout(method="thread")
    @pytest.mark.parametrize("is_async", [False, True])
    @pytest.mark.parametrize("retries,recover", [(0, False), (1, True)])
    async def test_timeout_retry_transaction_rollback(
        self,
        is_async: bool,
        retries: int,
        recover: bool,
    ):
        attempts = 0
        events: list[str] = []

        def setup_step() -> str:
            return "setup"

        async def async_setup_step() -> str:
            return setup_step()

        setup_task = task(
            async_setup_step if is_async else setup_step,
            persist_result=False,
        )

        @setup_task.on_rollback
        def undo_setup(txn: Transaction) -> None:
            events.append("setup_rollback")

        if is_async:

            @task(retries=retries, timeout_seconds=0.1, persist_result=False)
            async def slow_task() -> str:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    await anyio.sleep(2)
                return "fast"

            @flow
            async def pipeline() -> str:
                async with atransaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    await setup_task()
                    return await slow_task()

            state = await pipeline(return_state=True)
        else:

            @task(retries=retries, timeout_seconds=0.1, persist_result=False)
            def slow_task() -> str:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    time.sleep(2)
                return "fast"

            @flow
            def pipeline() -> str:
                with transaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    setup_task()
                    return slow_task()

            state = pipeline(return_state=True)

        assert attempts == retries + 1
        if recover:
            assert state.is_completed()
            assert await state.result() == "fast"
            assert events == ["parent_commit"]
        else:
            assert state.is_failed()
            assert events == ["parent_rollback", "setup_rollback"]

    @pytest.mark.parametrize("is_async", [False, True])
    async def test_generator_task_retry_in_transaction(self, is_async: bool):
        attempts = 0
        events: list[str] = []

        def setup_step() -> str:
            return "setup"

        async def async_setup_step() -> str:
            return setup_step()

        setup_task = task(
            async_setup_step if is_async else setup_step,
            persist_result=False,
        )

        @setup_task.on_rollback
        def undo_setup(txn: Transaction) -> None:
            events.append("setup_rollback")

        if is_async:

            @task(retries=1, persist_result=False)
            async def flaky_gen():
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("transient gen error")
                yield 1
                yield 2

            @flow
            async def pipeline() -> list[int]:
                async with atransaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    await setup_task()
                    return [item async for item in flaky_gen()]

            state = await pipeline(return_state=True)
        else:

            @task(retries=1, persist_result=False)
            def flaky_gen():
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("transient gen error")
                yield 1
                yield 2

            @flow
            def pipeline() -> list[int]:
                with transaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    setup_task()
                    return list(flaky_gen())

            state = pipeline(return_state=True)

        assert state.is_completed()
        assert await state.result() == [1, 2]
        assert attempts == 2
        assert events == ["parent_commit"]

    @pytest.mark.parametrize("is_async", [False, True])
    async def test_serializable_retrying_task_releases_lock_between_attempts(
        self,
        is_async: bool,
    ):
        attempts = 0
        events: list[str] = []
        lock_manager = MemoryLockManager()
        policy = INPUTS.configure(
            isolation_level=IsolationLevel.SERIALIZABLE,
            lock_manager=lock_manager,
        )

        def flaky(x: str) -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient")
            return f"ok-{x}"

        async def async_flaky(x: str) -> str:
            return flaky(x)

        flaky_task = task(
            async_flaky if is_async else flaky,
            retries=1,
            cache_policy=policy,
        )
        key = str(uuid4())

        if is_async:

            @flow
            async def pipeline() -> str:
                async with atransaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    return await flaky_task(key)

            state = await pipeline(return_state=True)
        else:

            @flow
            def pipeline() -> str:
                with transaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    return flaky_task(key)

            state = pipeline(return_state=True)

        assert state.is_completed()
        assert await state.result() == f"ok-{key}"
        assert attempts == 2
        assert events == ["parent_commit"]

    async def test_serializable_lock_acquisition_respects_task_timeout(self):
        events: list[str] = []
        lock_manager = MemoryLockManager()
        cache_key = f"lock-timeout-{uuid4()}"
        policy = INPUTS.configure(
            isolation_level=IsolationLevel.SERIALIZABLE,
            lock_manager=lock_manager,
        )

        assert lock_manager.acquire_lock(cache_key, holder="other-holder")

        def release_on_retry(t, tr, state):
            if tr.run_count == 2:
                lock_manager.release_lock(cache_key, holder="other-holder")

        @task(
            retries=1,
            timeout_seconds=0.1,
            cache_policy=policy,
            cache_key_fn=lambda ctx, params: cache_key,
            on_running=[release_on_retry],
        )
        async def contended_task() -> str:
            return "acquired"

        @flow
        async def pipeline() -> str:
            async with atransaction() as parent:
                parent.stage(
                    None,
                    on_commit_hooks=[lambda txn: events.append("parent_commit")],
                    on_rollback_hooks=[lambda txn: events.append("parent_rollback")],
                )
                return await contended_task()

        try:
            state = await pipeline(return_state=True)
        finally:
            if lock_manager.is_locked(cache_key):
                lock_manager.release_lock(cache_key, holder="other-holder")

        assert state.is_completed()
        assert await state.result() == "acquired"
        assert events == ["parent_commit"]

    @pytest.mark.parametrize("failure_mode", ["raise", "return_failed"])
    @pytest.mark.parametrize("is_async", [False, True])
    async def test_immediate_retry_on_running_hook_runs_outside_failed_attempt_transaction(
        self,
        is_async: bool,
        failure_mode: str,
    ):
        attempts = 0
        events: list[str] = []

        def sync_hook_child() -> str:
            return "from-hook"

        async def async_hook_child() -> str:
            return "from-hook"

        hook_child = task(async_hook_child if is_async else sync_hook_child)

        @hook_child.on_commit
        def _hook_child_commit(txn):
            events.append("hook_child_commit")

        @hook_child.on_rollback
        def _hook_child_rollback(txn):
            events.append("hook_child_rollback")

        def sync_on_running(t, tr, state):
            if tr.run_count == 2:
                hook_child()

        async def async_on_running(t, tr, state):
            if tr.run_count == 2:
                await hook_child()

        def flaky() -> str | State:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                if failure_mode == "return_failed":
                    return Failed(message="transient")
                raise RuntimeError("transient")
            return "recovered"

        async def async_flaky() -> str | State:
            return flaky()

        flaky_task = task(
            async_flaky if is_async else flaky,
            retries=1,
            on_running=[async_on_running if is_async else sync_on_running],
        )

        if is_async:

            @flow
            async def pipeline() -> str:
                async with atransaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    return await flaky_task()

            state = await pipeline(return_state=True)
        else:

            @flow
            def pipeline() -> str:
                with transaction() as parent:
                    parent.stage(
                        None,
                        on_commit_hooks=[lambda txn: events.append("parent_commit")],
                        on_rollback_hooks=[
                            lambda txn: events.append("parent_rollback")
                        ],
                    )
                    return flaky_task()

            state = pipeline(return_state=True)

        assert state.is_completed()
        assert await state.result() == "recovered"
        assert attempts == 2
        assert "hook_child_rollback" not in events
        assert "hook_child_commit" in events
        assert "parent_commit" in events
        assert "parent_rollback" not in events

    async def test_task_transitions_to_rolled_back_on_transaction_rollback(
        self,
        events_pipeline,
        prefect_client,
    ):
        task_run_state = None

        @task
        def foo():
            pass

        @foo.on_rollback
        def rollback(txn):
            pass

        @flow
        def txn_flow():
            with transaction():
                nonlocal task_run_state
                task_run_state = foo(return_state=True)
                raise ValueError("txn failed")

        txn_flow(return_state=True)

        task_run_id = task_run_state.state_details.task_run_id

        await events_pipeline.process_events()
        task_run_states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in task_run_states]
        assert state_names == [
            "Pending",
            "Running",
            "Completed",
            "RolledBack",
        ]

    async def test_task_transitions_to_rolled_back_on_transaction_rollback_async(
        self,
        events_pipeline,
        prefect_client,
    ):
        task_run_state = None

        @task
        async def foo():
            pass

        @foo.on_rollback
        def rollback(txn):
            pass

        @flow
        async def txn_flow():
            with transaction():
                nonlocal task_run_state
                task_run_state = await foo(return_state=True)
                raise ValueError("txn failed")

        await txn_flow(return_state=True)

        task_run_id = task_run_state.state_details.task_run_id

        await events_pipeline.process_events()
        task_run_states = await prefect_client.read_task_run_states(task_run_id)

        state_names = [state.name for state in task_run_states]
        assert state_names == [
            "Pending",
            "Running",
            "Completed",
            "RolledBack",
        ]

    def test_rollback_errors_are_logged(self, caplog):
        @task
        def foo():
            pass

        @foo.on_rollback
        def rollback(txn):
            raise RuntimeError("whoops!")

        @flow
        def txn_flow():
            with transaction():
                foo()
                raise ValueError("txn failed")

        txn_flow(return_state=True)
        assert "An error was encountered while running rollback hook" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "whoops!" in caplog.text

    def test_rollback_hook_execution_and_completion_are_logged(self, caplog):
        @task
        def foo():
            pass

        @foo.on_rollback
        def rollback(txn):
            pass

        @flow
        def txn_flow():
            with transaction():
                foo()
                raise ValueError("txn failed")

        txn_flow(return_state=True)
        assert "Running rollback hook 'rollback'" in caplog.text
        assert "Rollback hook 'rollback' finished running successfully" in caplog.text

    def test_commit_errors_are_logged(self, caplog):
        @task
        def foo():
            pass

        @foo.on_commit
        def rollback(txn):
            raise RuntimeError("whoops!")

        @flow
        def txn_flow():
            with transaction():
                foo()

        txn_flow(return_state=True)
        assert "An error was encountered while running commit hook" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "whoops!" in caplog.text

    def test_commit_hook_execution_and_completion_are_logged(self, caplog):
        @task
        def foo():
            pass

        @foo.on_commit
        def commit(txn):
            pass

        @flow
        def txn_flow():
            with transaction():
                foo()

        txn_flow(return_state=True)
        assert "Running commit hook 'commit'" in caplog.text
        assert "Commit hook 'commit' finished running successfully" in caplog.text

    async def test_async_rollback_hooks(self):
        spy = AsyncMock()

        @task
        def foo():
            pass

        @foo.on_rollback
        async def rollback(txn):
            await spy()

        with pytest.raises(RuntimeError):
            with transaction():
                foo()
                raise RuntimeError("Zut alors!")

        spy.assert_called_once()

    async def test_async_commit_hooks(self):
        spy = AsyncMock()

        @task
        def foo():
            pass

        @foo.on_commit
        async def commit(txn):
            await spy()

        with transaction():
            foo()

        spy.assert_called_once()


class TestTaskTagConcurrencyWarnings:
    """Tests to ensure that automatic tag-based concurrency checks don't produce noisy warnings."""

    def test_task_with_tags_no_concurrency_limit_no_warning_sync(self, caplog):
        """Verify sync tasks with tags don't log warnings when no concurrency limit exists."""

        @task(tags=["test-tag"])
        def tagged_task():
            return 42

        with caplog.at_level(logging.WARNING):
            result = tagged_task()

        assert result == 42

        # Check that there are no WARNING logs about missing concurrency limits
        warning_records = [
            record
            for record in caplog.records
            if record.levelname == "WARNING"
            and "Concurrency limits" in record.message
            and "do not exist" in record.message
        ]
        assert len(warning_records) == 0, (
            f"Expected no concurrency warnings, but found {len(warning_records)}: "
            f"{[r.message for r in warning_records]}"
        )

    async def test_task_with_tags_no_concurrency_limit_no_warning_async(self, caplog):
        """Verify async tasks with tags don't log warnings when no concurrency limit exists."""

        @task(tags=["test-tag"])
        async def tagged_task():
            return 42

        with caplog.at_level(logging.WARNING):
            result = await tagged_task()

        assert result == 42

        # Check that there are no WARNING logs about missing concurrency limits
        warning_records = [
            record
            for record in caplog.records
            if record.levelname == "WARNING"
            and "Concurrency limits" in record.message
            and "do not exist" in record.message
        ]
        assert len(warning_records) == 0, (
            f"Expected no concurrency warnings, but found {len(warning_records)}: "
            f"{[r.message for r in warning_records]}"
        )

    def test_task_with_multiple_tags_no_concurrency_limit_no_warning_sync(self, caplog):
        """Verify sync tasks with multiple tags don't log warnings when no concurrency limits exist."""

        @task(tags=["tag1", "tag2", "tag3"])
        def multi_tagged_task():
            return "success"

        with caplog.at_level(logging.WARNING):
            result = multi_tagged_task()

        assert result == "success"

        # Check that there are no WARNING logs about missing concurrency limits
        warning_records = [
            record
            for record in caplog.records
            if record.levelname == "WARNING"
            and "Concurrency limits" in record.message
            and "do not exist" in record.message
        ]
        assert len(warning_records) == 0, (
            f"Expected no concurrency warnings, but found {len(warning_records)}: "
            f"{[r.message for r in warning_records]}"
        )

    def test_explicit_concurrency_call_with_nonexistent_limit_shows_warning(
        self, caplog
    ):
        """Verify explicit concurrency() calls still show warnings when limit doesn't exist."""

        @task
        def task_with_explicit_concurrency():
            with concurrency("nonexistent-limit"):
                return "done"

        with caplog.at_level(logging.WARNING):
            result = task_with_explicit_concurrency()

        assert result == "done"

        # Check that there IS a WARNING log about missing concurrency limit
        warning_records = [
            record
            for record in caplog.records
            if record.levelname == "WARNING"
            and "Concurrency limits" in record.message
            and "do not exist" in record.message
        ]
        assert len(warning_records) == 1, (
            f"Expected exactly 1 concurrency warning for explicit call, "
            f"but found {len(warning_records)}"
        )
        assert "nonexistent-limit" in warning_records[0].message

    async def test_explicit_concurrency_call_with_nonexistent_limit_shows_warning_async(
        self, caplog
    ):
        """Verify explicit async concurrency() calls still show warnings when limit doesn't exist."""

        @task
        async def task_with_explicit_concurrency():
            async with aconcurrency("nonexistent-limit"):
                return "done"

        with caplog.at_level(logging.WARNING):
            result = await task_with_explicit_concurrency()

        assert result == "done"

        # Check that there IS a WARNING log about missing concurrency limit
        warning_records = [
            record
            for record in caplog.records
            if record.levelname == "WARNING"
            and "Concurrency limits" in record.message
            and "do not exist" in record.message
        ]
        assert len(warning_records) == 1, (
            f"Expected exactly 1 concurrency warning for explicit call, "
            f"but found {len(warning_records)}"
        )
        assert "nonexistent-limit" in warning_records[0].message


class TestTaskRunSuspension:
    async def _create_deployment_backed_flow_run(
        self,
        prefect_client: PrefectClient,
        suspension_flow,
    ):
        flow_id = await prefect_client.create_flow(suspension_flow)
        deployment_id = await prefect_client.create_deployment(
            flow_id=flow_id,
            name=f"task-run-suspension-{uuid4()}",
        )
        return await prefect_client.create_flow_run_from_deployment(deployment_id)

    @pytest.mark.parametrize("engine_type", ["sync", "async"])
    async def test_task_completion_checks_flow_run_suspension(
        self,
        prefect_client: PrefectClient,
        engine_type: Literal["sync", "async"],
    ):
        task_ran = False
        flow_continued = False
        commit_ran = False
        rollback_ran = False

        if engine_type == "sync":

            @task
            def suspending_task():
                nonlocal task_ran
                task_ran = True
                flow_run_context = FlowRunContext.get()
                assert flow_run_context
                suspend_flow_run(flow_run_id=flow_run_context.flow_run.id)
                return "done"

            @flow(name=f"test_task_completion_checks_suspension_{uuid4()}")
            def suspendable_flow():
                nonlocal flow_continued
                suspending_task()
                flow_continued = True
        else:

            @task
            async def suspending_task():
                nonlocal task_ran
                task_ran = True
                flow_run_context = FlowRunContext.get()
                assert flow_run_context
                await suspend_flow_run(flow_run_id=flow_run_context.flow_run.id)
                return "done"

            @flow(name=f"test_task_completion_checks_suspension_{uuid4()}")
            async def suspendable_flow():
                nonlocal flow_continued
                await suspending_task()
                flow_continued = True

        @suspending_task.on_commit
        def commit_hook(_txn):
            nonlocal commit_ran
            commit_ran = True

        @suspending_task.on_rollback
        def rollback_hook(_txn):
            nonlocal rollback_ran
            rollback_ran = True

        flow_run = await self._create_deployment_backed_flow_run(
            prefect_client, suspendable_flow
        )

        with pytest.raises(Pause):
            if engine_type == "sync":
                run_flow_sync(suspendable_flow, flow_run=flow_run)
            else:
                await run_flow_async(suspendable_flow, flow_run=flow_run)

        assert task_ran
        assert commit_ran
        assert not rollback_ran
        assert not flow_continued

        flow_run = await prefect_client.read_flow_run(flow_run.id)
        assert flow_run.state.is_paused(), flow_run.state
        assert flow_run.state.name == "Suspended"

    @pytest.mark.parametrize("engine_type", ["sync", "async"])
    async def test_generator_task_yield_checks_flow_run_suspension(
        self,
        prefect_client: PrefectClient,
        engine_type: Literal["sync", "async"],
    ):
        task_ran = False
        flow_loop_ran = False

        if engine_type == "sync":

            @task
            def suspending_generator_task():
                nonlocal task_ran
                task_ran = True
                flow_run_context = FlowRunContext.get()
                assert flow_run_context
                suspend_flow_run(flow_run_id=flow_run_context.flow_run.id)
                yield "should-not-yield"

            @flow(name=f"test_generator_task_yield_checks_suspension_{uuid4()}")
            def suspendable_flow():
                nonlocal flow_loop_ran
                for _ in suspending_generator_task():
                    flow_loop_ran = True
        else:

            @task
            async def suspending_generator_task():
                nonlocal task_ran
                task_ran = True
                flow_run_context = FlowRunContext.get()
                assert flow_run_context
                await suspend_flow_run(flow_run_id=flow_run_context.flow_run.id)
                yield "should-not-yield"

            @flow(name=f"test_generator_task_yield_checks_suspension_{uuid4()}")
            async def suspendable_flow():
                nonlocal flow_loop_ran
                async for _ in suspending_generator_task():
                    flow_loop_ran = True

        flow_run = await self._create_deployment_backed_flow_run(
            prefect_client, suspendable_flow
        )

        with pytest.raises(Pause):
            if engine_type == "sync":
                run_flow_sync(suspendable_flow, flow_run=flow_run)
            else:
                await run_flow_async(suspendable_flow, flow_run=flow_run)

        assert task_ran
        assert not flow_loop_ran

        flow_run = await prefect_client.read_flow_run(flow_run.id)
        assert flow_run.state.is_paused(), flow_run.state
        assert flow_run.state.name == "Suspended"

    @pytest.mark.parametrize("method", ["wait", "result"])
    def test_concurrent_future_resolution_checks_parent_flow_suspension(
        self,
        method: Literal["wait", "result"],
    ):
        @flow
        def suspendable_flow():
            wrapped_future: concurrent.futures.Future[str] = concurrent.futures.Future()
            wrapped_future.set_result("done")
            future = PrefectConcurrentFuture(
                task_run_id=uuid4(),
                wrapped_future=wrapped_future,
            )

            flow_run_context = FlowRunContext.get()
            assert flow_run_context
            flow_run_context.flow_run_suspension_request.mark_requested(Suspended())

            if method == "wait":
                future.wait()
            else:
                future.result()

        with pytest.raises(Pause):
            suspendable_flow()


class TestWaitUntilReadySync:
    def test_is_noop_when_no_scheduled_time(self):
        """When there's no scheduled time, wait_until_ready is a no-op."""

        @task
        def my_task():
            return 42

        engine = SyncTaskRunEngine(task=my_task)
        with engine.initialize_run():
            # Initial state is pending
            assert engine.state.is_pending()
            # Call wait_until_ready - should be a no-op since no scheduled_time
            engine.wait_until_ready()
            # State should still be pending (transition to running happens elsewhere)
            assert engine.state.is_pending()

    def test_transitions_to_running_with_past_scheduled_time(self):
        """When scheduled_time is in the past, transitions to Running immediately."""

        @task
        def my_task():
            return 42

        engine = SyncTaskRunEngine(task=my_task)
        with engine.initialize_run():
            # Set up a state with a scheduled time in the past
            scheduled_time = now("UTC") - timedelta(seconds=10)
            new_state = Pending(
                state_details=StateDetails(scheduled_time=scheduled_time)
            )
            engine.task_run.state = new_state

            start = time.time()
            engine.wait_until_ready()
            elapsed = time.time() - start

            # Should not have waited (or very minimal time)
            assert elapsed < 0.5
            # State should now be Running
            assert engine.state.is_running()

    def test_transitions_to_retrying_when_awaiting_retry(self):
        """When state name is 'AwaitingRetry', transitions to Retrying state."""

        @task
        def my_task():
            return 42

        engine = SyncTaskRunEngine(task=my_task)
        with engine.initialize_run():
            # Set up an AwaitingRetry state with a scheduled time in the past
            scheduled_time = now("UTC") - timedelta(seconds=1)
            new_state = AwaitingRetry(
                state_details=StateDetails(scheduled_time=scheduled_time)
            )
            engine.task_run.state = new_state

            engine.wait_until_ready()

            # State should now be Retrying (not Running)
            assert engine.state.name == "Retrying"


class TestPydanticTaskArgumentWithUnsetPrivateAttributes:
    """Regression tests for https://github.com/PrefectHQ/prefect/issues/23514"""

    class Document(pydantic.BaseModel):
        text: Any
        _cache: dict[str, Any] = pydantic.PrivateAttr()

    def test_sync_task(self):
        @task
        def read(document: Any) -> tuple[str, bool]:
            return document.text, hasattr(document, "_cache")

        @flow
        def my_flow() -> tuple[str, bool]:
            return read(self.Document(text=quote("parsed text")))

        assert my_flow() == ("parsed text", False)

    async def test_async_task(self):
        @task
        async def read(document: Any) -> tuple[str, bool]:
            return document.text, hasattr(document, "_cache")

        @flow
        async def my_flow() -> tuple[str, bool]:
            return await read(self.Document(text=quote("parsed text")))

        assert await my_flow() == ("parsed text", False)


class TestRunSchemaObjectAsTaskArgument:
    """Passing a Prefect run schema (FlowRun, TaskRun) directly to a task
    should raise a clear error instead of silently traversing into its
    `.state` attribute and producing a misleading NotReady / upstream-None
    message.  See https://github.com/PrefectHQ/prefect/issues/8415.
    """

    def test_flow_run_as_task_arg_raises_clear_error(self):
        @task
        def some_task(flow_run: FlowRun | None) -> str:
            return "ok"

        @flow
        def my_flow() -> None:
            ctx = get_run_context()
            some_task(flow_run=ctx.flow_run)

        with pytest.raises(
            PrefectException,
            match=r"Passing a `FlowRun` object as a task argument is not supported",
        ):
            my_flow()

    async def test_flow_run_as_task_arg_raises_clear_error_async(self):
        @task
        async def some_task(flow_run: FlowRun | None) -> str:
            return "ok"

        @flow
        async def my_flow() -> None:
            ctx = get_run_context()
            await some_task(flow_run=ctx.flow_run)

        with pytest.raises(
            PrefectException,
            match=r"Passing a `FlowRun` object as a task argument is not supported",
        ):
            await my_flow()

    def test_flow_run_as_mapped_task_arg_raises_clear_error(self):
        @task
        def some_task(flow_run: FlowRun | None, x: int) -> str:
            return "ok"

        @flow
        def my_flow() -> None:
            ctx = get_run_context()
            some_task.map(flow_run=ctx.flow_run, x=[1, 2])

        with pytest.raises(
            PrefectException,
            match=r"Passing a `FlowRun` object as a task argument is not supported",
        ):
            my_flow()

    def test_opaque_flow_run_passes_through(self):
        @task
        def some_task(flow_run: FlowRun | None) -> str:
            return "ok"

        @flow
        def my_flow() -> str:
            ctx = get_run_context()
            return some_task(flow_run=opaque(ctx.flow_run))

        assert my_flow() == "ok"

    async def test_opaque_flow_run_passes_through_async(self):
        @task
        async def some_task(flow_run: FlowRun | None) -> str:
            return "ok"

        @flow
        async def my_flow() -> str:
            ctx = get_run_context()
            return await some_task(flow_run=opaque(ctx.flow_run))

        assert await my_flow() == "ok"

    def test_explicit_state_dependency_still_resolves(self):
        @task
        def upstream() -> int:
            return 42

        @task
        def downstream(value: int) -> int:
            return value + 1

        @flow
        def my_flow() -> int:
            state = upstream(return_state=True)
            return downstream(value=state)

        assert my_flow() == 43

    async def test_explicit_state_dependency_still_resolves_async(self):
        @task
        async def upstream() -> int:
            return 42

        @task
        async def downstream(value: int) -> int:
            return value + 1

        @flow
        async def my_flow() -> int:
            state = await upstream(return_state=True)
            return await downstream(value=state)

        assert await my_flow() == 43

    def test_future_dependency_still_resolves(self):
        @task
        def upstream() -> int:
            return 42

        @task
        def downstream(value: int) -> int:
            return value + 1

        @flow
        def my_flow() -> int:
            future = upstream.submit()
            return downstream(value=future)

        assert my_flow() == 43

    def test_flow_run_returned_from_upstream_via_state_raises_clear_error(self):
        @task
        def get_flow_run() -> FlowRun:
            return FlowRunContext.get().flow_run

        @task
        def use_flow_run(fr: FlowRun) -> str:
            return str(fr.id)

        @flow
        def my_flow() -> str:
            state = get_flow_run(return_state=True)
            return use_flow_run(fr=state)

        with pytest.raises(
            PrefectException,
            match=r"Passing a `FlowRun` object as a task argument is not supported",
        ):
            my_flow()

    def test_flow_run_returned_from_upstream_via_future_raises_clear_error(self):
        @task
        def get_flow_run() -> FlowRun:
            return FlowRunContext.get().flow_run

        @task
        def use_flow_run(fr: FlowRun) -> str:
            return str(fr.id)

        @flow
        def my_flow() -> str:
            future = get_flow_run.submit()
            return use_flow_run(fr=future)

        with pytest.raises(
            PrefectException,
            match=r"Passing a `FlowRun` object as a task argument is not supported",
        ):
            my_flow()
