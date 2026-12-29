import asyncio
import dataclasses
import datetime
import enum
import inspect
import os
import shutil
import signal
import sys
import threading
import time
import uuid
import warnings
from functools import partial
from itertools import combinations
from pathlib import Path
from textwrap import dedent
from typing import Any, Dict, List, Optional
from unittest import mock
from unittest.mock import ANY, AsyncMock, MagicMock, call, create_autospec
from zoneinfo import ZoneInfo

import anyio
import pydantic
import pytest
import regex as re

import prefect
import prefect.exceptions
from prefect import flow, tags, task
from prefect._internal.versioning import GitVersionInfo, VersionInfo, VersionType
from prefect.blocks.core import Block
from prefect.client.orchestration import PrefectClient, SyncPrefectClient
from prefect.client.schemas.filters import LogFilter, LogFilterFlowRunId
from prefect.client.schemas.objects import (
    ConcurrencyLimitConfig,
    TaskRunResult,
    Worker,
    WorkerStatus,
)
from prefect.client.schemas.schedules import (
    CronSchedule,
    IntervalSchedule,
    RRuleSchedule,
)
from prefect.context import FlowRunContext, get_run_context
from prefect.deployments.runner import RunnerDeployment, RunnerStorage
from prefect.docker.docker_image import DockerImage
from prefect.events import DeploymentEventTrigger, Posture
from prefect.exceptions import (
    CancelledRun,
    InvalidNameError,
    MissingFlowError,
    ParameterTypeError,
    ReservedArgumentError,
    ScriptError,
    UnfinishedRun,
)
from prefect.filesystems import LocalFileSystem
from prefect.flows import (
    Flow,
    FlowStateHook,
    load_flow_arguments_from_entrypoint,
    load_flow_from_entrypoint,
    load_flow_from_flow_run,
    load_function_and_convert_to_flow,
    safe_load_flow_from_entrypoint,
)
from prefect.logging import get_run_logger
from prefect.results import ResultRecord
from prefect.runtime import flow_run as flow_run_ctx
from prefect.schedules import Cron, Interval, RRule, Schedule
from prefect.server.schemas.filters import FlowFilter, FlowRunFilter
from prefect.server.schemas.sorting import FlowRunSort
from prefect.settings import (
    PREFECT_FLOW_DEFAULT_RETRIES,
    temporary_settings,
)
from prefect.states import (
    AwaitingRetry,
    Cancelled,
    Cancelling,
    Failed,
    Paused,
    PausedRun,
    Scheduled,
    State,
    StateType,
    raise_state_exception,
)
from prefect.task_runners import ThreadPoolTaskRunner
from prefect.testing.utilities import (
    exceptions_equal,
    get_most_recent_flow_run,
)
from prefect.transactions import get_transaction, transaction
from prefect.types._datetime import DateTime
from prefect.types.entrypoint import EntrypointType
from prefect.utilities.annotations import allow_failure, quote
from prefect.utilities.callables import parameter_schema
from prefect.utilities.collections import flatdict_to_dict
from prefect.utilities.hashing import file_hash

# Give an ample amount of sleep time in order to test flow timeouts
SLEEP_TIME = 10


@pytest.fixture
def mock_sigterm_handler():
    if threading.current_thread() != threading.main_thread():
        pytest.skip("Can't test signal handlers from a thread")
    mock = MagicMock()

    def handler(*args: Any, **kwargs: Any):
        mock(*args, **kwargs)

    prev_handler = signal.signal(signal.SIGTERM, handler)
    try:
        yield handler, mock
    finally:
        signal.signal(signal.SIGTERM, prev_handler)


class TestFlow:
    def test_initializes(self):
        f = Flow(
            name="test",
            fn=lambda **kwargs: 42,
            version="A",
            description="B",
            flow_run_name="hi",
        )
        assert f.name == "test"
        assert f.fn() == 42
        assert f.version == "A"
        assert f.description == "B"
        assert f.flow_run_name == "hi"

    def test_initializes_with_callable_flow_run_name(self):
        f = Flow(name="test", fn=lambda **kwargs: 42, flow_run_name=lambda: "hi")
        assert f.name == "test"
        assert f.fn() == 42
        assert f.flow_run_name() == "hi"

    def test_initializes_with_default_version(self):
        f = Flow(name="test", fn=lambda **kwargs: 42)
        assert isinstance(f.version, str)

    @pytest.mark.parametrize(
        "sourcefile", [None, "<stdin>", "<ipython-input-1-d31e8a6792d4>"]
    )
    def test_version_none_if_source_file_cannot_be_determined(
        self, monkeypatch, sourcefile
    ):
        """
        `getsourcefile` will return `None` when functions are defined interactively,
        or other values on Windows.
        """
        monkeypatch.setattr(
            "prefect.flows.inspect.getsourcefile", MagicMock(return_value=sourcefile)
        )

        f = Flow(name="test", fn=lambda **kwargs: 42)
        assert f.version is None

    def test_raises_on_bad_funcs(self):
        with pytest.raises(TypeError):
            Flow(name="test", fn={})

    def test_default_description_is_from_docstring(self):
        def my_fn():
            """
            Hello
            """

        f = Flow(
            name="test",
            fn=my_fn,
        )
        assert f.description == "Hello"

    def test_default_name_is_from_function(self):
        def my_fn():
            pass

        f = Flow(
            fn=my_fn,
        )
        assert f.name == "my-fn"

    def test_raises_clear_error_when_not_compatible_with_validator(self):
        def my_fn(v__args):
            pass

        with pytest.raises(
            ValueError,
            match="Flow function is not compatible with `validate_parameters`",
        ):
            Flow(fn=my_fn)

    @pytest.mark.parametrize(
        "name",
        [
            "my/flow",
            r"my%flow",
            "my<flow",
            "my>flow",
            "my&flow",
        ],
    )
    def test_invalid_name(self, name):
        with pytest.raises(InvalidNameError, match="contains an invalid character"):
            Flow(fn=lambda: 1, name=name)

    def test_lambda_name_coerced_to_legal_characters(self):
        f = Flow(fn=lambda: 42)
        assert f.name == "unknown-lambda"

    def test_invalid_run_name(self):
        class InvalidFlowRunNameArg:
            def format(*args, **kwargs):
                pass

        with pytest.raises(
            TypeError,
            match=(
                "Expected string or callable for 'flow_run_name'; got"
                " InvalidFlowRunNameArg instead."
            ),
        ):
            Flow(fn=lambda: 1, name="hello", flow_run_name=InvalidFlowRunNameArg())

    def test_using_return_state_in_flow_definition_raises_reserved(self):
        with pytest.raises(
            ReservedArgumentError, match="'return_state' is a reserved argument name"
        ):
            Flow(name="test", fn=lambda return_state: 42, version="A", description="B")

    def test_param_description_from_docstring(self):
        def my_fn(x):
            """
            Hello

            Args:
                x: description
            """

        f = Flow(fn=my_fn)
        assert parameter_schema(f).properties["x"]["description"] == "description"


class TestDecorator:
    def test_flow_decorator_rejects_non_callable_positional_argument(self):
        with pytest.raises(
            TypeError,
            match=(
                "Expected a function, classmethod, or staticmethod for the first positional argument to '@flow'; "
                "got str instead. Use keyword arguments to configure a flow"
            ),
        ):
            flow("Some name")

    def test_flow_decorator_accepts_function_positionally(self):
        def my_flow():
            return "bar"

        decorated_flow = flow(my_flow)

        assert isinstance(decorated_flow, Flow)
        assert decorated_flow.fn is my_flow

    def test_flow_decorator_accepts_classmethod_positionally(self):
        class MyClass:
            @flow
            @classmethod
            def my_flow(cls):
                return cls.__name__

        assert isinstance(MyClass.my_flow, Flow)
        assert MyClass.my_flow() == "MyClass"

    def test_flow_decorator_initializes(self):
        # TODO: We should cover initialization with a task runner once introduced
        @flow(name="foo", version="B", flow_run_name="hi")
        def my_flow():
            return "bar"

        assert isinstance(my_flow, Flow)
        assert my_flow.name == "foo"
        assert my_flow.version == "B"
        assert my_flow.fn() == "bar"
        assert my_flow.flow_run_name == "hi"

    def test_flow_decorator_initializes_with_callable_flow_run_name(self):
        @flow(flow_run_name=lambda: "hi")
        def my_flow():
            return "bar"

        assert isinstance(my_flow, Flow)
        assert my_flow.fn() == "bar"
        assert my_flow.flow_run_name() == "hi"

    def test_flow_decorator_sets_default_version(self):
        my_flow = flow(flatdict_to_dict)

        assert my_flow.version == file_hash(flatdict_to_dict.__globals__["__file__"])

    def test_invalid_run_name(self):
        class InvalidFlowRunNameArg:
            def format(*args, **kwargs):
                pass

        with pytest.raises(
            TypeError,
            match=(
                "Expected string or callable for 'flow_run_name'; got"
                " InvalidFlowRunNameArg instead."
            ),
        ):

            @flow(flow_run_name=InvalidFlowRunNameArg())
            def flow_with_illegal_run_name():
                pass


class TestResultPersistence:
    @pytest.mark.parametrize("persist_result", [True, False])
    def test_persist_result_set_to_bool(self, persist_result: bool):
        @flow(persist_result=persist_result)
        def my_flow():
            pass

        @flow
        def base():
            pass

        new_flow = base.with_options(persist_result=persist_result)

        assert my_flow.persist_result is persist_result
        assert new_flow.persist_result is persist_result

    def test_setting_result_storage_sets_persist_result_to_true(self, tmpdir):
        block = LocalFileSystem(basepath=str(tmpdir))
        block.save("foo-bar-flow", _sync=True)

        @flow(result_storage=block)
        def my_flow():
            pass

        @flow
        def base():
            pass

        new_flow = base.with_options(result_storage=block)

        assert my_flow.persist_result is True
        assert new_flow.persist_result is True

    def test_setting_result_serializer_sets_persist_result_to_true(self):
        @flow(result_serializer="json")
        def my_flow():
            pass

        @flow
        def base():
            pass

        new_flow = base.with_options(result_serializer="json")

        assert my_flow.persist_result is True
        assert new_flow.persist_result is True

    def test_result_storage_accepts_path_object(self, tmpdir):
        from pathlib import Path

        storage_path = Path(tmpdir) / "results"

        @flow(result_storage=storage_path)
        def my_flow():
            return 42

        assert my_flow.result_storage == storage_path
        assert my_flow.persist_result is True

    def test_result_storage_with_path_string(self, tmpdir):
        from pathlib import Path

        storage_path = Path(tmpdir) / "results"

        @flow(result_storage=storage_path, persist_result=True)
        def my_flow():
            return {"data": "test"}

        result = my_flow()
        assert result == {"data": "test"}

    def test_result_storage_path_with_with_options(self, tmpdir):
        from pathlib import Path

        path1 = Path(tmpdir) / "path1"
        path2 = Path(tmpdir) / "path2"

        @flow(result_storage=path1)
        def base():
            pass

        new_flow = base.with_options(result_storage=path2)

        assert base.result_storage == path1
        assert new_flow.result_storage == path2
        assert base.persist_result is True
        assert new_flow.persist_result is True

    def test_result_storage_path_relative(self):
        from pathlib import Path

        @flow(result_storage=Path("./relative/path"))
        def my_flow():
            return "test"

        assert my_flow.result_storage == Path("./relative/path")
        assert my_flow.persist_result is True

    def test_result_storage_unsaved_block_still_rejected(self, tmpdir):
        import pytest

        block = LocalFileSystem(basepath=str(tmpdir))

        with pytest.raises(
            TypeError,
            match="Result storage configuration must be persisted server-side",
        ):

            @flow(result_storage=block)
            def my_flow():
                pass


class TestFlowWithOptions:
    def test_with_options_allows_override_of_flow_settings(self):
        fooblock = LocalFileSystem(basepath="foo")
        barblock = LocalFileSystem(basepath="bar")

        fooblock.save("fooblock", _sync=True)
        barblock.save("barblock", _sync=True)

        @flow(
            name="Initial flow",
            description="Flow before with options",
            flow_run_name="OG",
            timeout_seconds=10,
            validate_parameters=True,
            persist_result=True,
            result_serializer="pickle",
            result_storage=fooblock,
            cache_result_in_memory=False,
            on_completion=None,
            on_failure=None,
            on_cancellation=None,
            on_crashed=None,
        )
        def initial_flow():
            pass

        def failure_hook(flow, flow_run, state):
            return print("Woof!")

        def success_hook(flow, flow_run, state):
            return print("Meow!")

        def cancellation_hook(flow, flow_run, state):
            return print("Fizz Buzz!")

        def crash_hook(flow, flow_run, state):
            return print("Crash!")

        flow_with_options = initial_flow.with_options(
            name="Copied flow",
            description="A copied flow",
            flow_run_name=lambda: "new-name",
            task_runner=ThreadPoolTaskRunner,
            retries=3,
            retry_delay_seconds=20,
            timeout_seconds=5,
            validate_parameters=False,
            persist_result=False,
            result_serializer="json",
            result_storage=barblock,
            cache_result_in_memory=True,
            on_completion=[success_hook],
            on_failure=[failure_hook],
            on_cancellation=[cancellation_hook],
            on_crashed=[crash_hook],
        )

        assert flow_with_options.name == "Copied flow"
        assert flow_with_options.description == "A copied flow"
        assert flow_with_options.flow_run_name() == "new-name"
        assert isinstance(flow_with_options.task_runner, ThreadPoolTaskRunner)
        assert flow_with_options.timeout_seconds == 5
        assert flow_with_options.retries == 3
        assert flow_with_options.retry_delay_seconds == 20
        assert flow_with_options.should_validate_parameters is False
        assert flow_with_options.persist_result is False
        assert flow_with_options.result_serializer == "json"
        assert flow_with_options.result_storage == barblock
        assert flow_with_options.cache_result_in_memory is True
        assert flow_with_options.on_completion_hooks == [success_hook]
        assert flow_with_options.on_failure_hooks == [failure_hook]
        assert flow_with_options.on_cancellation_hooks == [cancellation_hook]
        assert flow_with_options.on_crashed_hooks == [crash_hook]

    def test_with_options_uses_existing_settings_when_no_override(self, tmp_path: Path):
        storage = LocalFileSystem(basepath=tmp_path)
        storage.save("test-overrides", _sync=True)

        @flow(
            name="Initial flow",
            description="Flow before with options",
            task_runner=ThreadPoolTaskRunner,
            timeout_seconds=10,
            validate_parameters=True,
            retries=3,
            retry_delay_seconds=20,
            persist_result=False,
            result_serializer="json",
            result_storage=storage,
            cache_result_in_memory=False,
            log_prints=False,
        )
        def initial_flow():
            pass

        flow_with_options = initial_flow.with_options()

        assert flow_with_options is not initial_flow
        assert flow_with_options.name == "Initial flow"
        assert flow_with_options.description == "Flow before with options"
        assert isinstance(flow_with_options.task_runner, ThreadPoolTaskRunner)
        assert flow_with_options.timeout_seconds == 10
        assert flow_with_options.should_validate_parameters is True
        assert flow_with_options.retries == 3
        assert flow_with_options.retry_delay_seconds == 20
        assert flow_with_options.persist_result is False
        assert flow_with_options.result_serializer == "json"
        assert flow_with_options.result_storage == storage
        assert flow_with_options.cache_result_in_memory is False
        assert flow_with_options.log_prints is False

    @pytest.mark.parametrize(
        "hook_name",
        ["on_completion", "on_failure", "on_cancellation", "on_crashed", "on_running"],
    )
    def test_hooks_are_copied_from_original_flow(self, hook_name: str):
        "Ensure hooks added to the new flow don't affect the original flow"

        def original_hook(flow, flow_run, state):
            pass

        def added_hook(flow, flow_run, state):
            pass

        @flow(**{hook_name: [original_hook]})
        def initial_flow():
            pass

        flow_with_options = initial_flow.with_options(name="With options flow")
        getattr(flow_with_options, hook_name)(added_hook)

        assert getattr(initial_flow, f"{hook_name}_hooks") == [original_hook]
        assert getattr(flow_with_options, f"{hook_name}_hooks") == [
            original_hook,
            added_hook,
        ]

    @pytest.mark.parametrize(
        "hook_name",
        ["on_completion", "on_failure", "on_cancellation", "on_crashed", "on_running"],
    )
    def test_with_options_can_clear_hooks_with_empty_list(self, hook_name: str):
        """An explicit empty list clears inherited hooks instead of keeping them."""

        def original_hook(flow, flow_run, state):
            pass

        @flow(**{hook_name: [original_hook]})
        def initial_flow():
            pass

        cleared_flow = initial_flow.with_options(**{hook_name: []})
        inherited_flow = initial_flow.with_options()

        assert getattr(cleared_flow, f"{hook_name}_hooks") == []
        assert getattr(inherited_flow, f"{hook_name}_hooks") == [original_hook]
        assert getattr(initial_flow, f"{hook_name}_hooks") == [original_hook]

    def test_with_options_can_unset_timeout_seconds_with_zero(self):
        @flow(timeout_seconds=1)
        def initial_flow():
            pass

        flow_with_options = initial_flow.with_options(timeout_seconds=0)
        assert flow_with_options.timeout_seconds is None

    def test_with_options_can_unset_retries_with_zero(self):
        @flow(retries=3)
        def initial_flow():
            pass

        flow_with_options = initial_flow.with_options(retries=0)
        assert flow_with_options.retries == 0

    def test_with_options_can_unset_retry_delay_seconds_with_zero(self):
        @flow(retry_delay_seconds=3)
        def initial_flow():
            pass

        flow_with_options = initial_flow.with_options(retry_delay_seconds=0)
        assert flow_with_options.retry_delay_seconds == 0

    def test_with_options_uses_parent_flow_run_name_if_not_provided(self):
        def generate_flow_run_name():
            return "new-name"

        @flow(retry_delay_seconds=3, flow_run_name=generate_flow_run_name)
        def initial_flow():
            pass

        flow_with_options = initial_flow.with_options()
        assert flow_with_options.flow_run_name is generate_flow_run_name

    def test_with_options_can_unset_result_options_with_none(self, tmp_path: Path):
        storage = LocalFileSystem(basepath=tmp_path)
        storage.save("test-unset", _sync=True)

        @flow(
            result_serializer="json",
            result_storage=storage,
        )
        def initial_flow():
            pass

        flow_with_options = initial_flow.with_options(
            result_serializer=None,
            result_storage=None,
        )
        assert flow_with_options.result_serializer is None
        assert flow_with_options.result_storage is None

    def test_with_options_signature_aligns_with_flow_signature(self):
        flow_params = set(inspect.signature(flow).parameters.keys())
        with_options_params = set(
            inspect.signature(Flow.with_options).parameters.keys()
        )
        # `with_options` does not accept a new function
        flow_params.remove("_FlowDecorator__fn")
        # `self` isn't in flow decorator
        with_options_params.remove("self")

        assert flow_params == with_options_params

    def get_flow_run_name():
        name = "test"
        date = "todays_date"
        return f"{name}-{date}"

    @pytest.mark.parametrize(
        "name, match",
        [
            (1, "Expected string for flow parameter 'name'; got int instead."),
            (
                get_flow_run_name,
                (
                    "Expected string for flow parameter 'name'; got function instead."
                    " Perhaps you meant to call it?"
                ),
            ),
        ],
    )
    def test_flow_name_non_string_raises(self, name, match):
        with pytest.raises(TypeError, match=match):
            Flow(
                name=name,
                fn=lambda **kwargs: 42,
                version="A",
                description="B",
                flow_run_name="hi",
            )

    @pytest.mark.parametrize(
        "name",
        [
            "test",
            (get_flow_run_name()),
        ],
    )
    def test_flow_name_string_succeeds(
        self,
        name,
    ):
        f = Flow(
            name=name,
            fn=lambda **kwargs: 42,
            version="A",
            description="B",
            flow_run_name="hi",
        )
        assert f.name == name

    def test_with_options_preserves_classmethod_context(self):
        class BaseProcessor:
            @classmethod
            def get_multiplier(cls):
                return 1

            @flow
            @classmethod
            def process(cls, x: int):
                return x * cls.get_multiplier()

        class ChildProcessor(BaseProcessor):
            @classmethod
            def get_multiplier(cls):
                return 2

        assert BaseProcessor.process(5) == 5
        assert ChildProcessor.process(5) == 10

        new_flow = ChildProcessor.process.with_options()
        assert new_flow(5) == 10


class TestFlowCall:
    async def test_call_creates_flow_run_and_runs(self):
        @flow(version="test", name=f"foo-{uuid.uuid4()}")
        def foo(x, y=3, z=3):
            return x + y + z

        assert foo(1, 2) == 6

        flow_run = await get_most_recent_flow_run(flow_name=foo.name)
        assert flow_run.parameters == {"x": 1, "y": 2, "z": 3}
        assert flow_run.flow_version == foo.version

    async def test_async_call_creates_flow_run_and_runs(self):
        @flow(version="test", name=f"foo-{uuid.uuid4()}")
        async def foo(x, y=3, z=3):
            return x + y + z

        assert await foo(1, 2) == 6

        flow_run = await get_most_recent_flow_run(flow_name=foo.name)
        assert flow_run.parameters == {"x": 1, "y": 2, "z": 3}
        assert flow_run.flow_version == foo.version

    async def test_call_with_return_state_true(self):
        @flow()
        def foo(x, y=3, z=3):
            return x + y + z

        state = foo(1, 2, return_state=True)

        assert isinstance(state, State)
        assert await state.result() == 6

    def test_call_coerces_parameter_types(self):
        import pydantic  # force this test to use pydantic v2 as its BaseModel iff pydantic v2 is installed

        class CustomType(pydantic.BaseModel):
            z: int

        @flow(version="test")
        def foo(x: int, y: List[int], zt: CustomType):
            return x + sum(y) + zt.z

        result = foo(x="1", y=["2", "3"], zt=CustomType(z=4).model_dump())
        assert result == 10

    def test_call_with_variadic_args(self):
        @flow
        def test_flow(*foo, bar):
            return foo, bar

        assert test_flow(1, 2, 3, bar=4) == ((1, 2, 3), 4)

    def test_call_with_variadic_keyword_args(self):
        @flow
        def test_flow(foo, bar, **foobar):
            return foo, bar, foobar

        assert test_flow(1, 2, x=3, y=4, z=5) == (1, 2, dict(x=3, y=4, z=5))

    async def test_fails_but_does_not_raise_on_incompatible_parameter_types(self):
        @flow(version="test")
        def foo(x: int):
            pass

        state = foo(x="foo", return_state=True)

        with pytest.raises(ParameterTypeError):
            await state.result()

    def test_call_ignores_incompatible_parameter_types_if_asked(self):
        @flow(version="test", validate_parameters=False)
        def foo(x: int):
            return x

        assert foo(x="foo") == "foo"

    @pytest.mark.parametrize("error", [ValueError("Hello"), None])
    async def test_final_state_reflects_exceptions_during_run(self, error):
        @flow(version="test")
        def foo():
            if error:
                raise error

        state = foo(return_state=True)

        # Assert the final state is correct
        assert state.is_failed() if error else state.is_completed()
        assert exceptions_equal(await state.result(raise_on_failure=False), error)

    async def test_final_state_respects_returned_state(self):
        @flow(version="test")
        def foo():
            return State(
                type=StateType.FAILED,
                message="Test returned state",
                data="hello!",
            )

        state = foo(return_state=True)

        # Assert the final state is correct
        assert state.is_failed()
        assert await state.result(raise_on_failure=False) == "hello!"
        assert state.message == "Test returned state"

    async def test_flow_state_reflects_returned_task_run_state(self):
        @task
        def fail():
            raise ValueError("Test")

        @flow(version="test")
        def foo():
            return fail(return_state=True)

        flow_state = foo(return_state=True)

        assert flow_state.is_failed()

        # The task run state is returned as the data of the flow state
        task_run_state = await flow_state.result(raise_on_failure=False)
        assert isinstance(task_run_state, State)
        assert task_run_state.is_failed()
        with pytest.raises(ValueError, match="Test"):
            await task_run_state.result()

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    async def test_flow_state_defaults_to_task_states_when_no_return_failure(self):
        @task
        def fail():
            raise ValueError("Test")

        @flow(version="test")
        def foo():
            fail(return_state=True)
            fail(return_state=True)
            return None

        flow_state = foo(return_state=True)

        assert flow_state.is_failed()

        # The task run states are returned as the data of the flow state
        task_run_states = await flow_state.result(raise_on_failure=False)
        assert len(task_run_states) == 2
        assert all(isinstance(state, State) for state in task_run_states)
        task_run_state = task_run_states[0]
        assert task_run_state.is_failed()
        with pytest.raises(ValueError, match="Test"):
            await raise_state_exception(task_run_states[0])

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    async def test_flow_state_defaults_to_task_states_when_no_return_completed(self):
        @task
        def succeed():
            return "foo"

        @flow(version="test")
        def foo():
            succeed()
            succeed()
            return None

        flow_state = foo(return_state=True)

        # The task run states are returned as the data of the flow state
        task_run_states = await flow_state.result()
        assert len(task_run_states) == 2
        assert all(isinstance(state, State) for state in task_run_states)
        assert await task_run_states[0].result() == "foo"

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    async def test_flow_state_default_includes_subflow_states(self):
        @task
        def succeed():
            return "foo"

        @flow
        def fail():
            raise ValueError("bar")

        @flow(version="test")
        def foo():
            succeed(return_state=True)
            fail(return_state=True)
            return None

        states = await foo(return_state=True).result(raise_on_failure=False)
        assert len(states) == 2
        assert all(isinstance(state, State) for state in states)
        assert await states[0].result() == "foo"
        with pytest.raises(ValueError, match="bar"):
            await raise_state_exception(states[1])

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    async def test_flow_state_default_handles_nested_failures(self):
        @task
        def fail_task():
            raise ValueError("foo")

        @flow
        def fail_flow():
            fail_task(return_state=True)

        @flow
        def wrapper_flow():
            fail_flow(return_state=True)

        @flow(version="test")
        def foo():
            wrapper_flow(return_state=True)
            return None

        states = await foo(return_state=True).result(raise_on_failure=False)
        assert len(states) == 1
        state = states[0]
        assert isinstance(state, State)
        with pytest.raises(ValueError, match="foo"):
            await raise_state_exception(state)

    async def test_flow_state_reflects_returned_multiple_task_run_states(self):
        @task
        def fail1():
            raise ValueError("Test 1")

        @task
        def fail2():
            raise ValueError("Test 2")

        @task
        def succeed():
            return True

        @flow(version="test")
        def foo():
            return (
                fail1(return_state=True),
                fail2(return_state=True),
                succeed(return_state=True),
            )

        flow_state = foo(return_state=True)
        assert flow_state.is_failed()
        assert flow_state.message == "2/3 states failed."

        # The task run states are attached as a tuple
        first, second, third = await flow_state.result(raise_on_failure=False)
        assert first.is_failed()
        assert second.is_failed()
        assert third.is_completed()

        with pytest.raises(ValueError, match="Test 1"):
            await first.result()

        with pytest.raises(ValueError, match="Test 2"):
            await second.result()

    def test_flow_can_end_in_paused_state(self):
        @flow
        def my_flow():
            return Paused()

        with pytest.raises(PausedRun, match="result is not available"):
            my_flow()

        flow_state = my_flow(return_state=True)
        assert flow_state.is_paused()

    def test_flow_can_end_in_cancelled_state(self):
        @flow
        def my_flow():
            return Cancelled()

        flow_state = my_flow(return_state=True)
        assert flow_state.is_cancelled()

    async def test_flow_state_with_cancelled_tasks_has_cancelled_state(self):
        @task
        def cancel():
            return Cancelled()

        @task
        def fail():
            raise ValueError("Fail")

        @task
        def succeed():
            return True

        @flow(version="test")
        def my_flow():
            return cancel.submit(), succeed.submit(), fail.submit()

        flow_state = my_flow(return_state=True)
        assert flow_state.is_cancelled()
        assert flow_state.message == "1/3 states cancelled."

        # The task run states are attached as a tuple
        first, second, third = await flow_state.result(raise_on_failure=False)
        assert first.is_cancelled()
        assert second.is_completed()
        assert third.is_failed()

        with pytest.raises(CancelledRun):
            await first.result()

    def test_flow_with_cancelled_subflow_has_cancelled_state(self):
        @task
        def cancel():
            return Cancelled()

        @flow(version="test")
        def subflow():
            return cancel.submit()

        @flow
        def my_flow():
            return subflow(return_state=True)

        flow_state = my_flow(return_state=True)
        assert flow_state.is_cancelled()
        assert flow_state.message == "1/1 states cancelled."

    class BaseFooModel(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(ignored_types=(Flow,))
        x: int

    class BaseFoo:
        def __init__(self, x):
            self.x = x

    @pytest.mark.parametrize("T", [BaseFoo, BaseFooModel])
    def test_flow_supports_instance_methods(self, T):
        class Foo(T):
            @flow
            def instance_method(self):
                return self.x

        f = Foo(x=1)
        assert Foo(x=5).instance_method() == 5
        assert f.instance_method() == 1
        assert isinstance(Foo(x=10).instance_method, Flow)

    @pytest.mark.parametrize("T", [BaseFoo, BaseFooModel])
    def test_flow_supports_instance_methods_called_with_instance(self, T):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/17649
        """

        class Foo(T):
            @flow
            def instance_method(self):
                return self.x

        f = Foo(x=1)
        # call like a class method with provided instance
        assert Foo.instance_method(f) == 1
        # call as instance method to ensure there was no class binding in above call
        assert f.instance_method() == 1

    @pytest.mark.parametrize("T", [BaseFoo, BaseFooModel])
    def test_flow_supports_class_methods(self, T):
        class Foo(T):
            def __init__(self, x):
                self.x = x

            @flow
            @classmethod
            def class_method(cls):
                return cls.__name__

            @classmethod
            @flow
            def class_method_of_a_different_order(cls):
                return cls.__name__

        assert Foo.class_method() == "Foo"
        print(Foo.class_method)
        assert isinstance(Foo.class_method, Flow)

        if sys.version_info < (3, 13):
            assert Foo.class_method_of_a_different_order() == "Foo"
            assert isinstance(Foo.class_method_of_a_different_order, Flow)
        else:
            assert Foo.class_method_of_a_different_order() == "Foo"
            # Doesn't show up as a flow because @classmethod isn't chainable in Python 3.13+
            assert not isinstance(Foo.class_method_of_a_different_order, Flow)

    @pytest.mark.parametrize("T", [BaseFoo, BaseFooModel])
    def test_flow_supports_static_methods(self, T):
        class Foo(T):
            def __init__(self, x):
                self.x = x

            @flow
            @staticmethod
            def static_method():
                return "static"

            @staticmethod
            @flow
            def static_method_of_different_order():
                return "static"

        assert Foo.static_method() == "static"
        assert isinstance(Foo.static_method, Flow)

        assert Foo.static_method_of_different_order() == "static"
        assert isinstance(Foo.static_method_of_different_order, Flow)

    @pytest.mark.parametrize("T", [BaseFoo, BaseFooModel])
    async def test_flow_supports_async_instance_methods(self, T):
        class Foo(T):
            @flow
            async def instance_method(self):
                return self.x

        f = Foo(x=1)
        assert await Foo(x=5).instance_method() == 5
        assert await f.instance_method() == 1
        assert isinstance(Foo(x=10).instance_method, Flow)

    @pytest.mark.parametrize("T", [BaseFoo, BaseFooModel])
    async def test_flow_supports_async_class_methods(self, T):
        class Foo(T):
            def __init__(self, x):
                self.x = x

            @flow
            @classmethod
            async def class_method(cls):
                return cls.__name__

            @classmethod
            @flow
            async def class_method_of_a_different_order(cls):
                return cls.__name__

        assert await Foo.class_method() == "Foo"
        assert isinstance(Foo.class_method, Flow)

        if sys.version_info < (3, 13):
            assert await Foo.class_method_of_a_different_order() == "Foo"
            assert isinstance(Foo.class_method_of_a_different_order, Flow)
        else:
            assert await Foo.class_method_of_a_different_order() == "Foo"
            # Doesn't show up as a flow because @classmethod isn't chainable in Python 3.13+
            assert not isinstance(Foo.class_method_of_a_different_order, Flow)

    @pytest.mark.parametrize("T", [BaseFoo, BaseFooModel])
    async def test_flow_supports_async_static_methods(self, T):
        class Foo(T):
            def __init__(self, x):
                self.x = x

            @staticmethod
            @flow
            async def static_method():
                return "static"

            @staticmethod
            @flow
            async def static_method_of_different_order():
                return "static"

        assert await Foo.static_method() == "static"
        assert isinstance(Foo.static_method, Flow)

        assert await Foo.static_method_of_different_order() == "static"
        assert isinstance(Foo.static_method_of_different_order, Flow)

    def test_flow_supports_instance_methods_with_basemodel(self):
        class Foo(pydantic.BaseModel):
            model_config = pydantic.ConfigDict(ignored_types=(Flow,))
            x: int = 5

            @flow
            def instance_method(self):
                return self.x

        assert Foo().instance_method() == 5
        assert isinstance(Foo().instance_method, Flow)

    def test_flow_supports_class_methods_with_basemodel(self):
        class Foo(pydantic.BaseModel):
            model_config = pydantic.ConfigDict(ignored_types=(Flow,))

            @flow
            @classmethod
            def class_method(cls):
                return cls.__name__

        assert Foo.class_method() == "Foo"
        assert isinstance(Foo.class_method, Flow)

    def test_flow_supports_static_methods_with_basemodel(self):
        class Foo(pydantic.BaseModel):
            model_config = pydantic.ConfigDict(ignored_types=(Flow,))

            @staticmethod
            @flow
            def static_method():
                return "static"

        assert Foo.static_method() == "static"
        assert isinstance(Foo.static_method, Flow)

    def test_returns_when_cache_result_in_memory_is_false_sync_flow(self):
        @flow(cache_result_in_memory=False)
        def my_flow():
            return 42

        assert my_flow() == 42

    async def test_returns_when_cache_result_in_memory_is_false_async_flow(self):
        @flow(cache_result_in_memory=False)
        async def my_flow():
            return 42

        assert await my_flow() == 42

    def test_raises_correct_error_when_cache_result_in_memory_is_false_sync_flow(self):
        @flow(cache_result_in_memory=False)
        def my_flow():
            raise ValueError("Test")

        with pytest.raises(ValueError, match="Test"):
            my_flow()

    async def test_raises_correct_error_when_cache_result_in_memory_is_false_async_flow(
        self,
    ):
        @flow(cache_result_in_memory=False)
        async def my_flow():
            raise ValueError("Test")

        with pytest.raises(ValueError, match="Test"):
            await my_flow()


class TestSubflowCalls:
    async def test_subflow_call_with_no_tasks(self):
        @flow(version="foo")
        def child(x, y, z):
            return x + y + z

        @flow(version="bar")
        def parent(x, y=2, z=3):
            return child(x, y, z)

        assert parent(1, 2) == 6

    def test_subflow_call_with_returned_task(self):
        @task
        def compute(x, y, z):
            return x + y + z

        @flow(version="foo")
        def child(x, y, z):
            return compute(x, y, z)

        @flow(version="bar")
        def parent(x, y=2, z=3):
            return child(x, y, z)

        assert parent(1, 2) == 6

    async def test_async_flow_with_async_subflow_and_async_task(self):
        @task
        async def compute_async(x, y, z):
            return x + y + z

        @flow(version="foo")
        async def child(x, y, z):
            return await compute_async(x, y, z)

        @flow(version="bar")
        async def parent(x, y=2, z=3):
            return await child(x, y, z)

        assert await parent(1, 2) == 6

    async def test_async_flow_with_async_subflow_and_sync_task(self):
        @task
        def compute(x, y, z):
            return x + y + z

        @flow(version="foo")
        async def child(x, y, z):
            return compute(x, y, z)

        @flow(version="bar")
        async def parent(x, y=2, z=3):
            return await child(x, y, z)

        assert await parent(1, 2) == 6

    async def test_async_flow_with_sync_subflow_and_sync_task(self):
        @task
        def compute(x, y, z):
            return x + y + z

        @flow(version="foo")
        def child(x, y, z):
            return compute(x, y, z)

        @flow(version="bar")
        async def parent(x, y=2, z=3):
            return child(x, y, z)

        assert await parent(1, 2) == 6

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    def test_sync_flow_with_async_subflow(self):
        result = "a string, not a coroutine"

        @flow
        async def async_child():
            return result

        @flow
        def parent():
            return async_child()

        assert parent() == result

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    def test_sync_flow_with_async_subflow_and_async_task(self):
        @task
        async def compute(x, y, z):
            return x + y + z

        @flow(version="foo")
        async def child(x, y, z):
            return await compute(x, y, z)

        @flow(version="bar")
        def parent(x, y=2, z=3):
            return child(x, y, z)

        assert parent(1, 2) == 6

    async def test_concurrent_async_subflow(self):
        @task
        async def test_task():
            return 1

        @flow(log_prints=True)
        async def child(i):
            assert await test_task() == 1
            return i

        @flow
        async def parent():
            coros = [child(i) for i in range(5)]
            assert await asyncio.gather(*coros) == list(range(5))

        await parent()

    async def test_recursive_async_subflow(self):
        @task
        async def test_task():
            return 1

        @flow
        async def recurse(i):
            assert await test_task() == 1
            if i == 0:
                return i
            else:
                return i + await recurse(i - 1)

        @flow
        async def parent():
            return await recurse(5)

        assert await parent() == 5 + 4 + 3 + 2 + 1

    def test_recursive_sync_subflow(self):
        @task
        def test_task():
            return 1

        @flow
        def recurse(i):
            assert test_task() == 1
            if i == 0:
                return i
            else:
                return i + recurse(i - 1)

        @flow
        def parent():
            return recurse(5)

        assert parent() == 5 + 4 + 3 + 2 + 1

    def test_recursive_sync_flow(self):
        @task
        def test_task():
            return 1

        @flow
        def recurse(i):
            assert test_task() == 1
            if i == 0:
                return i
            else:
                return i + recurse(i - 1)

        assert recurse(5) == 5 + 4 + 3 + 2 + 1

    async def test_subflow_with_invalid_parameters_is_failed(self, prefect_client):
        @flow
        def child(x: int):
            return x

        @flow
        def parent(x):
            return child(x, return_state=True)

        parent_state = parent("foo", return_state=True)

        with pytest.raises(ParameterTypeError, match="invalid parameters"):
            await parent_state.result()

        child_state = await parent_state.result(raise_on_failure=False)
        flow_run = await prefect_client.read_flow_run(
            child_state.state_details.flow_run_id
        )
        assert flow_run.state.is_failed()

    async def test_subflow_with_invalid_parameters_fails_parent(self):
        child_state = None

        @flow
        def child(x: int):
            return x

        @flow
        def parent():
            nonlocal child_state
            child_state = child("foo", return_state=True)

            return child_state, child(1, return_state=True)

        parent_state = parent(return_state=True)

        assert parent_state.is_failed()
        assert "1/2 states failed." in parent_state.message

        with pytest.raises(ParameterTypeError):
            await child_state.result()

    async def test_subflow_with_invalid_parameters_is_not_failed_without_validation(
        self,
    ):
        @flow(validate_parameters=False)
        def child(x: int):
            return x

        @flow
        def parent(x):
            return child(x)

        assert parent("foo") == "foo"

    async def test_subflow_relationship_tracking(self, prefect_client):
        @flow(version="inner")
        def child(x, y):
            return x + y

        @flow()
        def parent():
            return child(1, 2, return_state=True)

        parent_state = parent(return_state=True)
        parent_flow_run_id = parent_state.state_details.flow_run_id
        child_state = await parent_state.result()
        child_flow_run_id = child_state.state_details.flow_run_id

        child_flow_run = await prefect_client.read_flow_run(child_flow_run_id)

        # This task represents the child flow run in the parent
        parent_flow_run_task = await prefect_client.read_task_run(
            child_flow_run.parent_task_run_id
        )

        assert parent_flow_run_task.task_version == "inner"
        assert parent_flow_run_id != child_flow_run_id, (
            "The subflow run and parent flow run are distinct"
        )

        assert child_state.state_details.task_run_id == parent_flow_run_task.id, (
            "The client subflow run state links to the parent task"
        )

        assert all(
            state.state_details.task_run_id == parent_flow_run_task.id
            for state in await prefect_client.read_flow_run_states(child_flow_run_id)
        ), "All server subflow run states link to the parent task"

        assert (
            parent_flow_run_task.state.state_details.child_flow_run_id
            == child_flow_run_id
        ), "The parent task links to the subflow run id"

        assert (
            parent_flow_run_task.state.state_details.flow_run_id == parent_flow_run_id
        ), "The parent task belongs to the parent flow"

        assert child_flow_run.parent_task_run_id == parent_flow_run_task.id, (
            "The server subflow run links to the parent task"
        )

        assert child_flow_run.id == child_flow_run_id, (
            "The server subflow run id matches the client"
        )

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    async def test_sync_flow_with_async_subflow_and_task_that_awaits_result(self):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/12053, where
        we discovered that a sync flow running an async flow that awaits `.result()`
        on a submitted task's future can hang indefinitely.
        """

        @task
        async def some_async_task():
            return 42

        @flow
        async def integrations_flow():
            future = await some_async_task.submit()
            return await future.result()

        @flow
        def sync_flow():
            return integrations_flow()

        result = sync_flow()

        assert result == 42


class TestFlowRunTags:
    async def test_flow_run_tags_added_at_call(self, prefect_client):
        @flow
        def my_flow():
            pass

        with tags("a", "b"):
            state = my_flow(return_state=True)

        flow_run = await prefect_client.read_flow_run(state.state_details.flow_run_id)
        assert set(flow_run.tags) == {"a", "b"}

    async def test_flow_run_tags_added_to_subflows(self, prefect_client):
        @flow
        def my_flow():
            with tags("c", "d"):
                return my_subflow(return_state=True)

        @flow
        def my_subflow():
            pass

        with tags("a", "b"):
            subflow_state = await my_flow(return_state=True).result()

        flow_run = await prefect_client.read_flow_run(
            subflow_state.state_details.flow_run_id
        )
        assert set(flow_run.tags) == {"a", "b", "c", "d"}


class TestFlowTimeouts:
    @pytest.mark.timeout(method="thread")  # alarm-based pytest-timeout will interfere
    async def test_flows_fail_with_timeout(self):
        @flow(timeout_seconds=0.1)
        def my_flow():
            time.sleep(SLEEP_TIME)

        state = my_flow(return_state=True)
        assert state.is_failed()
        assert state.name == "TimedOut"
        with pytest.raises(TimeoutError):
            await state.result()
        assert "exceeded timeout of 0.1 second(s)" in state.message

    async def test_async_flows_fail_with_timeout(self):
        @flow(timeout_seconds=0.1)
        async def my_flow():
            await anyio.sleep(SLEEP_TIME)

        state = await my_flow(return_state=True)
        assert state.is_failed()
        assert state.name == "TimedOut"
        with pytest.raises(TimeoutError):
            await state.result()
        assert "exceeded timeout of 0.1 second(s)" in state.message

    async def test_timeout_only_applies_if_exceeded(self):
        @flow(timeout_seconds=10)
        def my_flow():
            time.sleep(0.1)

        state = my_flow(return_state=True)
        assert state.is_completed()

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    async def test_user_timeout_is_not_hidden(self):
        @flow(timeout_seconds=30)
        def my_flow():
            raise TimeoutError("Oh no!")

        state = my_flow(return_state=True)
        assert state.is_failed()
        with pytest.raises(TimeoutError, match="Oh no!"):
            await state.result()
        assert "exceeded timeout" not in state.message

    @pytest.mark.timeout(method="thread")  # alarm-based pytest-timeout will interfere
    def test_timeout_does_not_wait_for_completion_for_sync_flows(self, tmp_path):
        completed = False

        @flow(timeout_seconds=0.1)
        def my_flow():
            time.sleep(SLEEP_TIME)
            nonlocal completed
            completed = True

        state = my_flow(return_state=True)

        assert state.is_failed()
        assert "exceeded timeout of 0.1 second(s)" in state.message
        assert not completed

    @pytest.mark.timeout(method="thread")  # alarm-based pytest-timeout will interfere
    def test_timeout_stops_execution_at_next_task_for_sync_flows(self, tmp_path):
        """
        Sync flow runs tasks will fail after a timeout which will cause the flow to exit
        """
        completed = False
        task_completed = False

        @task
        def my_task():
            nonlocal task_completed
            task_completed = True

        @flow(timeout_seconds=0.1)
        def my_flow():
            time.sleep(SLEEP_TIME)
            my_task()
            nonlocal completed
            completed = True

        state = my_flow(return_state=True)

        assert state.is_failed()
        assert "exceeded timeout of 0.1 second(s)" in state.message

        assert not completed
        assert not task_completed

    async def test_timeout_stops_execution_after_await_for_async_flows(self, tmp_path):
        """
        Async flow runs can be cancelled after a timeout
        """
        completed = False

        @flow(timeout_seconds=0.1)
        async def my_flow():
            # Sleep in intervals to give more chances for interrupt
            for _ in range(100):
                await anyio.sleep(0.1)
            nonlocal completed
            completed = True

        state = await my_flow(return_state=True)

        assert state.is_failed()
        assert "exceeded timeout of 0.1 second(s)" in state.message
        assert not completed

    async def test_timeout_stops_execution_in_async_subflows(self, tmp_path):
        """
        Async flow runs can be cancelled after a timeout
        """
        completed = False

        @flow(timeout_seconds=0.1)
        async def my_subflow():
            # Sleep in intervals to give more chances for interrupt
            for _ in range(SLEEP_TIME * 10):
                await anyio.sleep(0.1)
            nonlocal completed
            completed = True

        @flow
        async def my_flow():
            subflow_state = await my_subflow(return_state=True)
            return None, subflow_state

        state = await my_flow(return_state=True)

        (_, subflow_state) = await state.result()
        assert "exceeded timeout of 0.1 second(s)" in subflow_state.message
        assert not completed

    async def test_timeout_stops_execution_in_sync_subflows(self, tmp_path):
        """
        Sync flow runs can be cancelled after a timeout once a task is called
        """
        completed = False

        @task
        def timeout_noticing_task():
            pass

        @flow(timeout_seconds=0.1)
        def my_subflow():
            start = time.monotonic()
            while time.monotonic() - start < 0.5:
                pass
            timeout_noticing_task()
            nonlocal completed
            completed = True

        @flow
        def my_flow():
            subflow_state = my_subflow(return_state=True)
            return None, subflow_state

        state = my_flow(return_state=True)

        (_, subflow_state) = await state.result()
        assert "exceeded timeout of 0.1 second(s)" in subflow_state.message

        assert not completed

    async def test_subflow_timeout_waits_until_execution_starts(self, tmp_path):
        """
        Subflow with a timeout shouldn't start their timeout before the subflow is started.
        Fixes: https://github.com/PrefectHQ/prefect/issues/7903.
        """

        completed = False

        @flow(timeout_seconds=1)
        async def downstream_flow():
            nonlocal completed
            completed = True

        @task
        async def sleep_task(n):
            await anyio.sleep(n)

        @flow
        async def my_flow():
            upstream_sleepers = sleep_task.map([0.5, 1.0])
            await downstream_flow(wait_for=upstream_sleepers)

        state = await my_flow(return_state=True)

        assert state.is_completed()

        # Validate the sleep tasks have ran
        assert completed


class ParameterTestModel(pydantic.BaseModel):
    data: int


class ParameterTestClass:
    pass


class ParameterTestEnum(enum.Enum):
    X = 1
    Y = 2


class TestFlowParameterTypes:
    def test_flow_parameters_can_be_unserializable_types(self):
        @flow
        def my_flow(x):
            return x

        data = ParameterTestClass()
        assert my_flow(data) == data

    def test_flow_parameters_can_be_pydantic_types(self):
        @flow
        def my_flow(x):
            return x

        assert my_flow(ParameterTestModel(data=1)) == ParameterTestModel(data=1)

    @pytest.mark.parametrize(
        "data", ([1, 2, 3], {"foo": "bar"}, {"x", "y"}, 1, "foo", ParameterTestEnum.X)
    )
    def test_flow_parameters_can_be_jsonable_python_types(self, data):
        @flow
        def my_flow(x):
            return x

        assert my_flow(data) == data

    is_python_38 = sys.version_info[:2] == (3, 8)

    def test_type_container_flow_inputs(self):
        if self.is_python_38:

            @flow
            def type_container_input_flow(arg1: List[str]) -> str:
                print(arg1)
                return ",".join(arg1)

        else:

            @flow
            def type_container_input_flow(arg1: List[str]) -> str:
                print(arg1)
                return ",".join(arg1)

        assert type_container_input_flow(["a", "b", "c"]) == "a,b,c"

    def test_subflow_parameters_can_be_unserializable_types(self):
        data = ParameterTestClass()

        @flow
        def my_flow():
            return my_subflow(data)

        @flow
        def my_subflow(x):
            return x

        assert my_flow() == data

    def test_flow_parameters_can_be_unserializable_types_that_raise_value_error(self):
        @flow
        def my_flow(x):
            return x

        data = Exception
        # When passing some parameter types, jsonable_encoder will raise a ValueError
        # for a missing a __dict__ attribute instead of a TypeError.
        # This was notably encountered when using numpy arrays as an
        # input type but applies to exception classes as well.
        # See #1638.
        assert my_flow(data) == data

    def test_serialize_parameters_falls_back_on_self_referential_types(self):
        @flow
        def my_flow(x):
            return x

        class Cyclic:
            def __init__(self):
                self.me = self

        data = Cyclic()
        # jsonable_encoder recurses into unknown objects with no cycle limit, so a
        # self-referential value raises RecursionError instead of TypeError/ValueError.
        # serialize_parameters should fall back to the placeholder rather than crash.
        # See #22244.
        assert my_flow.serialize_parameters({"x": data}) == {"x": "<Cyclic>"}

    def test_serialize_parameters_falls_back_on_arbitrary_encoder_errors(self):
        @flow
        def my_flow(x):
            return x

        class Uncopyable:
            def __reduce__(self):
                raise NotImplementedError

        @dataclasses.dataclass
        class Holder:
            value: Uncopyable

        # jsonable_encoder deep-copies dataclasses, so any error raised by
        # `__reduce__` escapes the encoder. See #23629.
        assert my_flow.serialize_parameters({"x": Holder(Uncopyable())}) == {
            "x": "<Holder>"
        }

    def test_flow_parameter_annotations_can_be_non_pydantic_classes(self):
        class Test:
            pass

        @flow
        def my_flow(instance: Test):
            return instance

        instance = my_flow(Test())
        assert isinstance(instance, Test)

    def test_subflow_parameters_can_be_pydantic_types(self):
        @flow
        def my_flow():
            return my_subflow(ParameterTestModel(data=1))

        @flow
        def my_subflow(x):
            return x

        assert my_flow() == ParameterTestModel(data=1)

    def test_subflow_parameters_from_future_can_be_unserializable_types(self):
        data = ParameterTestClass()

        @flow
        def my_flow():
            return my_subflow(identity(data))

        @task
        def identity(x):
            return x

        @flow
        def my_subflow(x):
            return x

        assert my_flow() == data

    def test_subflow_parameters_can_be_pydantic_models_from_task_future(self):
        @flow
        def my_flow():
            return my_subflow(identity.submit(ParameterTestModel(data=1)))

        @task
        def identity(x):
            return x

        @flow
        def my_subflow(x):
            return x

        assert my_flow() == ParameterTestModel(data=1)

    def test_subflow_parameter_annotations_can_be_normal_classes(self):
        class Test:
            pass

        @flow
        def my_flow(i: Test):
            return my_subflow(i)

        @flow
        def my_subflow(i: Test):
            return i

        instance = my_flow(Test())
        assert isinstance(instance, Test)

    def test_flow_parameter_kwarg_can_be_literally_keys(self):
        """regression test for https://github.com/PrefectHQ/prefect/issues/15610"""

        @flow
        def my_flow(keys: str):
            return keys

        assert my_flow(keys="hello") == "hello"

    @pytest.mark.parametrize("value", [None, 0, False, "ab", {"b": 2}])
    def test_invalid_var_positional_values_are_rejected(self, value):
        @flow
        def my_flow(x: int = 1, *args: int):
            return x, args

        with pytest.raises(ParameterTypeError):
            my_flow.validate_parameters({"args": value})


class TestSubflowTaskInputs:
    async def test_subflow_with_one_upstream_task_future(self, prefect_client):
        @task
        def child_task(x):
            return x

        @flow
        def child_flow(x):
            return x

        @flow
        def parent_flow():
            task_future = child_task.submit(1)
            flow_state = child_flow(x=task_future, return_state=True)
            task_future.wait()
            task_state = task_future.state
            return task_state, flow_state

        task_state, flow_state = parent_flow()
        flow_tracking_task_run = await prefect_client.read_task_run(
            flow_state.state_details.task_run_id
        )

        assert flow_tracking_task_run.task_inputs == dict(
            x=[TaskRunResult(id=task_state.state_details.task_run_id)],
        )

    async def test_subflow_with_one_upstream_task_state(self, prefect_client):
        @task
        def child_task(x):
            return x

        @flow
        def child_flow(x):
            return x

        @flow
        def parent_flow():
            task_state = child_task(257, return_state=True)
            flow_state = child_flow(x=task_state, return_state=True)
            return task_state, flow_state

        task_state, flow_state = parent_flow()
        flow_tracking_task_run = await prefect_client.read_task_run(
            flow_state.state_details.task_run_id
        )

        assert flow_tracking_task_run.task_inputs == dict(
            x=[TaskRunResult(id=task_state.state_details.task_run_id)],
        )

    async def test_subflow_with_one_upstream_task_result(self, prefect_client):
        @task
        def child_task(x):
            return x

        @flow
        def child_flow(x):
            return x

        @flow
        def parent_flow():
            task_state = child_task(257, return_state=True)
            task_result = task_state.result()
            flow_state = child_flow(x=task_result, return_state=True)
            return task_state, flow_state

        task_state, flow_state = parent_flow()
        flow_tracking_task_run = await prefect_client.read_task_run(
            flow_state.state_details.task_run_id
        )

        assert flow_tracking_task_run.task_inputs == dict(
            x=[TaskRunResult(id=task_state.state_details.task_run_id)],
        )

    async def test_subflow_with_one_upstream_task_future_and_allow_failure(
        self, prefect_client
    ):
        @task
        def child_task():
            raise ValueError()

        @flow
        def child_flow(x):
            return x

        @flow
        def parent_flow():
            future = child_task.submit()
            flow_state = child_flow(x=allow_failure(future), return_state=True)
            future.wait()
            return quote((future.state, flow_state))

        task_state, flow_state = parent_flow().unquote()
        assert isinstance(await flow_state.result(), ValueError)
        flow_tracking_task_run = await prefect_client.read_task_run(
            flow_state.state_details.task_run_id
        )

        assert task_state.is_failed()
        assert flow_tracking_task_run.task_inputs == dict(
            x=[TaskRunResult(id=task_state.state_details.task_run_id)],
        )

    async def test_subflow_with_one_upstream_task_state_and_allow_failure(
        self, prefect_client
    ):
        @task
        def child_task():
            raise ValueError()

        @flow
        def child_flow(x):
            return x

        @flow
        def parent_flow():
            task_state = child_task(return_state=True)
            flow_state = child_flow(x=allow_failure(task_state), return_state=True)
            return quote((task_state, flow_state))

        task_state, flow_state = parent_flow().unquote()
        assert isinstance(await flow_state.result(), ValueError)
        flow_tracking_task_run = await prefect_client.read_task_run(
            flow_state.state_details.task_run_id
        )

        assert task_state.is_failed()
        assert flow_tracking_task_run.task_inputs == dict(
            x=[TaskRunResult(id=task_state.state_details.task_run_id)],
        )

    async def test_subflow_with_no_upstream_tasks(self, prefect_client):
        @flow
        def bar(x, y):
            return x + y

        @flow
        def foo():
            return bar(x=2, y=1, return_state=True)

        child_flow_state = await foo(return_state=True).result()
        flow_tracking_task_run = await prefect_client.read_task_run(
            child_flow_state.state_details.task_run_id
        )

        assert flow_tracking_task_run.task_inputs == dict(
            x=[],
            y=[],
        )

    async def test_subflow_with_upstream_task_passes_validation(self, prefect_client):
        """
        Regression test for https://github.com/PrefectHQ/prefect/issues/14036
        """

        @task
        def child_task(x: int):
            return x

        @flow
        def child_flow(x: int):
            return x

        @flow
        def parent_flow():
            task_state = child_task(257, return_state=True)
            flow_state = child_flow(x=task_state, return_state=True)
            return task_state, flow_state

        task_state, flow_state = parent_flow()
        assert flow_state.is_completed()

        flow_tracking_task_run = await prefect_client.read_task_run(
            flow_state.state_details.task_run_id
        )

        assert flow_tracking_task_run.task_inputs == dict(
            x=[TaskRunResult(id=task_state.state_details.task_run_id)],
        )


# We flush the APILogHandler in a non-blocking manner, so we need to wait for the logs to be
# written before we can read them to avoid flakiness.
async def _wait_for_logs(
    prefect_client: PrefectClient,
    expected_num_logs: Optional[int] = None,
    timeout: int = 10,
    flow_run_ids: list[uuid.UUID] | None = None,
):
    # Filter by flow run so logs persisted by earlier tests sharing the database
    # don't satisfy `expected_num_logs` before this test's logs are flushed.
    log_filter = (
        LogFilter(flow_run_id=LogFilterFlowRunId(any_=flow_run_ids))
        if flow_run_ids
        else None
    )
    logs = []
    start_time = time.time()
    while True:
        logs = await prefect_client.read_logs(log_filter=log_filter)
        if logs:
            if expected_num_logs is None:
                break
            else:
                if len(logs) >= expected_num_logs:
                    break
        if time.time() - start_time > timeout:
            raise TimeoutError("Timed out in _wait_for_logs()")
        await asyncio.sleep(1)
    return logs


@pytest.mark.enable_api_log_handler
class TestFlowRunLogs:
    async def test_user_logs_are_sent_to_orion(self, prefect_client):
        @flow
        def my_flow():
            logger = get_run_logger()
            logger.info("Hello world!")

        state = my_flow(return_state=True)
        logs = await _wait_for_logs(
            prefect_client,
            expected_num_logs=3,
            flow_run_ids=[state.state_details.flow_run_id],
        )
        assert "Hello world!" in {log.message for log in logs}

    async def test_repeated_flow_calls_send_logs_to_orion(self, prefect_client):
        @flow
        async def my_flow(i):
            logger = get_run_logger()
            logger.info(f"Hello {i}")

        state_1 = await my_flow(1, return_state=True)
        state_2 = await my_flow(2, return_state=True)

        logs = await _wait_for_logs(
            prefect_client,
            expected_num_logs=6,
            flow_run_ids=[
                state_1.state_details.flow_run_id,
                state_2.state_details.flow_run_id,
            ],
        )
        assert {"Hello 1", "Hello 2"}.issubset({log.message for log in logs})

    @pytest.mark.clear_db
    async def test_exception_info_is_included_in_log(self, prefect_client):
        @flow
        def my_flow():
            logger = get_run_logger()
            try:
                x + y  # noqa: F821
            except Exception:
                logger.error("There was an issue", exc_info=True)

        my_flow()
        await _wait_for_logs(prefect_client, expected_num_logs=3)

        logs = await prefect_client.read_logs()
        error_logs = "\n".join([log.message for log in logs if log.level == 40])
        assert "Traceback" in error_logs
        assert "NameError" in error_logs, "Should reference the exception type"
        assert "x + y" in error_logs, "Should reference the line of code"

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    @pytest.mark.xfail(reason="Weird state sharing between new and old engine tests")
    async def test_raised_exceptions_include_tracebacks(self, prefect_client):
        @flow
        def my_flow():
            raise ValueError("Hello!")

        with pytest.raises(ValueError):
            my_flow()

        logs = await prefect_client.read_logs()
        assert logs

        error_logs = "\n".join(
            [
                log.message
                for log in logs
                if log.level == 40 and "Encountered exception" in log.message
            ]
        )
        assert "Traceback" in error_logs
        assert "ValueError: Hello!" in error_logs, "References the exception"

    @pytest.mark.clear_db
    async def test_opt_out_logs_are_not_sent_to_api(self, prefect_client):
        @flow
        def my_flow():
            logger = get_run_logger()
            logger.info(
                "Hello world!",
                extra={"send_to_api": False},
            )

        my_flow()

        logs = await prefect_client.read_logs()
        assert "Hello world!" not in {log.message for log in logs}

    @pytest.mark.xfail(reason="Weird state sharing between new and old engine tests")
    async def test_logs_are_given_correct_id(self, prefect_client):
        @flow
        def my_flow():
            logger = get_run_logger()
            logger.info("Hello world!")

        state = my_flow(return_state=True)
        flow_run_id = state.state_details.flow_run_id

        logs = await prefect_client.read_logs()
        assert all([log.flow_run_id == flow_run_id for log in logs])
        assert all([log.task_run_id is None for log in logs])


@pytest.mark.enable_api_log_handler
class TestSubflowRunLogs:
    @pytest.mark.clear_db
    async def test_subflow_logs_are_written_correctly(self, prefect_client):
        @flow
        def my_subflow():
            logger = get_run_logger()
            logger.info("Hello smaller world!")

        @flow
        def my_flow():
            logger = get_run_logger()
            logger.info("Hello world!")
            return my_subflow(return_state=True)

        state = my_flow(return_state=True)
        flow_run_id = state.state_details.flow_run_id
        subflow_run_id = (await state.result()).state_details.flow_run_id

        await _wait_for_logs(prefect_client, expected_num_logs=6)

        logs = await prefect_client.read_logs()
        log_messages = [log.message for log in logs]
        assert all([log.task_run_id is None for log in logs])
        assert "Hello world!" in log_messages, "Parent log message is present"
        assert logs[log_messages.index("Hello world!")].flow_run_id == flow_run_id, (
            "Parent log message has correct id"
        )
        assert "Hello smaller world!" in log_messages, "Child log message is present"
        assert (
            logs[log_messages.index("Hello smaller world!")].flow_run_id
            == subflow_run_id
        ), "Child log message has correct id"

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    @pytest.mark.xfail(reason="Weird state sharing between new and old engine tests")
    async def test_subflow_logs_are_written_correctly_with_tasks(self, prefect_client):
        @task
        def a_log_task():
            logger = get_run_logger()
            logger.info("Task log")

        @flow
        def my_subflow():
            a_log_task()
            logger = get_run_logger()
            logger.info("Hello smaller world!")

        @flow
        def my_flow():
            logger = get_run_logger()
            logger.info("Hello world!")
            return my_subflow(return_state=True)

        subflow_state = my_flow()
        subflow_run_id = subflow_state.state_details.flow_run_id

        logs = await prefect_client.read_logs()
        log_messages = [log.message for log in logs]
        task_run_logs = [log for log in logs if log.task_run_id is not None]
        assert all([log.flow_run_id == subflow_run_id for log in task_run_logs])
        assert "Hello smaller world!" in log_messages
        assert (
            logs[log_messages.index("Hello smaller world!")].flow_run_id
            == subflow_run_id
        )


class TestFlowRetries:
    def test_flow_retry_with_error_in_flow(self):
        run_count = 0

        @flow(retries=1, persist_result=True)
        def foo():
            nonlocal run_count
            run_count += 1
            if run_count == 1:
                raise ValueError()
            return "hello"

        assert foo() == "hello"
        assert run_count == 2

    def test_flow_retry_with_returned_failed_state(self):
        run_count = 0

        @flow(retries=1)
        def foo():
            nonlocal run_count
            run_count += 1
            return [Failed(message="boom")]

        state = foo(return_state=True)
        assert state.is_failed()
        assert run_count == 2

    async def test_async_flow_retry_with_returned_failed_state(self):
        run_count = 0

        @flow(retries=1)
        async def foo():
            nonlocal run_count
            run_count += 1
            return Failed(message="boom")

        state = await foo(return_state=True)
        assert state.is_failed()
        assert run_count == 2

    @pytest.mark.parametrize("returned_state", [Scheduled, AwaitingRetry])
    @pytest.mark.parametrize("retries", [0, 1])
    def test_flow_returning_scheduled_state_is_not_retried(
        self, returned_state, retries
    ):
        run_count = 0

        @flow(retries=retries)
        def foo():
            nonlocal run_count
            run_count += 1
            return returned_state()

        state = foo(return_state=True)
        assert state.is_scheduled()
        assert run_count == 1

    @pytest.mark.parametrize("returned_state", [Scheduled, AwaitingRetry])
    @pytest.mark.parametrize("retries", [0, 1])
    async def test_async_flow_returning_scheduled_state_is_not_retried(
        self, returned_state, retries
    ):
        run_count = 0

        @flow(retries=retries)
        async def foo():
            nonlocal run_count
            run_count += 1
            return returned_state()

        state = await foo(return_state=True)
        assert state.is_scheduled()
        assert run_count == 1

    def test_flow_retry_with_returned_failed_state_then_success(self):
        run_count = 0

        @flow(retries=1)
        def foo():
            nonlocal run_count
            run_count += 1
            if run_count == 1:
                return Failed(message="boom")
            return "hello"

        assert foo() == "hello"
        assert run_count == 2

    async def test_async_flow_retry_with_returned_failed_state_then_success(self):
        run_count = 0

        @flow(retries=1)
        async def foo():
            nonlocal run_count
            run_count += 1
            if run_count == 1:
                return Failed(message="boom")
            return "hello"

        assert await foo() == "hello"
        assert run_count == 2

    def test_flow_retry_with_returned_failed_state_then_error(self):
        run_count = 0

        @flow(retries=1)
        def foo():
            nonlocal run_count
            run_count += 1
            if run_count == 1:
                return Failed(message="boom")
            raise ValueError("second attempt")

        with pytest.raises(ValueError, match="second attempt"):
            foo()
        assert run_count == 2

    def test_flow_retry_with_returned_failed_task_future(self):
        flow_run_count = 0
        task_run_count = 0

        @task
        def my_task():
            nonlocal task_run_count
            task_run_count += 1
            if flow_run_count == 1:
                raise ValueError()
            return "hello"

        @flow(retries=1)
        def foo():
            nonlocal flow_run_count
            flow_run_count += 1
            return my_task.submit()

        state = foo(return_state=True)
        assert state.is_completed()
        assert flow_run_count == 2
        assert task_run_count == 2

    async def test_flow_retry_with_error_in_flow_and_successful_task(self):
        task_run_count = 0
        flow_run_count = 0

        @task(persist_result=True)
        def my_task():
            nonlocal task_run_count
            task_run_count += 1
            return "hello"

        @flow(retries=1, persist_result=True)
        def foo():
            nonlocal flow_run_count
            flow_run_count += 1

            state = my_task(return_state=True)

            if flow_run_count == 1:
                raise ValueError()

            return state.result()

        assert foo() == "hello"
        assert flow_run_count == 2
        assert task_run_count == 1

    def test_flow_retry_with_no_error_in_flow_and_one_failed_task(self):
        task_run_count = 0
        flow_run_count = 0

        @task
        def my_task():
            nonlocal task_run_count
            task_run_count += 1

            # Fail on the first flow run but not the retry
            if flow_run_count == 1:
                raise ValueError()

            return "hello"

        @flow(retries=1)
        def foo():
            nonlocal flow_run_count
            flow_run_count += 1
            return my_task()

        assert foo() == "hello"
        assert flow_run_count == 2
        assert task_run_count == 2, "Task should be reset and run again"

    def test_flow_retry_with_error_in_flow_and_one_failed_task(self):
        task_run_count = 0
        flow_run_count = 0

        @task
        def my_task():
            nonlocal task_run_count
            task_run_count += 1

            # Fail on the first flow run but not the retry
            if flow_run_count == 1:
                raise ValueError()

            return "hello"

        @flow(retries=1)
        def my_flow():
            nonlocal flow_run_count
            flow_run_count += 1

            fut = my_task()

            # It is important that the flow run fails after the task run is created
            if flow_run_count == 1:
                raise ValueError()

            return fut

        assert my_flow() == "hello"
        assert flow_run_count == 2
        assert task_run_count == 2, "Task should be reset and run again"

    @pytest.mark.xfail
    async def test_flow_retry_with_branched_tasks(self, prefect_client):
        flow_run_count = 0

        @task
        def identity(value):
            return value

        @flow(retries=1)
        def my_flow():
            nonlocal flow_run_count
            flow_run_count += 1

            # Raise on the first run but use 'foo'
            if flow_run_count == 1:
                identity("foo")
                raise ValueError()
            else:
                # On the second run, switch to 'bar'
                result = identity("bar")

            return result

        my_flow()

        assert flow_run_count == 2

        # The state is pulled from the API and needs to be decoded
        document = await (await my_flow().result()).result()
        result = await prefect_client.retrieve_data(document)

        assert result == "bar"
        # AssertionError: assert 'foo' == 'bar'
        # Wait, what? Because tasks are identified by dynamic key which is a simple
        # increment each time the task is called, if there branching is different
        # after a flow run retry, the stale value will be pulled from the cache.

    async def test_flow_retry_with_no_error_in_flow_and_one_failed_child_flow(
        self, prefect_client: PrefectClient
    ):
        child_run_count = 0
        flow_run_count = 0

        @flow
        def child_flow():
            nonlocal child_run_count
            child_run_count += 1

            # Fail on the first flow run but not the retry
            if flow_run_count == 1:
                raise ValueError()

            return "hello"

        @flow(retries=1)
        def parent_flow():
            nonlocal flow_run_count
            flow_run_count += 1
            return child_flow()

        state = parent_flow(return_state=True)
        assert await state.result() == "hello"
        assert flow_run_count == 2
        assert child_run_count == 2, "Child flow should be reset and run again"

        # Ensure that the tracking task run for the subflow is reset and tracked
        task_runs = await prefect_client.read_task_runs(
            flow_run_filter=FlowRunFilter(
                id={"any_": [state.state_details.flow_run_id]}
            )
        )
        state_types = {task_run.state_type for task_run in task_runs}
        assert state_types == {StateType.COMPLETED}

        # There should only be the child flow run's task
        assert len(task_runs) == 1

    async def test_flow_retry_with_error_in_flow_and_one_successful_child_flow(self):
        child_run_count = 0
        flow_run_count = 0

        @flow(persist_result=True)
        def child_flow():
            nonlocal child_run_count
            child_run_count += 1
            return "hello"

        @flow(retries=1, persist_result=True)
        def parent_flow():
            nonlocal flow_run_count
            flow_run_count += 1
            child_result = child_flow()

            # Fail on the first flow run but not the retry
            if flow_run_count == 1:
                raise ValueError()

            return child_result

        assert parent_flow() == "hello"
        assert flow_run_count == 2
        assert child_run_count == 1, "Child flow should not run again"

    async def test_flow_retry_with_error_in_flow_and_one_failed_child_flow(
        self, prefect_client: PrefectClient
    ):
        child_flow_run_count = 0
        flow_run_count = 0

        @flow
        def child_flow_with_failure():
            nonlocal child_flow_run_count
            child_flow_run_count += 1

            # Fail on the first flow run but not the retry
            if flow_run_count == 1:
                raise ValueError()

            return "hello"

        @flow(retries=1)
        def parent_flow_with_failure():
            nonlocal flow_run_count
            flow_run_count += 1

            state = child_flow_with_failure(return_state=True)

            # It is important that the flow run fails after the child flow run is created
            if flow_run_count == 1:
                raise ValueError()

            return state

        parent_state = parent_flow_with_failure(return_state=True)
        child_state = await parent_state.result()
        assert await child_state.result() == "hello"
        assert flow_run_count == 2
        assert child_flow_run_count == 2, "Child flow should run again"

        child_flow_run = await prefect_client.read_flow_run(
            child_state.state_details.flow_run_id
        )
        child_flow_runs = await prefect_client.read_flow_runs(
            flow_filter=FlowFilter(id={"any_": [child_flow_run.flow_id]}),
            sort=FlowRunSort.EXPECTED_START_TIME_ASC,
        )

        assert len(child_flow_runs) == 2

        # The original flow run has its failed state preserved
        assert child_flow_runs[0].state.is_failed()

        # The final flow run is the one returned by the parent flow
        assert child_flow_runs[-1] == child_flow_run

    async def test_flow_retry_with_failed_child_flow_with_failed_task(self):
        child_task_run_count = 0
        child_flow_run_count = 0
        flow_run_count = 0

        @task
        def child_task():
            nonlocal child_task_run_count
            child_task_run_count += 1

            # Fail on the first task run but not the retry
            if child_task_run_count == 1:
                raise ValueError()

            return "hello"

        @flow
        def child_flow():
            nonlocal child_flow_run_count
            child_flow_run_count += 1
            return child_task()

        @flow(retries=1)
        def parent_flow():
            nonlocal flow_run_count
            flow_run_count += 1

            state = child_flow()

            return state

        assert parent_flow() == "hello"
        assert flow_run_count == 2
        assert child_flow_run_count == 2, "Child flow should run again"
        assert child_task_run_count == 2, "Child tasks should run again with child flow"

    def test_flow_retry_with_error_in_flow_and_one_failed_task_with_retries(self):
        task_run_retry_count = 0
        task_run_count = 0
        flow_run_count = 0

        @task(retries=1)
        def my_task():
            nonlocal task_run_count, task_run_retry_count
            task_run_count += 1
            task_run_retry_count += 1

            # Always fail on the first flow run
            if flow_run_count == 1:
                raise ValueError("Fail on first flow run")

            # Only fail the first time this task is called within a given flow run
            # This ensures that we will always retry this task so we can ensure
            # retry logic is preserved
            if task_run_retry_count == 1:
                raise ValueError("Fail on first task run")

            return "hello"

        @flow(retries=1)
        def foo():
            nonlocal flow_run_count, task_run_retry_count
            task_run_retry_count = 0
            flow_run_count += 1

            fut = my_task()

            # It is important that the flow run fails after the task run is created
            if flow_run_count == 1:
                raise ValueError()

            return fut

        assert foo() == "hello"
        assert flow_run_count == 2
        assert task_run_count == 4, "Task should use all of its retries every time"

    def test_flow_retry_with_error_in_flow_and_one_failed_task_with_retries_cannot_exceed_retries(
        self,
    ):
        task_run_count = 0
        flow_run_count = 0

        @task(retries=2)
        def my_task():
            nonlocal task_run_count
            task_run_count += 1
            raise ValueError("This task always fails")

        @flow(retries=1)
        def my_flow():
            nonlocal flow_run_count
            flow_run_count += 1

            fut = my_task()

            # It is important that the flow run fails after the task run is created
            if flow_run_count == 1:
                raise ValueError()

            return fut

        with pytest.raises(ValueError, match="This task always fails"):
            my_flow().result().result()

        assert flow_run_count == 2
        assert task_run_count == 6, "Task should use all of its retries every time"

    async def test_flow_with_failed_child_flow_with_retries(self):
        child_flow_run_count = 0
        flow_run_count = 0

        @flow(retries=1)
        def child_flow():
            nonlocal child_flow_run_count
            child_flow_run_count += 1

            # Fail on first try.
            if child_flow_run_count == 1:
                raise ValueError()

            return "hello"

        @flow
        def parent_flow():
            nonlocal flow_run_count
            flow_run_count += 1

            state = child_flow()

            return state

        assert parent_flow() == "hello"
        assert flow_run_count == 1, "Parent flow should only run once"
        assert child_flow_run_count == 2, "Child flow should run again"

    async def test_parent_flow_retries_failed_child_flow_with_retries(self):
        child_flow_retry_count = 0
        child_flow_run_count = 0
        flow_run_count = 0

        @flow(retries=1)
        def child_flow():
            nonlocal child_flow_run_count, child_flow_retry_count
            child_flow_run_count += 1
            child_flow_retry_count += 1

            # Fail during first parent flow run, but not on parent retry.
            if flow_run_count == 1:
                raise ValueError()

            # Fail on first try after parent retry.
            if child_flow_retry_count == 1:
                raise ValueError()

            return "hello"

        @flow(retries=1)
        def parent_flow():
            nonlocal flow_run_count, child_flow_retry_count
            child_flow_retry_count = 0
            flow_run_count += 1

            state = child_flow()

            return state

        assert parent_flow() == "hello"
        assert flow_run_count == 2, "Parent flow should exhaust retries"
        assert child_flow_run_count == 4, (
            "Child flow should run 2 times for each parent run"
        )

    def test_global_retry_config(self):
        with temporary_settings(updates={PREFECT_FLOW_DEFAULT_RETRIES: "1"}):
            run_count = 0

            @flow()
            def foo():
                nonlocal run_count
                run_count += 1
                if run_count == 1:
                    raise ValueError()
                return "hello"

            assert foo() == "hello"
            assert run_count == 2


class TestLoadFlowFromEntrypoint:
    @pytest.mark.parametrize(
        "source_code, entrypoint_getter",
        [
            # Simple flow function using relative path
            (
                """
                from prefect import flow

                @flow
                def dog():
                    return "woof!"
                """,
                lambda fpath: f"{fpath}:dog",
            ),
            # Simple flow function using absolute path
            (
                """
                from prefect import flow

                @flow
                def dog():
                    return "woof!"
                """,
                lambda fpath: f"{str(fpath.resolve())}:dog",
            ),
            # Staticmethod using relative path
            (
                """
                from prefect import flow

                class Dog:
                    @flow
                    @staticmethod
                    def dog():
                        return "woof!"
                """,
                lambda fpath: f"{fpath}:Dog.dog",
            ),
            # Staticmethod using absolute path
            (
                """
                from prefect import flow

                class Dog:
                    @flow
                    @staticmethod
                    def dog():
                        return "woof!"
                """,
                lambda fpath: f"{str(fpath.resolve())}:Dog.dog",
            ),
            # Classmethod using relative path
            (
                """
                from prefect import flow

                class Dog:
                    @flow
                    @classmethod
                    def dog(cls):
                        return "woof!"
                """,
                lambda fpath: f"{fpath}:Dog.dog",
            ),
            # Classmethod using absolute path
            (
                """
                from prefect import flow

                class Dog:
                    @flow
                    @classmethod
                    def dog(cls):
                        return "woof!"
                """,
                lambda fpath: f"{str(fpath.resolve())}:Dog.dog",
            ),
        ],
    )
    def test_load_flow_from_entrypoint_variants(
        self, tmp_path: Path, source_code: str, entrypoint_getter: str
    ):
        fpath = tmp_path / "f.py"
        fpath.write_text(dedent(source_code))

        entrypoint = entrypoint_getter(fpath)

        flow = load_flow_from_entrypoint(entrypoint)
        assert flow() == "woof!"

    def test_load_flow_from_entrypoint_with_module_path(self, monkeypatch):
        @flow
        def pretend_flow():
            pass

        import_object_mock = MagicMock(return_value=pretend_flow)
        monkeypatch.setattr(
            "prefect.flows.import_object",
            import_object_mock,
        )
        result = load_flow_from_entrypoint("my.module.pretend_flow")

        assert result == pretend_flow
        import_object_mock.assert_called_with("my.module.pretend_flow")

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename",
        [
            (
                """
                from not_a_module import not_a_function
                from prefect import flow

                @flow(description="Says woof!")
                def dog():
                    return "woof!"
                """,
                "dog",
            ),
            (
                """
                from not_a_module import not_a_function
                from prefect import flow

                class Dog:
                    @flow(description="Says woof!")
                    @staticmethod
                    def dog():
                        return "woof!"
                """,
                "Dog.dog",
            ),
            (
                """
                from not_a_module import not_a_function
                from prefect import flow

                class Dog:
                    @flow(description="Says woof!")
                    @classmethod
                    def dog(cls):
                        return "woof!"
                """,
                "Dog.dog",
            ),
        ],
    )
    def test_load_flow_from_entrypoint_with_and_without_use_placeholder_flow(
        self, tmp_path: Path, source_code: str, entrypoint_without_filename: str
    ):
        fpath = tmp_path / "f.py"
        fpath.write_text(dedent(source_code))

        # Test with use_placeholder_flow=True (default behavior)
        flow = load_flow_from_entrypoint(f"{fpath}:{entrypoint_without_filename}")

        # Since `not_a_module` isn't a real module, loading the flow as python
        # should fail, and `load_flow_from_entrypoint` should fallback to
        # returning a placeholder flow with the correct name, description, etc.
        assert isinstance(flow, Flow)
        assert flow.name == "dog"
        assert flow.description == "Says woof!"

        # Should still be callable
        assert flow() == "woof!"

        # Test with use_placeholder_flow=False
        with pytest.raises(ScriptError):
            load_flow_from_entrypoint(
                f"{fpath}:{entrypoint_without_filename}", use_placeholder_flow=False
            )

    @pytest.mark.parametrize(
        "source_code",
        [
            pytest.param(
                """
                import not_a_module
                from prefect import flow

                @flow
                def etl():
                    pass

                etl_daily = etl.with_options(name="etl-daily")
                """,
                id="with_options",
            ),
            pytest.param(
                """
                import not_a_module
                from prefect import flow

                def run_etl():
                    pass

                etl_daily = flow(name="etl-daily")(run_etl)
                """,
                id="decorator-call",
            ),
            pytest.param(
                """
                import not_a_module
                from prefect import Flow, flow

                @flow
                def etl():
                    pass

                etl_daily: Flow = etl.with_options(name="etl-daily")
                """,
                id="annotated-assignment",
            ),
            pytest.param(
                """
                import not_a_module
                from prefect import flow as etl_daily
                """,
                id="re-export",
            ),
        ],
    )
    def test_load_flow_from_entrypoint_raises_script_error_for_non_def_entrypoint(
        self, tmp_path: Path, source_code: str
    ):
        fpath = tmp_path / "f.py"
        fpath.write_text(dedent(source_code))

        with pytest.raises(ScriptError) as exc_info:
            load_flow_from_entrypoint(f"{fpath}:etl_daily")

        assert isinstance(exc_info.value.user_exc, ModuleNotFoundError)

    def test_load_flow_from_entrypoint_raises_script_error_for_import_time_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delenv("PREFECT_TEST_UNSET_ENV_VAR", raising=False)
        fpath = tmp_path / "f.py"
        fpath.write_text(
            dedent(
                """
                import os
                from prefect import flow

                SECRET = os.environ["PREFECT_TEST_UNSET_ENV_VAR"]

                @flow
                def etl():
                    pass

                etl_daily = etl.with_options(name="etl-daily")
                """
            )
        )

        with pytest.raises(ScriptError) as exc_info:
            load_flow_from_entrypoint(f"{fpath}:etl_daily")

        assert isinstance(exc_info.value.user_exc, KeyError)

    @pytest.mark.skip(reason="Fails with new engine, passed on old engine")
    async def test_handling_script_with_unprotected_call_in_flow_script(
        self, tmp_path, caplog, prefect_client
    ):
        flow_code_with_call = """
        from prefect import flow
        from prefect.logging import get_run_logger

        @flow
        def dog():
            get_run_logger().warning("meow!")
            return "woof!"

        dog()
        """
        fpath = tmp_path / "f.py"
        fpath.write_text(dedent(flow_code_with_call))
        with caplog.at_level("WARNING"):
            flow = load_flow_from_entrypoint(f"{fpath}:dog")

            # Make sure that warning is raised
            assert (
                "Script loading is in progress, flow 'dog' will not be executed. "
                "Consider updating the script to only call the flow" in caplog.text
            )

        flow_runs = await prefect_client.read_flows()
        assert len(flow_runs) == 0

        # Make sure that flow runs when called
        res = flow()
        assert res == "woof!"
        flow_runs = await prefect_client.read_flows()
        assert len(flow_runs) == 1


class TestLoadFunctionAndConvertToFlow:
    def test_func_is_a_flow(self, tmp_path):
        flow_code = """
        from prefect import flow

        @flow
        def dog():
            return "woof!"
        """
        fpath = tmp_path / "f.py"
        fpath.write_text(dedent(flow_code))

        flow = load_function_and_convert_to_flow(f"{fpath}:dog")
        assert flow.fn() == "woof!"
        assert isinstance(flow, Flow)
        assert flow.name == "dog"

    def test_func_is_not_a_flow(self, tmp_path):
        flow_code = """
        def dog():
            return "woof!"
        """
        fpath = tmp_path / "f.py"
        fpath.write_text(dedent(flow_code))

        flow = load_function_and_convert_to_flow(f"{fpath}:dog")
        assert isinstance(flow, Flow)
        assert flow.name == "dog"
        assert flow.log_prints is True
        assert flow.fn() == "woof!"

    def test_func_not_found(self, tmp_path):
        flow_code = ""
        fpath = tmp_path / "f.py"
        fpath.write_text(dedent(flow_code))

        with pytest.raises(
            RuntimeError, match=f"Function with name 'dog' not found in '{fpath}'."
        ):
            load_function_and_convert_to_flow(f"{fpath}:dog")


class TestFlowRunName:
    async def test_invalid_runtime_run_name(self):
        class InvalidFlowRunNameArg:
            def format(*args, **kwargs):
                pass

        @flow
        def my_flow():
            pass

        my_flow.flow_run_name = InvalidFlowRunNameArg()

        with pytest.raises(
            TypeError,
            match=(
                "Expected string or callable for 'flow_run_name'; got"
                " InvalidFlowRunNameArg instead."
            ),
        ):
            my_flow()

    async def test_sets_run_name_when_provided(self, prefect_client):
        @flow(flow_run_name="hi")
        def flow_with_name(foo: str = "bar", bar: int = 1):
            pass

        state = flow_with_name(return_state=True)

        assert state.type == StateType.COMPLETED
        flow_run = await prefect_client.read_flow_run(state.state_details.flow_run_id)
        assert flow_run.name == "hi"

    async def test_sets_run_name_with_params_including_defaults(self, prefect_client):
        @flow(flow_run_name="hi-{foo}-{bar}")
        def flow_with_name(foo: str = "one", bar: str = "1"):
            pass

        state = flow_with_name(bar="two", return_state=True)

        assert state.type == StateType.COMPLETED
        flow_run = await prefect_client.read_flow_run(state.state_details.flow_run_id)
        assert flow_run.name == "hi-one-two"

    async def test_sets_run_name_with_function(self, prefect_client):
        def generate_flow_run_name():
            return "hi"

        @flow(flow_run_name=generate_flow_run_name)
        def flow_with_name(foo: str = "one", bar: str = "1"):
            pass

        state = flow_with_name(bar="two", return_state=True)

        assert state.type == StateType.COMPLETED
        flow_run = await prefect_client.read_flow_run(state.state_details.flow_run_id)
        assert flow_run.name == "hi"

    async def test_sets_run_name_with_function_using_runtime_context(
        self, prefect_client
    ):
        def generate_flow_run_name():
            params = flow_run_ctx.parameters
            tokens = ["hi"]
            print(f"got the parameters {params!r}")
            if "foo" in params:
                tokens.append(str(params["foo"]))

            if "bar" in params:
                tokens.append(str(params["bar"]))

            return "-".join(tokens)

        @flow(flow_run_name=generate_flow_run_name)
        def flow_with_name(foo: str = "one", bar: str = "1"):
            pass

        state = flow_with_name(bar="two", return_state=True)

        assert state.type == StateType.COMPLETED
        flow_run = await prefect_client.read_flow_run(state.state_details.flow_run_id)
        assert flow_run.name == "hi-one-two"

    async def test_sets_run_name_with_function_not_returning_string(
        self, prefect_client
    ):
        def generate_flow_run_name():
            pass

        @flow(flow_run_name=generate_flow_run_name)
        def flow_with_name(foo: str = "one", bar: str = "1"):
            pass

        with pytest.raises(
            TypeError,
            match=(
                r"Callable <function"
                r" TestFlowRunName.test_sets_run_name_with_function_not_returning_string.<locals>.generate_flow_run_name"
                r" at .*> for 'flow_run_name' returned type NoneType but a string is"
                r" required."
            ),
        ):
            flow_with_name(bar="two")

    async def test_sets_run_name_once(self):
        generate_flow_run_name = MagicMock(return_value="some-string")

        def flow_method():
            pass

        mocked_flow_method = create_autospec(
            flow_method, side_effect=RuntimeError("some-error")
        )
        decorated_flow = flow(flow_run_name=generate_flow_run_name, retries=3)(
            mocked_flow_method
        )

        state = decorated_flow(return_state=True)

        assert state.type == StateType.FAILED
        assert mocked_flow_method.call_count == 4
        assert generate_flow_run_name.call_count == 1

    async def test_sets_run_name_once_per_call(self):
        generate_flow_run_name = MagicMock(return_value="some-string")

        def flow_method():
            pass

        mocked_flow_method = create_autospec(flow_method, return_value="hello")
        decorated_flow = flow(flow_run_name=generate_flow_run_name)(mocked_flow_method)

        state1 = decorated_flow(return_state=True)

        assert state1.type == StateType.COMPLETED
        assert mocked_flow_method.call_count == 1
        assert generate_flow_run_name.call_count == 1

        state2 = decorated_flow(return_state=True)

        assert state2.type == StateType.COMPLETED
        assert mocked_flow_method.call_count == 2
        assert generate_flow_run_name.call_count == 2

    async def test_both_engines_logs_custom_flow_run_name(
        self, caplog: pytest.LogCaptureFixture
    ):
        @flow(flow_run_name="very-bespoke-name")
        def test():
            pass

        test()

        assert "Beginning flow run 'very-bespoke-name'" in caplog.text

        @flow(flow_run_name="very-bespoke-async-name")
        async def test_async():
            pass

        await test_async()

        assert "Beginning flow run 'very-bespoke-async-name'" in caplog.text


def create_hook(mock_obj):
    def my_hook(flow, flow_run, state):
        mock_obj()

    return my_hook


def create_async_hook(mock_obj):
    async def my_hook(flow, flow_run, state):
        mock_obj()

    return my_hook


class TestFlowHooksContext:
    @pytest.mark.parametrize(
        "hook_type, fn_body, expected_exc",
        [
            ("on_completion", lambda: None, None),
            ("on_failure", lambda: 100 / 0, ZeroDivisionError),
            ("on_cancellation", lambda: Cancelling(), UnfinishedRun),
        ],
    )
    def test_hooks_are_called_within_flow_run_context(
        self, caplog, hook_type, fn_body, expected_exc
    ):
        def hook(flow, flow_run, state):
            ctx: FlowRunContext = get_run_context()  # type: ignore
            assert ctx is not None
            assert ctx.flow_run and ctx.flow_run == flow_run
            assert ctx.flow_run.state == state
            assert ctx.flow == flow

        @flow(**{hook_type: [hook]})  # type: ignore
        def foo_flow():
            return fn_body()

        with caplog.at_level("INFO"):
            if expected_exc:
                with pytest.raises(expected_exc):
                    foo_flow()
            else:
                foo_flow()

        assert "Hook 'hook' finished running successfully" in caplog.text


class TestFlowHooksWithKwargs:
    def test_hook_with_extra_default_arg(self):
        data = {}

        def hook(flow, flow_run, state, foo=42):
            data.update(name=hook.__name__, state=state, foo=foo)

        @flow(on_completion=[hook])
        def foo_flow():
            pass

        state = foo_flow(return_state=True)

        assert data == dict(name="hook", state=state, foo=42)

    def test_hook_with_bound_kwargs(self):
        data = {}

        def hook(flow, flow_run, state, **kwargs):
            data.update(name=hook.__name__, state=state, kwargs=kwargs)

        hook_with_kwargs = partial(hook, foo=42)

        @flow(on_completion=[hook_with_kwargs])
        def foo_flow():
            pass

        state = foo_flow(return_state=True)

        assert data == dict(name="hook", state=state, kwargs={"foo": 42})


def _hooks_by_signature(received: list[tuple[Any, Any, Any]]) -> dict[str, Any]:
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

    return {
        hook.__name__: hook
        for hook in (
            alternate_names,
            documented_run_name,
            keyword_only,
            reordered_names,
            async_keyword_only,
        )
    }


HOOK_SIGNATURES = [
    "alternate_names",
    "documented_run_name",
    "keyword_only",
    "reordered_names",
    "async_keyword_only",
]


class TestFlowHookSignatures:
    @pytest.mark.parametrize("signature", HOOK_SIGNATURES)
    def test_hook_receives_flow_flow_run_and_state(self, signature: str):
        received: list[tuple[Any, Any, Any]] = []

        @flow(on_completion=[_hooks_by_signature(received)[signature]])
        def foo_flow():
            pass

        state = foo_flow(return_state=True)

        assert len(received) == 1
        hook_flow, hook_flow_run, hook_state = received[0]
        assert hook_flow is foo_flow
        assert hook_flow_run.id == state.state_details.flow_run_id
        assert hook_state == state

    @pytest.mark.parametrize("signature", HOOK_SIGNATURES)
    async def test_hook_receives_flow_flow_run_and_state_in_async_flow(
        self, signature: str
    ):
        received: list[tuple[Any, Any, Any]] = []

        @flow(on_completion=[_hooks_by_signature(received)[signature]])
        async def foo_flow():
            pass

        state = await foo_flow(return_state=True)

        assert len(received) == 1
        hook_flow, hook_flow_run, hook_state = received[0]
        assert hook_flow is foo_flow
        assert hook_flow_run.id == state.state_details.flow_run_id
        assert hook_state == state

    def test_hook_that_raises_type_error_runs_once(self, caplog):
        calls: list[Any] = []

        def hook(flow, flow_run, state):
            calls.append(state)
            raise TypeError("raised inside the hook")

        @flow(on_completion=[hook])
        def foo_flow():
            pass

        foo_flow()

        assert len(calls) == 1
        assert "raised inside the hook" in caplog.text

    def test_hook_with_incompatible_signature_is_not_called(self, caplog):
        calls: list[Any] = []

        def hook(flow, flow_run):
            calls.append(flow_run)

        @flow(on_completion=[hook])
        def foo_flow():
            pass

        foo_flow()

        assert calls == []
        assert "must accept the flow, the flow run and the state" in caplog.text

    @pytest.mark.parametrize(
        "base",
        [FlowStateHook, FlowStateHook[..., None]],
        ids=["protocol", "parametrized-protocol"],
    )
    def test_flow_state_hook_subclass_receives_flow_flow_run_and_state(self, base: Any):
        received: list[tuple[Any, Any, Any]] = []

        class Hook(base):
            def __call__(self, flow, flow_run, state):
                received.append((flow, flow_run, state))

        hook = Hook()

        @flow
        def foo_flow():
            pass

        assert foo_flow.on_completion(hook) is hook

        state = foo_flow(return_state=True)

        assert len(received) == 1
        hook_flow, hook_flow_run, hook_state = received[0]
        assert hook_flow is foo_flow
        assert hook_flow_run.id == state.state_details.flow_run_id
        assert hook_state == state


class TestFlowHooksOnCompletion:
    def test_noniterable_hook_raises(self):
        def completion_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected iterable for 'on_completion'; got function instead. Please"
                " provide a list of hooks to 'on_completion':\n\n"
                "@flow(on_completion=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_completion=completion_hook)
            def flow1():
                pass

    def test_noncallable_hook_raises(self):
        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_completion'; got str instead. Please provide"
                " a list of hooks to 'on_completion':\n\n"
                "@flow(on_completion=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_completion=["test"])
            def flow1():
                pass

    def test_callable_noncallable_hook_raises(self):
        def completion_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_completion'; got str instead. Please provide"
                " a list of hooks to 'on_completion':\n\n"
                "@flow(on_completion=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_completion=[completion_hook, "test"])
            def flow2():
                pass

    def test_decorated_on_completion_hooks_run_on_completed(self):
        my_mock = MagicMock()

        @flow
        def my_flow():
            pass

        @my_flow.on_completion
        def completed1(flow, flow_run, state):
            my_mock("completed1")

        @my_flow.on_completion
        def completed2(flow, flow_run, state):
            my_mock("completed2")

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        assert my_mock.call_args_list == [call("completed1"), call("completed2")]

    def test_on_completion_hooks_run_on_completed(self):
        my_mock = MagicMock()

        def completed1(flow, flow_run, state):
            my_mock("completed1")

        def completed2(flow, flow_run, state):
            my_mock("completed2")

        @flow(on_completion=[completed1, completed2])
        def my_flow():
            pass

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        assert my_mock.call_args_list == [call("completed1"), call("completed2")]

    def test_on_completion_hooks_dont_run_on_failure(self):
        my_mock = MagicMock()

        def completed1(flow, flow_run, state):
            my_mock("completed1")

        def completed2(flow, flow_run, state):
            my_mock("completed2")

        @flow(on_completion=[completed1, completed2])
        def my_flow():
            raise Exception("oops")

        state = my_flow(return_state=True)
        assert state.type == StateType.FAILED
        my_mock.assert_not_called()

    def test_other_completion_hooks_run_if_a_hook_fails(self):
        my_mock = MagicMock()

        def completed1(flow, flow_run, state):
            my_mock("completed1")

        def exception_hook(flow, flow_run, state):
            raise Exception("oops")

        def completed2(flow, flow_run, state):
            my_mock("completed2")

        @flow(on_completion=[completed1, exception_hook, completed2])
        def my_flow():
            pass

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        assert my_mock.call_args_list == [call("completed1"), call("completed2")]

    @pytest.mark.parametrize(
        "hook1, hook2",
        [
            (create_hook, create_hook),
            (create_hook, create_async_hook),
            (create_async_hook, create_hook),
            (create_async_hook, create_async_hook),
        ],
    )
    def test_on_completion_hooks_work_with_sync_and_async(self, hook1, hook2):
        my_mock = MagicMock()
        hook1_with_mock = hook1(my_mock)
        hook2_with_mock = hook2(my_mock)

        @flow(on_completion=[hook1_with_mock, hook2_with_mock])
        def my_flow():
            pass

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        assert my_mock.call_args_list == [call(), call()]


class TestFlowHooksOnFailure:
    def test_noniterable_hook_raises(self):
        def failure_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected iterable for 'on_failure'; got function instead. Please"
                " provide a list of hooks to 'on_failure':\n\n"
                "@flow(on_failure=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_failure=failure_hook)
            def flow1():
                pass

    def test_noncallable_hook_raises(self):
        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_failure'; got str instead. Please provide a"
                " list of hooks to 'on_failure':\n\n"
                "@flow(on_failure=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_failure=["test"])
            def flow1():
                pass

    def test_callable_noncallable_hook_raises(self):
        def failure_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_failure'; got str instead. Please provide a"
                " list of hooks to 'on_failure':\n\n"
                "@flow(on_failure=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_failure=[failure_hook, "test"])
            def flow2():
                pass

    def test_decorated_on_failure_hooks_run_on_failure(self):
        my_mock = MagicMock()

        @flow
        def my_flow():
            raise Exception("oops")

        @my_flow.on_failure
        def failed1(flow, flow_run, state):
            my_mock("failed1")

        @my_flow.on_failure
        def failed2(flow, flow_run, state):
            my_mock("failed2")

        state = my_flow(return_state=True)
        assert state.type == StateType.FAILED
        assert my_mock.call_args_list == [call("failed1"), call("failed2")]

    def test_on_failure_hooks_run_on_failure(self):
        my_mock = MagicMock()

        def failed1(flow, flow_run, state):
            my_mock("failed1")

        def failed2(flow, flow_run, state):
            my_mock("failed2")

        @flow(on_failure=[failed1, failed2])
        def my_flow():
            raise Exception("oops")

        state = my_flow(return_state=True)
        assert state.type == StateType.FAILED
        assert my_mock.call_args_list == [call("failed1"), call("failed2")]

    def test_on_failure_hooks_dont_run_on_completed(self):
        my_mock = MagicMock()

        def failed1(flow, flow_run, state):
            my_mock("failed1")

        def failed2(flow, flow_run, state):
            my_mock("failed2")

        @flow(on_failure=[failed1, failed2])
        def my_flow():
            pass

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        my_mock.assert_not_called()

    def test_on_failure_hooks_dont_run_on_retries(self):
        my_mock = MagicMock()

        def failed1(flow, flow_run, state):
            my_mock("failed1")

        def failed2(flow, flow_run, state):
            my_mock("failed2")

        @flow(on_failure=[failed1, failed2], retries=3)
        def my_flow():
            raise SyntaxError("oops")

        state = my_flow(return_state=True)
        assert state.type == StateType.FAILED
        assert my_mock.call_count == 2
        assert [call.args[0] for call in my_mock.call_args_list] == [
            "failed1",
            "failed2",
        ]

    async def test_on_async_failure_hooks_dont_run_on_retries(self):
        my_mock = MagicMock()

        async def failed1(flow, flow_run, state):
            my_mock("failed1")

        async def failed2(flow, flow_run, state):
            my_mock("failed2")

        @flow(on_failure=[failed1, failed2], retries=3)
        async def my_flow():
            raise SyntaxError("oops")

        state = await my_flow(return_state=True)
        assert state.type == StateType.FAILED
        assert my_mock.call_count == 2
        assert [call.args[0] for call in my_mock.call_args_list] == [
            "failed1",
            "failed2",
        ]

    def test_other_failure_hooks_run_if_a_hook_fails(self):
        my_mock = MagicMock()

        def failed1(flow, flow_run, state):
            my_mock("failed1")

        def exception_hook(flow, flow_run, state):
            raise Exception("oops")

        def failed2(flow, flow_run, state):
            my_mock("failed2")

        @flow(on_failure=[failed1, exception_hook, failed2])
        def my_flow():
            raise Exception("oops")

        state = my_flow(return_state=True)
        assert state.type == StateType.FAILED
        assert my_mock.call_args_list == [call("failed1"), call("failed2")]

    @pytest.mark.parametrize(
        "hook1, hook2",
        [
            (create_hook, create_hook),
            (create_hook, create_async_hook),
            (create_async_hook, create_hook),
            (create_async_hook, create_async_hook),
        ],
    )
    def test_on_failure_hooks_work_with_sync_and_async(self, hook1, hook2):
        my_mock = MagicMock()
        hook1_with_mock = hook1(my_mock)
        hook2_with_mock = hook2(my_mock)

        @flow(on_failure=[hook1_with_mock, hook2_with_mock])
        def my_flow():
            raise Exception("oops")

        state = my_flow(return_state=True)
        assert state.type == StateType.FAILED
        assert my_mock.call_args_list == [call(), call()]

    def test_on_failure_hooks_run_on_bad_parameters(self):
        my_mock = MagicMock()

        def failure_hook(flow, flow_run, state):
            my_mock("failure_hook")

        @flow(on_failure=[failure_hook])
        def my_flow(x: int):
            pass

        state = my_flow(x="x", return_state=True)
        assert state.type == StateType.FAILED
        assert my_mock.call_args_list == [call("failure_hook")]


class TestFlowHooksOnCancellation:
    def test_noniterable_hook_raises(self):
        def cancellation_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected iterable for 'on_cancellation'; got function instead. Please"
                " provide a list of hooks to 'on_cancellation':\n\n"
                "@flow(on_cancellation=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_cancellation=cancellation_hook)
            def flow1():
                pass

    def test_noncallable_hook_raises(self):
        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_cancellation'; got str instead. Please"
                " provide a list of hooks to 'on_cancellation':\n\n"
                "@flow(on_cancellation=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_cancellation=["test"])
            def flow1():
                pass

    def test_callable_noncallable_hook_raises(self):
        def cancellation_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_cancellation'; got str instead. Please"
                " provide a list of hooks to 'on_cancellation':\n\n"
                "@flow(on_cancellation=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_cancellation=[cancellation_hook, "test"])
            def flow2():
                pass

    def test_decorated_on_cancellation_hooks_run_on_cancelled_state(self):
        my_mock = MagicMock()

        @flow
        def my_flow():
            return State(type=StateType.CANCELLING)

        @my_flow.on_cancellation
        def cancelled_hook1(flow, flow_run, state):
            my_mock("cancelled_hook1")

        @my_flow.on_cancellation
        def cancelled_hook2(flow, flow_run, state):
            my_mock("cancelled_hook2")

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call("cancelled_hook1"), call("cancelled_hook2")]

    def test_on_cancellation_hooks_run_on_cancelled_state(self):
        my_mock = MagicMock()

        def cancelled_hook1(flow, flow_run, state):
            my_mock("cancelled_hook1")

        def cancelled_hook2(flow, flow_run, state):
            my_mock("cancelled_hook2")

        @flow(on_cancellation=[cancelled_hook1, cancelled_hook2])
        def my_flow():
            return State(type=StateType.CANCELLING)

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call("cancelled_hook1"), call("cancelled_hook2")]

    def test_on_cancellation_hooks_are_ignored_if_terminal_state_completed(self):
        my_mock = MagicMock()

        def cancelled_hook1(flow, flow_run, state):
            my_mock("cancelled_hook1")

        def cancelled_hook2(flow, flow_run, state):
            my_mock("cancelled_hook2")

        @flow(on_cancellation=[cancelled_hook1, cancelled_hook2])
        def my_flow():
            return State(type=StateType.COMPLETED)

        my_flow(return_state=True)
        my_mock.assert_not_called()

    def test_on_cancellation_hooks_are_ignored_if_terminal_state_failed(self):
        my_mock = MagicMock()

        def cancelled_hook1(flow, flow_run, state):
            my_mock("cancelled_hook1")

        def cancelled_hook2(flow, flow_run, state):
            my_mock("cancelled_hook2")

        @flow(on_cancellation=[cancelled_hook1, cancelled_hook2])
        def my_flow():
            return State(type=StateType.FAILED)

        my_flow(return_state=True)
        my_mock.assert_not_called()

    def test_other_cancellation_hooks_run_if_one_hook_fails(self):
        my_mock = MagicMock()

        def cancelled1(flow, flow_run, state):
            my_mock("cancelled1")

        def cancelled2(flow, flow_run, state):
            raise Exception("Failing flow")

        def cancelled3(flow, flow_run, state):
            my_mock("cancelled3")

        @flow(on_cancellation=[cancelled1, cancelled2, cancelled3])
        def my_flow():
            return State(type=StateType.CANCELLING)

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call("cancelled1"), call("cancelled3")]

    def test_on_cancelled_hook_on_subflow_succeeds(self):
        my_mock = MagicMock()

        def cancelled(flow, flow_run, state):
            my_mock("cancelled")

        def failed(flow, flow_run, state):
            my_mock("failed")

        @flow(on_cancellation=[cancelled])
        def subflow():
            return State(type=StateType.CANCELLING)

        @flow(on_failure=[failed])
        def my_flow():
            subflow()

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call("cancelled"), call("failed")]

    @pytest.mark.parametrize(
        "hook1, hook2",
        [
            (create_hook, create_hook),
            (create_hook, create_async_hook),
            (create_async_hook, create_hook),
            (create_async_hook, create_async_hook),
        ],
    )
    def test_on_cancellation_hooks_work_with_sync_and_async(self, hook1, hook2):
        my_mock = MagicMock()
        hook1_with_mock = hook1(my_mock)
        hook2_with_mock = hook2(my_mock)

        @flow(on_cancellation=[hook1_with_mock, hook2_with_mock])
        def my_flow():
            return State(type=StateType.CANCELLING)

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call(), call()]

    def test_on_cancellation_hook_called_on_sigterm_when_cancel_intent_is_set(
        self, mock_sigterm_handler, monkeypatch
    ):
        """When the control listener has flagged `cancel` intent, a
        SIGTERM raises through the engine's cancel-handling path and fires
        `on_cancellation` hooks."""
        monkeypatch.setattr("prefect.flow_engine.get_intent", lambda: "cancel")

        my_mock = MagicMock()

        def cancelled(flow, flow_run, state):
            my_mock("cancelled")

        @flow(on_cancellation=[cancelled])
        def my_flow():
            os.kill(os.getpid(), signal.SIGTERM)

        with pytest.raises(prefect.exceptions.TerminationSignal):
            my_flow(return_state=True)
        assert my_mock.mock_calls == [call("cancelled")]

    async def test_on_cancellation_hook_not_called_on_sigterm_without_intent(
        self, mock_sigterm_handler
    ):
        """A SIGTERM with no cancellation intent set on the listener should be
        treated as a crash, not a cancellation. `on_cancellation` hooks must
        not fire."""
        my_mock = MagicMock()

        def cancelled(flow, flow_run, state):
            my_mock("cancelled")

        @flow(on_cancellation=[cancelled])
        def my_flow():
            os.kill(os.getpid(), signal.SIGTERM)

        with pytest.raises(prefect.exceptions.TerminationSignal):
            my_flow(return_state=True)
        my_mock.assert_not_called()

    def test_on_cancellation_hooks_fire_on_nested_subflow_when_intent_is_set(
        self, mock_sigterm_handler, monkeypatch
    ):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/12714.

        When a parent flow run is cancelled (SIGTERM + cancel intent), nested
        subflows running in the same process must also fire their
        `on_cancellation` hooks — not `on_crashed`. The intent is stored as a
        process-global flag in `prefect._internal.control_listener`, which
        the engine's `except TerminationSignal` block reads at
        exception-handling time via `get_intent()`. Nested subflows inherit
        the outcome simply because they execute in the same process — there
        is no ContextVar propagation involved.
        """
        monkeypatch.setattr("prefect.flow_engine.get_intent", lambda: "cancel")

        parent_mock = MagicMock()
        child_mock = MagicMock()

        def parent_cancel_hook(flow, flow_run, state):
            parent_mock("parent_cancelled")

        def child_cancel_hook(flow, flow_run, state):
            child_mock("child_cancelled")

        def child_crashed_hook(flow, flow_run, state):
            child_mock("child_crashed")

        @flow(
            on_cancellation=[child_cancel_hook],
            on_crashed=[child_crashed_hook],
        )
        def child_flow():
            os.kill(os.getpid(), signal.SIGTERM)

        @flow(on_cancellation=[parent_cancel_hook])
        def parent_flow():
            child_flow()

        with pytest.raises(prefect.exceptions.TerminationSignal):
            parent_flow(return_state=True)

        # Child fired on_cancellation (not on_crashed)
        assert child_mock.mock_calls == [call("child_cancelled")]
        # Parent also fired on_cancellation
        assert parent_mock.mock_calls == [call("parent_cancelled")]

    def test_on_cancellation_hooks_respect_env_var(self, monkeypatch):
        my_mock = MagicMock()
        monkeypatch.setenv("PREFECT__ENABLE_CANCELLATION_AND_CRASHED_HOOKS", "false")

        def cancelled_hook1(flow, flow_run, state):
            my_mock("cancelled_hook1")

        def cancelled_hook2(flow, flow_run, state):
            my_mock("cancelled_hook2")

        @flow(on_cancellation=[cancelled_hook1, cancelled_hook2])
        def my_flow():
            return State(type=StateType.CANCELLING)

        state = my_flow(return_state=True)
        assert state.type == StateType.CANCELLING
        my_mock.assert_not_called()


class TestFlowHooksOnCrashed:
    def test_noniterable_hook_raises(self):
        def crashed_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected iterable for 'on_crashed'; got function instead. Please"
                " provide a list of hooks to 'on_crashed':\n\n"
                "@flow(on_crashed=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_crashed=crashed_hook)
            def flow1():
                pass

    def test_noncallable_hook_raises(self):
        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_crashed'; got str instead. Please provide a"
                " list of hooks to 'on_crashed':\n\n"
                "@flow(on_crashed=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_crashed=["test"])
            def flow1():
                pass

    def test_callable_noncallable_hook_raises(self):
        def crashed_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_crashed'; got str instead. Please provide a"
                " list of hooks to 'on_crashed':\n\n"
                "@flow(on_crashed=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_crashed=[crashed_hook, "test"])
            def flow2():
                pass

    def test_decorated_on_crashed_hooks_run_on_crashed_state(self):
        my_mock = MagicMock()

        @flow
        def my_flow():
            return State(type=StateType.CRASHED)

        @my_flow.on_crashed
        def crashed_hook1(flow, flow_run, state):
            my_mock("crashed_hook1")

        @my_flow.on_crashed
        def crashed_hook2(flow, flow_run, state):
            my_mock("crashed_hook2")

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call("crashed_hook1"), call("crashed_hook2")]

    def test_on_crashed_hooks_run_on_crashed_state(self):
        my_mock = MagicMock()

        def crashed_hook1(flow, flow_run, state):
            my_mock("crashed_hook1")

        def crashed_hook2(flow, flow_run, state):
            my_mock("crashed_hook2")

        @flow(on_crashed=[crashed_hook1, crashed_hook2])
        def my_flow():
            return State(type=StateType.CRASHED)

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call("crashed_hook1"), call("crashed_hook2")]

    def test_on_crashed_hooks_are_ignored_if_terminal_state_completed(self):
        my_mock = MagicMock()

        def crashed_hook1(flow, flow_run, state):
            my_mock("crashed_hook1")

        def crashed_hook2(flow, flow_run, state):
            my_mock("crashed_hook2")

        @flow(on_crashed=[crashed_hook1, crashed_hook2])
        def my_passing_flow():
            pass

        state = my_passing_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        my_mock.assert_not_called()

    def test_on_crashed_hooks_are_ignored_if_terminal_state_failed(self):
        my_mock = MagicMock()

        def crashed_hook1(flow, flow_run, state):
            my_mock("crashed_hook1")

        def crashed_hook2(flow, flow_run, state):
            my_mock("crashed_hook2")

        @flow(on_crashed=[crashed_hook1, crashed_hook2])
        def my_failing_flow():
            raise Exception("Failing flow")

        state = my_failing_flow(return_state=True)
        assert state.type == StateType.FAILED
        my_mock.assert_not_called()

    def test_other_crashed_hooks_run_if_one_hook_fails(self):
        my_mock = MagicMock()

        def crashed1(flow, flow_run, state):
            my_mock("crashed1")

        def crashed2(flow, flow_run, state):
            raise Exception("Failing flow")

        def crashed3(flow, flow_run, state):
            my_mock("crashed3")

        @flow(on_crashed=[crashed1, crashed2, crashed3])
        def my_flow():
            return State(type=StateType.CRASHED)

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call("crashed1"), call("crashed3")]

    @pytest.mark.parametrize(
        "hook1, hook2",
        [
            (create_hook, create_hook),
            (create_hook, create_async_hook),
            (create_async_hook, create_hook),
            (create_async_hook, create_async_hook),
        ],
    )
    def test_on_crashed_hooks_work_with_sync_and_async(self, hook1, hook2):
        my_mock = MagicMock()
        hook1_with_mock = hook1(my_mock)
        hook2_with_mock = hook2(my_mock)

        @flow(on_crashed=[hook1_with_mock, hook2_with_mock])
        def my_flow():
            return State(type=StateType.CRASHED)

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call(), call()]

    def test_on_crashed_hook_on_subflow_succeeds(self):
        my_mock = MagicMock()

        def crashed1(flow, flow_run, state):
            my_mock("crashed1")

        def failed1(flow, flow_run, state):
            my_mock("failed1")

        @flow(on_crashed=[crashed1])
        def subflow():
            return State(type=StateType.CRASHED)

        @flow(on_failure=[failed1])
        def my_flow():
            subflow()

        my_flow(return_state=True)
        assert my_mock.mock_calls == [call("crashed1"), call("failed1")]

    def test_on_crashed_hook_called_on_sigterm_without_intent(
        self, mock_sigterm_handler
    ):
        """A SIGTERM with no cancellation intent should fire on_crashed
        hooks — it's an unexpected termination, not a runner cancellation."""
        my_mock = MagicMock()

        def crashed(flow, flow_run, state):
            my_mock("crashed")

        @flow(on_crashed=[crashed])
        def my_flow():
            os.kill(os.getpid(), signal.SIGTERM)

        with pytest.raises(prefect.exceptions.TerminationSignal):
            my_flow(return_state=True)
        assert my_mock.mock_calls == [call("crashed")]

    def test_on_crashed_hook_not_called_when_cancel_intent_is_set(
        self, mock_sigterm_handler, monkeypatch
    ):
        """When cancel intent is flagged on the control listener, SIGTERM
        routes through handle_cancellation — on_crashed must NOT fire."""
        monkeypatch.setattr("prefect.flow_engine.get_intent", lambda: "cancel")

        my_mock = MagicMock()

        def crashed(flow, flow_run, state):
            my_mock("crashed")

        @flow(on_crashed=[crashed])
        def my_flow():
            os.kill(os.getpid(), signal.SIGTERM)

        with pytest.raises(prefect.exceptions.TerminationSignal):
            my_flow(return_state=True)
        my_mock.assert_not_called()

    def test_on_crashed_hooks_remain_engine_owned_with_env_var_false(self, monkeypatch):
        my_mock = MagicMock()
        monkeypatch.setenv("PREFECT__ENABLE_CANCELLATION_AND_CRASHED_HOOKS", "false")

        def crashed_hook1(flow, flow_run, state):
            my_mock("crashed_hook1")

        def crashed_hook2(flow, flow_run, state):
            my_mock("crashed_hook2")

        @flow(on_crashed=[crashed_hook1, crashed_hook2])
        def my_flow():
            return State(type=StateType.CRASHED)

        state = my_flow(return_state=True)
        assert state.type == StateType.CRASHED
        assert my_mock.mock_calls == [call("crashed_hook1"), call("crashed_hook2")]


class TestFlowHooksOnRunning:
    def test_noniterable_hook_raises(self):
        def running_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected iterable for 'on_running'; got function instead. Please"
                " provide a list of hooks to 'on_running':\n\n"
                "@flow(on_running=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_running=running_hook)
            def flow1():
                pass

    def test_noncallable_hook_raises(self):
        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_running'; got str instead. Please provide"
                " a list of hooks to 'on_running':\n\n"
                "@flow(on_running=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_running=["test"])
            def flow1():
                pass

    def test_callable_noncallable_hook_raises(self):
        def running_hook():
            pass

        with pytest.raises(
            TypeError,
            match=re.escape(
                "Expected callables in 'on_running'; got str instead. Please provide"
                " a list of hooks to 'on_running':\n\n"
                "@flow(on_running=[hook1, hook2])\ndef my_flow():\n\tpass"
            ),
        ):

            @flow(on_running=[running_hook, "test"])
            def flow2():
                pass

    def test_decorated_on_running_hooks_run_on_running(self):
        my_mock = MagicMock()

        @flow
        def my_flow():
            pass

        @my_flow.on_running
        def running1(flow, flow_run, state):
            my_mock("running1")

        @my_flow.on_running
        def running2(flow, flow_run, state):
            my_mock("running2")

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        assert my_mock.call_args_list == [call("running1"), call("running2")]

    def test_on_running_hooks_run_on_running(self):
        my_mock = MagicMock()

        def running1(flow, flow_run, state):
            my_mock("running1")

        def running2(flow, flow_run, state):
            my_mock("running2")

        @flow(on_running=[running1, running2])
        def my_flow():
            pass

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        assert my_mock.call_args_list == [call("running1"), call("running2")]

    def test_on_running_hooks_run_on_failure(self):
        my_mock = MagicMock()

        def running1(flow, flow_run, state):
            my_mock("running1")

        def running2(flow, flow_run, state):
            my_mock("running2")

        @flow(on_running=[running1, running2])
        def my_flow():
            raise Exception("oops")

        state = my_flow(return_state=True)
        assert state.type == StateType.FAILED
        assert my_mock.call_args_list == [call("running1"), call("running2")]

    def test_other_running_hooks_run_if_a_hook_fails(self):
        my_mock = MagicMock()

        def running1(flow, flow_run, state):
            my_mock("running1")

        def exception_hook(flow, flow_run, state):
            raise Exception("oops")

        def running2(flow, flow_run, state):
            my_mock("running2")

        @flow(on_running=[running1, exception_hook, running2])
        def my_flow():
            pass

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        assert my_mock.call_args_list == [call("running1"), call("running2")]

    @pytest.mark.parametrize(
        "hook1, hook2",
        [
            (create_hook, create_hook),
            (create_hook, create_async_hook),
            (create_async_hook, create_hook),
            (create_async_hook, create_async_hook),
        ],
    )
    def test_on_running_hooks_work_with_sync_and_async(self, hook1, hook2):
        my_mock = MagicMock()
        hook1_with_mock = hook1(my_mock)
        hook2_with_mock = hook2(my_mock)

        @flow(on_running=[hook1_with_mock, hook2_with_mock])
        def my_flow():
            pass

        state = my_flow(return_state=True)
        assert state.type == StateType.COMPLETED
        assert my_mock.call_args_list == [call(), call()]


class TestFlowToDeployment:
    class TestSync:
        @property
        def flow(self):
            @flow
            def test_flow():
                pass

            return test_flow

        def test_to_deployment_returns_runner_deployment(self):
            deployment = self.flow.to_deployment(
                name="test",
                tags=["price", "luggage"],
                parameters={"name": "Arthur"},
                concurrency_limit=42,
                description="This is a test",
                version="alpha",
                enforce_parameter_schema=True,
                triggers=[
                    {
                        "name": "Happiness",
                        "enabled": True,
                        "match": {"prefect.resource.id": "prefect.flow-run.*"},
                        "expect": ["prefect.flow-run.Completed"],
                        "match_related": {
                            "prefect.resource.name": "seed",
                            "prefect.resource.role": "flow",
                        },
                    }
                ],
            )

            assert isinstance(deployment, RunnerDeployment)
            assert deployment.name == "test"
            assert deployment.tags == ["price", "luggage"]
            assert deployment.parameters == {"name": "Arthur"}
            assert deployment.concurrency_limit == 42
            assert deployment.description == "This is a test"
            assert deployment.version == "alpha"
            assert deployment.enforce_parameter_schema
            assert deployment.triggers == [
                DeploymentEventTrigger(
                    name="Happiness",
                    enabled=True,
                    posture=Posture.Reactive,
                    match={"prefect.resource.id": "prefect.flow-run.*"},
                    expect=["prefect.flow-run.Completed"],
                    match_related={
                        "prefect.resource.name": "seed",
                        "prefect.resource.role": "flow",
                    },
                )
            ]

        def test_to_deployment_accepts_interval(self):
            deployment = self.flow.to_deployment(name="test", interval=3600)

            assert deployment.schedules
            assert isinstance(deployment.schedules[0].schedule, IntervalSchedule)
            assert deployment.schedules[0].schedule.interval == datetime.timedelta(
                seconds=3600
            )

        def test_to_deployment_accepts_cron(self):
            deployment = self.flow.to_deployment(name="test", cron="* * * * *")

            assert deployment.schedules
            assert deployment.schedules[0].schedule == CronSchedule(cron="* * * * *")

        def test_to_deployment_accepts_rrule(self):
            deployment = self.flow.to_deployment(name="test", rrule="FREQ=MINUTELY")

            assert deployment.schedules
            # `DeploymentScheduleCreate` injects an explicit DTSTART (#21362).
            schedule = deployment.schedules[0].schedule
            assert isinstance(schedule, RRuleSchedule)
            assert schedule.rrule.endswith("FREQ=MINUTELY")

        def test_to_deployment_invalid_name_raises(self):
            with pytest.raises(InvalidNameError, match="contains an invalid character"):
                self.flow.to_deployment("test/deployment")

        @pytest.mark.parametrize(
            "kwargs",
            [
                {**d1, **d2}
                for d1, d2 in combinations(
                    [
                        {"interval": 3600},
                        {"cron": "* * * * *"},
                        {"rrule": "FREQ=MINUTELY"},
                    ],
                    2,
                )
            ],
        )
        def test_to_deployment_raises_on_multiple_schedule_parameters(self, kwargs):
            with warnings.catch_warnings():
                # `schedule` parameter is deprecated and will raise a warning
                warnings.filterwarnings("ignore", category=DeprecationWarning)
                expected_message = "Only one of interval, cron, rrule, schedule, or schedules can be provided."
                with pytest.raises(ValueError, match=expected_message):
                    self.flow.to_deployment(__file__, **kwargs)

        def test_to_deployment_respects_with_options_name_from_flow(self):
            """regression test for https://github.com/PrefectHQ/prefect/issues/15380"""

            @flow(name="original-name")
            def test_flow():
                pass

            flow_with_new_name = test_flow.with_options(name="new-name")
            deployment = flow_with_new_name.to_deployment(name="test-deployment")

            assert isinstance(deployment, RunnerDeployment)
            assert deployment.name == "test-deployment"
            assert deployment.flow_name == "new-name"

        def test_to_deployment_respects_with_options_name_from_storage(
            self, monkeypatch
        ):
            """regression test for https://github.com/PrefectHQ/prefect/issues/15380"""

            @flow(name="original-name")
            def test_flow():
                pass

            flow_with_new_name = test_flow.with_options(name="new-name")

            mock_storage = MagicMock(spec=RunnerStorage)
            mock_entrypoint = "fake_module:test_flow"
            mock_from_storage = MagicMock(
                return_value=RunnerDeployment(
                    name="test-deployment",
                    flow_name="new-name",
                    entrypoint=mock_entrypoint,
                )
            )
            monkeypatch.setattr(RunnerDeployment, "from_storage", mock_from_storage)

            flow_with_new_name._storage = mock_storage
            flow_with_new_name._entrypoint = mock_entrypoint

            deployment = flow_with_new_name.to_deployment(name="test-deployment")

            assert isinstance(deployment, RunnerDeployment)
            assert deployment.name == "test-deployment"
            assert deployment.flow_name == "new-name"
            assert deployment.entrypoint == mock_entrypoint

            mock_from_storage.assert_called_once()
            call_args = mock_from_storage.call_args[1]
            assert call_args["storage"] == mock_storage
            assert call_args["entrypoint"] == mock_entrypoint
            assert call_args["name"] == "test-deployment"
            assert call_args["flow_name"] == "new-name"

        def test_to_deployment_accepts_concurrency_limit(self):
            concurrency_limit = ConcurrencyLimitConfig(
                limit=42, collision_strategy="CANCEL_NEW"
            )
            deployment = self.flow.to_deployment(
                name="test", concurrency_limit=concurrency_limit
            )

            assert deployment.concurrency_limit == 42
            assert deployment.concurrency_options.collision_strategy == "CANCEL_NEW"

    class TestAsync:
        @property
        def flow(self):
            @flow
            async def test_flow():
                pass

            return test_flow

        async def test_to_deployment_returns_runner_deployment(self):
            deployment = await self.flow.ato_deployment(
                name="test",
                tags=["price", "luggage"],
                parameters={"name": "Arthur"},
                concurrency_limit=42,
                description="This is a test",
                version="alpha",
                enforce_parameter_schema=True,
                triggers=[
                    {
                        "name": "Happiness",
                        "enabled": True,
                        "match": {"prefect.resource.id": "prefect.flow-run.*"},
                        "expect": ["prefect.flow-run.Completed"],
                        "match_related": {
                            "prefect.resource.name": "seed",
                            "prefect.resource.role": "flow",
                        },
                    }
                ],
            )

            assert isinstance(deployment, RunnerDeployment)
            assert deployment.name == "test"
            assert deployment.tags == ["price", "luggage"]
            assert deployment.parameters == {"name": "Arthur"}
            assert deployment.concurrency_limit == 42
            assert deployment.description == "This is a test"
            assert deployment.version == "alpha"
            assert deployment.enforce_parameter_schema
            assert deployment.triggers == [
                DeploymentEventTrigger(
                    name="Happiness",
                    enabled=True,
                    posture=Posture.Reactive,
                    match={"prefect.resource.id": "prefect.flow-run.*"},
                    expect=["prefect.flow-run.Completed"],
                    match_related={
                        "prefect.resource.name": "seed",
                        "prefect.resource.role": "flow",
                    },
                )
            ]

        async def test_to_deployment_can_produce_a_module_path_entrypoint(self):
            deployment = await self.flow.ato_deployment(
                name="test", entrypoint_type=EntrypointType.MODULE_PATH
            )

            assert (
                deployment.entrypoint == f"{self.flow.__module__}.{self.flow.__name__}"
            )

        async def test_to_deployment_accepts_cron(self):
            deployment = await self.flow.ato_deployment(name="test", cron="* * * * *")

            assert deployment.schedules
            assert deployment.schedules[0].schedule == CronSchedule(cron="* * * * *")

        async def test_to_deployment_accepts_rrule(self):
            deployment = await self.flow.ato_deployment(
                name="test", rrule="FREQ=MINUTELY"
            )

            assert deployment.schedules
            # `DeploymentScheduleCreate` injects an explicit DTSTART (#21362).
            schedule = deployment.schedules[0].schedule
            assert isinstance(schedule, RRuleSchedule)
            assert schedule.rrule.endswith("FREQ=MINUTELY")

        async def test_to_deployment_invalid_name_raises(self):
            with pytest.raises(InvalidNameError, match="contains an invalid character"):
                await self.flow.ato_deployment("test/deployment")

        @pytest.mark.parametrize(
            "kwargs",
            [
                {**d1, **d2}
                for d1, d2 in combinations(
                    [
                        {"interval": 3600},
                        {"cron": "* * * * *"},
                        {"rrule": "FREQ=MINUTELY"},
                    ],
                    2,
                )
            ],
        )
        async def test_to_deployment_raises_on_multiple_schedule_parameters(
            self, kwargs
        ):
            with warnings.catch_warnings():
                # `schedule` parameter is deprecated and will raise a warning
                warnings.filterwarnings("ignore", category=DeprecationWarning)
                expected_message = "Only one of interval, cron, rrule, schedule, or schedules can be provided."
                with pytest.raises(ValueError, match=expected_message):
                    await self.flow.ato_deployment(__file__, **kwargs)

        async def test_to_deployment_respects_with_options_name_from_flow(self):
            """regression test for https://github.com/PrefectHQ/prefect/issues/15380"""

            @flow(name="original-name")
            def test_flow():
                pass

            flow_with_new_name = test_flow.with_options(name="new-name")
            deployment = await flow_with_new_name.ato_deployment(name="test-deployment")

            assert isinstance(deployment, RunnerDeployment)
            assert deployment.name == "test-deployment"
            assert deployment.flow_name == "new-name"

        async def test_to_deployment_respects_with_options_name_from_storage(
            self, monkeypatch
        ):
            """regression test for https://github.com/PrefectHQ/prefect/issues/15380"""

            @flow(name="original-name")
            def test_flow():
                pass

            flow_with_new_name = test_flow.with_options(name="new-name")

            mock_storage = MagicMock(spec=RunnerStorage)
            mock_entrypoint = "fake_module:test_flow"
            mock_from_storage = AsyncMock(
                return_value=RunnerDeployment(
                    name="test-deployment",
                    flow_name="new-name",
                    entrypoint=mock_entrypoint,
                )
            )
            monkeypatch.setattr(RunnerDeployment, "afrom_storage", mock_from_storage)

            flow_with_new_name._storage = mock_storage
            flow_with_new_name._entrypoint = mock_entrypoint

            deployment = await flow_with_new_name.ato_deployment(name="test-deployment")

            assert isinstance(deployment, RunnerDeployment)
            assert deployment.name == "test-deployment"
            assert deployment.flow_name == "new-name"
            assert deployment.entrypoint == mock_entrypoint

            mock_from_storage.assert_awaited_once()
            call_args = mock_from_storage.call_args[1]
            assert call_args["storage"] == mock_storage
            assert call_args["entrypoint"] == mock_entrypoint
            assert call_args["name"] == "test-deployment"
            assert call_args["flow_name"] == "new-name"

        async def test_to_deployment_accepts_concurrency_limit(self):
            concurrency_limit = ConcurrencyLimitConfig(
                limit=42, collision_strategy="CANCEL_NEW"
            )
            deployment = await self.flow.ato_deployment(
                name="test", concurrency_limit=concurrency_limit
            )

            assert deployment.concurrency_limit == 42
            assert deployment.concurrency_options.collision_strategy == "CANCEL_NEW"


class TestFlowServe:
    @property
    def flow(self):
        @flow
        def test_flow():
            pass

        return test_flow

    @pytest.fixture(autouse=True)
    async def mock_runner_start(self, monkeypatch):
        mock = AsyncMock()
        monkeypatch.setattr("prefect.cli.flow.Runner.start", mock)
        return mock

    def test_serve_prints_message(self, capsys):
        self.flow.serve("test")

        captured = capsys.readouterr()

        assert (
            "Your flow 'test-flow' is being served and polling for scheduled runs!"
            in captured.out
        )
        assert "$ prefect deployment run 'test-flow/test'" in captured.out

    def test_serve_creates_deployment(self, sync_prefect_client: SyncPrefectClient):
        self.flow.serve(
            name="test",
            tags=["price", "luggage"],
            parameters={"name": "Arthur"},
            description="This is a test",
            version="alpha",
            enforce_parameter_schema=True,
            paused=True,
            global_limit=42,
        )

        deployment = sync_prefect_client.read_deployment_by_name(name="test-flow/test")

        assert deployment is not None
        # Flow.serve should created deployments without a work queue or work pool
        assert deployment.work_pool_name is None
        assert deployment.work_queue_name is None
        assert deployment.name == "test"
        assert deployment.tags == ["price", "luggage"]
        assert deployment.parameters == {"name": "Arthur"}
        assert deployment.description == "This is a test"
        assert deployment.version == "alpha"
        assert deployment.enforce_parameter_schema
        assert deployment.paused
        assert deployment.global_concurrency_limit.limit == 42

    def test_serve_can_user_a_module_path_entrypoint(self, sync_prefect_client):
        deployment = self.flow.serve(
            name="test", entrypoint_type=EntrypointType.MODULE_PATH
        )
        deployment = sync_prefect_client.read_deployment_by_name(name="test-flow/test")

        assert deployment.entrypoint == f"{self.flow.__module__}.{self.flow.__name__}"

    def test_serve_handles__file__(self, sync_prefect_client: SyncPrefectClient):
        self.flow.serve(__file__)

        deployment = sync_prefect_client.read_deployment_by_name(
            name="test-flow/test_flows"
        )

        assert deployment.name == "test_flows"

    def test_serve_creates_deployment_with_interval_schedule(
        self, sync_prefect_client: SyncPrefectClient
    ):
        self.flow.serve(
            "test",
            interval=3600,
        )

        deployment = sync_prefect_client.read_deployment_by_name(name="test-flow/test")

        assert deployment is not None
        assert len(deployment.schedules) == 1
        assert isinstance(deployment.schedules[0].schedule, IntervalSchedule)
        assert deployment.schedules[0].schedule.interval == datetime.timedelta(
            seconds=3600
        )

    def test_serve_creates_deployment_with_cron_schedule(
        self, sync_prefect_client: SyncPrefectClient
    ):
        self.flow.serve("test", cron="* * * * *")

        deployment = sync_prefect_client.read_deployment_by_name(name="test-flow/test")

        assert deployment is not None
        assert len(deployment.schedules) == 1
        assert deployment.schedules[0].schedule == CronSchedule(cron="* * * * *")

    def test_serve_creates_deployment_with_rrule_schedule(
        self, sync_prefect_client: SyncPrefectClient
    ):
        self.flow.serve("test", rrule="FREQ=MINUTELY")

        deployment = sync_prefect_client.read_deployment_by_name(name="test-flow/test")

        assert deployment is not None
        assert len(deployment.schedules) == 1
        # `DeploymentScheduleCreate` injects an explicit DTSTART (#21362).
        schedule = deployment.schedules[0].schedule
        assert isinstance(schedule, RRuleSchedule)
        assert schedule.rrule.endswith("FREQ=MINUTELY")

    def test_serve_creates_deployment_with_schedules_with_parameters(
        self, sync_prefect_client: SyncPrefectClient
    ):
        @flow
        def add_two(number: int):
            return number + 2

        add_two.serve(
            "test",
            schedules=[
                Interval(
                    3600,
                    parameters={"number": 42},
                    slug="test-interval-schedule",
                ),
                Cron("* * * * *", parameters={"number": 42}, slug="test-cron-schedule"),
                RRule(
                    "FREQ=MINUTELY",
                    parameters={"number": 42},
                    slug="test-rrule-schedule",
                ),
            ],
        )

        deployment = sync_prefect_client.read_deployment_by_name(name="add-two/test")

        assert deployment is not None
        assert len(deployment.schedules) == 3

        all_parameters = [schedule.parameters for schedule in deployment.schedules]

        assert all(parameters == {"number": 42} for parameters in all_parameters)

        expected_slugs = {
            "test-interval-schedule",
            "test-cron-schedule",
            "test-rrule-schedule",
        }
        actual_slugs = {schedule.slug for schedule in deployment.schedules}
        assert actual_slugs == expected_slugs

    @pytest.mark.parametrize(
        "kwargs",
        [
            {**d1, **d2}
            for d1, d2 in combinations(
                [
                    {"interval": 3600},
                    {"cron": "* * * * *"},
                    {"rrule": "FREQ=MINUTELY"},
                    {
                        "schedules": [
                            Interval(3600, slug="test-interval-schedule"),
                            Cron("* * * * *", slug="test-cron-schedule"),
                            RRule("FREQ=MINUTELY", slug="test-rrule-schedule"),
                        ]
                    },
                    {"schedule": Interval(3600, slug="test-interval-schedule")},
                ],
                2,
            )
        ],
    )
    def test_serve_raises_on_multiple_schedules(self, kwargs):
        with warnings.catch_warnings():
            # `schedule` parameter is deprecated and will raise a warning
            warnings.filterwarnings("ignore", category=DeprecationWarning)
            expected_message = "Only one of interval, cron, rrule, schedule, or schedules can be provided."
            with pytest.raises(ValueError, match=expected_message):
                self.flow.serve(__file__, **kwargs)

    def test_serve_starts_a_runner(self, mock_runner_start):
        """
        This test only makes sure Runner.start() is called. The actual
        functionality of the runner is tested in test_runner.py
        """
        self.flow.serve("test")

        mock_runner_start.assert_awaited_once()

    def test_serve_passes_limit_specification_to_runner(self, monkeypatch):
        runner_mock = MagicMock(return_value=AsyncMock())
        monkeypatch.setattr("prefect.runner.Runner", runner_mock)

        limit = 42
        self.flow.serve("test", limit=limit)

        runner_mock.assert_called_once_with(
            name="test", pause_on_shutdown=ANY, limit=limit
        )

    def test_serve_does_not_strip_non_file_path_names(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """this is a regression test for https://github.com/PrefectHQ/prefect/issues/17446

        Test that names like semantic version numbers in deployment names are preserved."""

        captured_name = None

        def mock_add_flow(*args, name=None, **kwargs):
            nonlocal captured_name
            captured_name = name
            return uuid.uuid4()

        monkeypatch.setattr("prefect.runner.Runner.add_flow", mock_add_flow)

        self.flow.serve("etl-0.0.5")
        assert captured_name == "etl-0.0.5"


class MockStorage:
    """
    A mock storage class that simulates pulling code from a remote location.
    """

    def __init__(self):
        self._base_path = Path.cwd()

    def set_base_path(self, path: Path):
        self._base_path = path

    @property
    def destination(self):
        return self._base_path

    @property
    def pull_interval(self):
        return 60

    async def pull_code(self):
        code = """
from prefect import Flow

@Flow
def test_flow():
    return 1
"""
        if self._base_path:
            with open(self._base_path / "flows.py", "w") as f:
                f.write(code)

    def to_pull_step(self):
        return {}


class MockModuleStorage:
    """
    A mock storage class that writes a Python package structure for module path testing.
    """

    def __init__(self):
        self._base_path = Path.cwd()

    def set_base_path(self, path: Path):
        self._base_path = path

    @property
    def destination(self):
        return self._base_path

    @property
    def pull_interval(self):
        return 60

    async def pull_code(self):
        if self._base_path:
            pkg_dir = self._base_path / "mypackage"
            pkg_dir.mkdir(exist_ok=True)
            (pkg_dir / "__init__.py").write_text("")
            (pkg_dir / "flows.py").write_text(
                "from prefect import flow\n\n@flow\ndef test_flow():\n    return 1\n"
            )

    def to_pull_step(self):
        return {}


class TestFlowFromSource:
    def test_load_flow_from_source_on_flow_function(self):
        assert hasattr(flow, "from_source")

    class TestSync:
        def test_load_flow_from_source_with_storage(self):
            storage = MockStorage()

            loaded_flow: Flow = Flow.from_source(
                entrypoint="flows.py:test_flow", source=storage
            )

            # Check that the loaded flow is indeed an instance of Flow and has the expected name
            assert isinstance(loaded_flow, Flow)
            assert loaded_flow.name == "test-flow"
            assert loaded_flow() == 1

        def test_loaded_flow_to_deployment_has_storage(self):
            storage = MockStorage()

            loaded_flow = Flow.from_source(
                entrypoint="flows.py:test_flow", source=storage
            )

            deployment = loaded_flow.to_deployment(name="test")

            assert deployment.storage == storage

        def test_loaded_flow_can_be_updated_with_options(self):
            storage = MockStorage()
            storage.set_base_path(Path.cwd())

            loaded_flow = Flow.from_source(
                entrypoint="flows.py:test_flow", source=storage
            )

            flow_with_options = loaded_flow.with_options(name="with_options")

            deployment = flow_with_options.to_deployment(name="test")

            assert deployment.storage == storage

        def test_load_flow_from_source_with_url(self, monkeypatch: pytest.MonkeyPatch):
            def mock_create_storage_from_source(url):
                return MockStorage()

            monkeypatch.setattr(
                "prefect.runner.storage.create_storage_from_source",
                mock_create_storage_from_source,
            )

            loaded_flow = Flow.from_source(
                source="https://github.com/org/repo.git",
                entrypoint="flows.py:test_flow",
            )

            # Check that the loaded flow is indeed an instance of Flow and has the expected name
            assert isinstance(loaded_flow, Flow)
            assert loaded_flow.name == "test-flow"
            assert loaded_flow() == 1

        def test_accepts_storage_blocks(self):
            class FakeStorageBlock(Block):
                _block_type_slug = "fake-storage-block"

                code: str = dedent(
                    """\
                    from prefect import flow

                    @flow
                    def test_flow():
                        return 1
                    """
                )

                async def get_directory(self, local_path: str):
                    (Path(local_path) / "flows.py").write_text(self.code)

            block = FakeStorageBlock()

            loaded_flow = Flow.from_source(
                entrypoint="flows.py:test_flow", source=block
            )

            assert loaded_flow() == 1

        def test_raises_on_unsupported_type(self):
            class UnsupportedType:
                what_i_do_here = "who knows?"

            with pytest.raises(TypeError, match="Unsupported source type"):
                Flow.from_source(
                    entrypoint="flows.py:test_flow", source=UnsupportedType()
                )

        async def test_raises_on_unsupported_type_async(self):
            class UnsupportedType:
                what_i_do_here = "who knows?"

            with pytest.raises(TypeError, match="Unsupported source type"):
                await Flow.afrom_source(
                    entrypoint="flows.py:test_flow", source=UnsupportedType()
                )

        def test_no_pull_for_local_storage(self, monkeypatch: pytest.MonkeyPatch):
            from prefect.runner.storage import LocalStorage

            storage = LocalStorage(path="/tmp/test")

            mock_load_flow = MagicMock(return_value=MagicMock(spec=Flow))
            monkeypatch.setattr(
                "prefect.flows.load_flow_from_entrypoint", mock_load_flow
            )

            pull_code_spy = AsyncMock()
            monkeypatch.setattr(LocalStorage, "pull_code", pull_code_spy)

            Flow.from_source(entrypoint="flows.py:test_flow", source=storage)

            pull_code_spy.assert_not_called()

    class TestAsync:
        async def test_load_flow_from_source_with_storage(self):
            storage = MockStorage()

            loaded_flow: Flow = await Flow.from_source(
                entrypoint="flows.py:test_flow", source=storage
            )

            # Check that the loaded flow is indeed an instance of Flow and has the expected name
            assert isinstance(loaded_flow, Flow)
            assert loaded_flow.name == "test-flow"
            assert loaded_flow() == 1

        async def test_loaded_flow_to_deployment_has_storage(self):
            storage = MockStorage()

            loaded_flow = await Flow.from_source(
                entrypoint="flows.py:test_flow", source=storage
            )

            deployment = await loaded_flow.ato_deployment(name="test")

            assert deployment.storage == storage

        async def test_loaded_flow_can_be_updated_with_options(self):
            storage = MockStorage()
            storage.set_base_path(Path.cwd())

            loaded_flow = await Flow.afrom_source(
                entrypoint="flows.py:test_flow", source=storage
            )

            flow_with_options = loaded_flow.with_options(name="with_options")

            deployment = await flow_with_options.ato_deployment(name="test")

            assert deployment.storage == storage

        async def test_load_flow_from_source_with_url(
            self, monkeypatch: pytest.MonkeyPatch
        ):
            def mock_create_storage_from_source(url):
                return MockStorage()

            monkeypatch.setattr(
                "prefect.runner.storage.create_storage_from_source",
                mock_create_storage_from_source,
            )

            loaded_flow = await Flow.afrom_source(
                source="https://github.com/org/repo.git",
                entrypoint="flows.py:test_flow",
            )

            # Check that the loaded flow is indeed an instance of Flow and has the expected name
            assert isinstance(loaded_flow, Flow)
            assert loaded_flow.name == "test-flow"
            assert loaded_flow() == 1

        async def test_accepts_storage_blocks(self):
            class FakeStorageBlock(Block):
                _block_type_slug = "fake-storage-block"

                code: str = dedent(
                    """\
                    from prefect import flow

                    @flow
                    def test_flow():
                        return 1
                    """
                )

                async def get_directory(self, local_path: str):
                    (Path(local_path) / "flows.py").write_text(self.code)

            block = FakeStorageBlock()

            loaded_flow = await Flow.afrom_source(
                entrypoint="flows.py:test_flow", source=block
            )

            assert loaded_flow() == 1

        async def test_no_pull_for_local_storage(self, monkeypatch: pytest.MonkeyPatch):
            from prefect.runner.storage import LocalStorage

            storage = LocalStorage(path="/tmp/test")

            mock_load_flow = AsyncMock(return_value=MagicMock(spec=Flow))
            monkeypatch.setattr(
                "prefect.flows.load_flow_from_entrypoint", mock_load_flow
            )

            pull_code_spy = AsyncMock()
            monkeypatch.setattr(LocalStorage, "pull_code", pull_code_spy)

            await Flow.afrom_source(entrypoint="flows.py:test_flow", source=storage)

            pull_code_spy.assert_not_called()

    class TestModulePath:
        def test_from_source_with_module_path_entrypoint(self):
            storage = MockModuleStorage()

            loaded_flow = Flow.from_source(
                entrypoint="mypackage.flows.test_flow", source=storage
            )

            assert isinstance(loaded_flow, Flow)
            assert loaded_flow.name == "test-flow"
            assert loaded_flow._entrypoint == "mypackage.flows.test_flow"

        async def test_afrom_source_with_module_path_entrypoint(self):
            storage = MockModuleStorage()

            loaded_flow = await Flow.afrom_source(
                entrypoint="mypackage.flows.test_flow", source=storage
            )

            assert isinstance(loaded_flow, Flow)
            assert loaded_flow.name == "test-flow"
            assert loaded_flow._entrypoint == "mypackage.flows.test_flow"

        def test_from_source_with_module_path_does_not_pollute_sys_path(self):
            import sys

            storage = MockModuleStorage()
            original_path = sys.path.copy()

            Flow.from_source(entrypoint="mypackage.flows.test_flow", source=storage)

            assert sys.path == original_path

        async def test_afrom_source_with_module_path_does_not_pollute_sys_path(self):
            import sys

            storage = MockModuleStorage()
            original_path = sys.path.copy()

            await Flow.afrom_source(
                entrypoint="mypackage.flows.test_flow", source=storage
            )

            assert sys.path == original_path


class TestFlowDeploy:
    @pytest.fixture
    def mock_deploy(self, monkeypatch):
        mock = AsyncMock()
        monkeypatch.setattr("prefect.deployments.runner.adeploy", mock)
        return mock

    @pytest.fixture
    def local_flow(self):
        @flow
        def local_flow_deploy():
            pass

        return local_flow_deploy

    @pytest.fixture
    async def remote_flow(self):
        remote_flow = await flow.from_source(
            entrypoint="flows.py:test_flow", source=MockStorage()
        )
        return remote_flow

    @pytest.fixture
    async def mock_create_deployment(self):
        with mock.patch(
            "prefect.client.orchestration.PrefectClient.create_deployment"
        ) as mock_create:
            mock_create.return_value = uuid.uuid4()
            yield mock_create

    @pytest.fixture
    async def mock_get_inferred_version_info(self):
        with mock.patch(
            "prefect.deployments.runner.get_inferred_version_info"
        ) as mock_get_inferred:
            mock_get_inferred.return_value = GitVersionInfo(
                type="vcs:git",
                version="abcdef12",
                commit_sha="abcdef12",
                message="Initial commit",
                branch="main",
                url="https://github.com/org/repo",
                repository="org/repo",
            )
            yield mock_get_inferred

    async def test_calls_deploy_with_expected_args(
        self, mock_deploy, local_flow, work_pool, capsys
    ):
        image = DockerImage(
            name="my-repo/my-image", tag="dev", build_kwargs={"pull": False}
        )
        await local_flow.deploy(
            name="test",
            tags=["price", "luggage"],
            parameters={"name": "Arthur"},
            concurrency_limit=42,
            description="This is a test",
            version="alpha",
            version_type=VersionType.SIMPLE,
            work_pool_name=work_pool.name,
            work_queue_name="line",
            job_variables={"foo": "bar"},
            image=image,
            build=False,
            push=False,
            enforce_parameter_schema=True,
            paused=True,
        )

        mock_deploy.assert_called_once_with(
            await local_flow.to_deployment(
                name="test",
                tags=["price", "luggage"],
                parameters={"name": "Arthur"},
                concurrency_limit=42,
                description="This is a test",
                version="alpha",
                version_type=VersionType.SIMPLE,
                work_queue_name="line",
                job_variables={"foo": "bar"},
                enforce_parameter_schema=True,
                paused=True,
            ),
            work_pool_name=work_pool.name,
            image=image,
            build=False,
            push=False,
            print_next_steps_message=False,
            ignore_warnings=False,
        )

        console_output = capsys.readouterr().out
        assert "prefect worker start --pool" in console_output
        assert work_pool.name in console_output
        assert "prefect deployment run 'local-flow-deploy/test'" in console_output

    async def test_calls_deploy_with_expected_args_remote_flow(
        self,
        mock_deploy,
        remote_flow,
        work_pool,
    ):
        image = DockerImage(
            name="my-repo/my-image", tag="dev", build_kwargs={"pull": False}
        )
        await remote_flow.deploy(
            name="test",
            tags=["price", "luggage"],
            parameters={"name": "Arthur"},
            description="This is a test",
            version="alpha",
            version_type=VersionType.SIMPLE,
            work_pool_name=work_pool.name,
            work_queue_name="line",
            job_variables={"foo": "bar"},
            image=image,
            push=False,
            enforce_parameter_schema=True,
            paused=True,
            schedule=Schedule(
                interval=3600,
                anchor_date=datetime.datetime(2025, 1, 1),
                parameters={"number": 42},
            ),
        )

        mock_deploy.assert_called_once_with(
            await remote_flow.to_deployment(
                name="test",
                tags=["price", "luggage"],
                parameters={"name": "Arthur"},
                description="This is a test",
                version="alpha",
                version_type=VersionType.SIMPLE,
                work_queue_name="line",
                job_variables={"foo": "bar"},
                enforce_parameter_schema=True,
                paused=True,
                schedule=Schedule(
                    interval=3600,
                    anchor_date=datetime.datetime(2025, 1, 1),
                    parameters={"number": 42},
                ),
            ),
            work_pool_name=work_pool.name,
            image=image,
            build=True,
            push=False,
            print_next_steps_message=False,
            ignore_warnings=False,
        )

    async def test_deploy_non_existent_work_pool(
        self,
        mock_deploy,
        local_flow,
    ):
        with pytest.raises(
            ValueError, match="Could not find work pool 'non-existent'."
        ):
            await local_flow.deploy(
                name="test",
                work_pool_name="non-existent",
                image="my-repo/my-image",
            )

    async def test_no_worker_command_for_push_pool(
        self, mock_deploy, local_flow, push_work_pool, capsys
    ):
        await local_flow.deploy(
            name="test",
            work_pool_name=push_work_pool.name,
            image="my-repo/my-image",
        )

        assert "prefect worker start" not in capsys.readouterr().out

    async def test_no_worker_command_for_active_workers(
        self, mock_deploy, local_flow, work_pool, capsys, monkeypatch
    ):
        mock_read_workers_for_work_pool = AsyncMock(
            return_value=[
                Worker(
                    name="test-worker",
                    work_pool_id=work_pool.id,
                    status=WorkerStatus.ONLINE,
                )
            ]
        )
        monkeypatch.setattr(
            "prefect.client.orchestration.PrefectClient.read_workers_for_work_pool",
            mock_read_workers_for_work_pool,
        )
        await local_flow.deploy(
            name="test", work_pool_name=work_pool.name, image="my-repo/my-image"
        )

        assert "prefect worker start" not in capsys.readouterr().out

    async def test_suppress_console_output(
        self, mock_deploy, local_flow, work_pool, capsys
    ):
        await local_flow.deploy(
            name="test",
            work_pool_name=work_pool.name,
            image="my-repo/my-image",
            print_next_steps=False,
        )

        assert not capsys.readouterr().out

    async def test_deploy_from_within_flow(
        self, mock_deploy, local_flow, work_pool, prefect_client
    ):
        """regression test for 17434"""

        @flow
        def hello_flow():
            local_flow.deploy(
                name="my-deployment",
                work_pool_name=work_pool.name,
            )

        hello_flow()

        assert mock_deploy.call_count == 1
        mock_deploy.assert_called_once_with(
            await local_flow.to_deployment(
                name="my-deployment",
            ),
            work_pool_name=work_pool.name,
            image=None,
            build=True,
            push=True,
            print_next_steps_message=False,
            ignore_warnings=False,
        )

    async def test_deploy_infers_version_info(
        self,
        local_flow,
        work_pool_with_image_variable,
        mock_create_deployment,
        mock_get_inferred_version_info,
    ):
        await local_flow.deploy(
            name="my-deployment",
            work_pool_name=work_pool_with_image_variable.name,
            image="my-repo/my-image",
            build=False,
        )

        mock_get_inferred_version_info.assert_awaited_once()
        mock_create_deployment.assert_awaited_once()

        passed_version_info = mock_create_deployment.call_args.kwargs["version_info"]
        assert passed_version_info == GitVersionInfo(
            type="vcs:git",
            version="abcdef12",
            commit_sha="abcdef12",
            message="Initial commit",
            branch="main",
            url="https://github.com/org/repo",
            repository="org/repo",
        )

    async def test_deploy_infers_version_info_with_name(
        self,
        local_flow,
        work_pool_with_image_variable,
        mock_create_deployment,
        mock_get_inferred_version_info,
    ):
        await local_flow.deploy(
            name="my-deployment",
            work_pool_name=work_pool_with_image_variable.name,
            image="my-repo/my-image",
            build=False,
            version="my-version",
        )

        mock_get_inferred_version_info.assert_awaited_once()
        mock_create_deployment.assert_awaited_once()

        passed_version_info = mock_create_deployment.call_args.kwargs["version_info"]
        assert passed_version_info == GitVersionInfo(
            type="vcs:git",
            version="my-version",
            commit_sha="abcdef12",
            message="Initial commit",
            branch="main",
            url="https://github.com/org/repo",
            repository="org/repo",
        )

    async def test_deploy_uses_flow_version_as_simple_version(
        self,
        local_flow,
        work_pool_with_image_variable,
        mock_create_deployment,
    ):
        await local_flow.deploy(
            name="my-deployment",
            work_pool_name=work_pool_with_image_variable.name,
            image="my-repo/my-image",
            build=False,
            version_type=VersionType.SIMPLE,
        )

        mock_create_deployment.assert_awaited_once()

        passed_version_info = mock_create_deployment.call_args.kwargs["version_info"]
        assert passed_version_info == VersionInfo(
            type="prefect:simple",
            version=local_flow.version,
        )


class TestFlowDeployAsyncDispatch:
    """Tests for async_dispatch behavior of Flow.deploy."""

    def test_aio_attribute_exists(self):
        """Test that Flow.deploy has .aio attribute for backward compatibility."""

        @flow
        def my_flow():
            pass

        assert hasattr(my_flow.deploy, "aio")

    async def test_adeploy_works_in_async_context(
        self, work_pool_with_image_variable, monkeypatch
    ):
        """Test that Flow.adeploy works when awaited directly."""
        mock_deploy = AsyncMock(return_value=["test-deployment-id"])
        monkeypatch.setattr("prefect.deployments.runner.adeploy", mock_deploy)

        @flow
        def my_flow():
            pass

        await my_flow.adeploy(
            name="test-deployment",
            work_pool_name=work_pool_with_image_variable.name,
            image="my-repo/my-image",
            build=False,
            print_next_steps=False,
        )

        mock_deploy.assert_awaited_once()

    async def test_deploy_dispatches_to_adeploy_in_async_context(
        self, work_pool_with_image_variable, monkeypatch
    ):
        """Test that Flow.deploy dispatches to adeploy in async context."""
        mock_deploy = AsyncMock(return_value=["test-deployment-id"])
        monkeypatch.setattr("prefect.deployments.runner.adeploy", mock_deploy)

        @flow
        def my_flow():
            pass

        await my_flow.deploy(
            name="test-deployment",
            work_pool_name=work_pool_with_image_variable.name,
            image="my-repo/my-image",
            build=False,
            print_next_steps=False,
        )

        mock_deploy.assert_awaited_once()

    def test_deploy_works_in_sync_context(
        self, work_pool_with_image_variable, monkeypatch
    ):
        """Test that Flow.deploy works in sync context."""
        mock_deploy = AsyncMock(return_value=["test-deployment-id"])
        monkeypatch.setattr("prefect.deployments.runner.adeploy", mock_deploy)

        @flow
        def my_flow():
            pass

        my_flow.deploy(
            name="test-deployment",
            work_pool_name=work_pool_with_image_variable.name,
            image="my-repo/my-image",
            build=False,
            print_next_steps=False,
        )

        mock_deploy.assert_awaited_once()


class TestLoadFlowFromFlowRun:
    async def test_load_flow_from_file_entrypoint_logs_slow_storage_retrieval(
        self,
        prefect_client: "PrefectClient",
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ):
        source = tmp_path / "source"
        source.mkdir()
        (source / "flow.py").write_text("def pretend_flow(): pass\n")
        destination = tmp_path / "destination"
        destination.mkdir()
        monkeypatch.chdir(destination)

        copy_started = threading.Event()
        finish_copy = threading.Event()
        original_copytree = shutil.copytree

        def slow_copytree(*args: Any, **kwargs: Any) -> Any:
            copy_started.set()
            if not finish_copy.wait(timeout=1):
                raise TimeoutError("The test did not release the blocked copy")
            return original_copytree(*args, **kwargs)

        monkeypatch.setattr("prefect.filesystems.copytree", slow_copytree)
        monkeypatch.setattr(
            "prefect.deployments.steps.core._SLOW_PULL_WARNING_TIMEOUT_SECONDS", 0.01
        )
        logger = MagicMock()
        logger.warning.side_effect = lambda *args, **kwargs: finish_copy.set()
        monkeypatch.setattr("prefect.flows.flow_run_logger", lambda flow_run: logger)

        @flow
        def pretend_flow():
            pass

        load_flow_from_entrypoint = mock.MagicMock(return_value=pretend_flow)
        monkeypatch.setattr(
            "prefect.flows.load_flow_from_entrypoint", load_flow_from_entrypoint
        )

        flow_id = await prefect_client.create_flow_from_name(pretend_flow.__name__)
        deployment_id = await prefect_client.create_deployment(
            name="File Storage Deployment",
            entrypoint="flow.py:pretend_flow",
            flow_id=flow_id,
            path=str(source),
        )
        flow_run = await prefect_client.create_flow_run_from_deployment(
            deployment_id=deployment_id
        )

        result = await load_flow_from_flow_run(flow_run)

        assert result == pretend_flow
        assert copy_started.is_set()
        assert (destination / "flow.py").is_file()
        logger.warning.assert_called_once()
        assert logger.warning.call_args.args[0].startswith(
            "Deployment code retrieval from storage has been running for more than one minute"
        )
        assert any(
            call.args[0] == "Downloaded flow code from storage in %.2f seconds"
            for call in logger.info.call_args_list
        )
        load_flow_from_entrypoint.assert_called_once_with(
            "flow.py:pretend_flow", use_placeholder_flow=True
        )

    async def test_load_flow_from_module_entrypoint(
        self, prefect_client: "PrefectClient", monkeypatch
    ):
        @flow
        def pretend_flow():
            pass

        load_flow_from_entrypoint = mock.MagicMock(return_value=pretend_flow)
        monkeypatch.setattr(
            "prefect.flows.load_flow_from_entrypoint",
            load_flow_from_entrypoint,
        )

        flow_id = await prefect_client.create_flow_from_name(pretend_flow.__name__)

        deployment_id = await prefect_client.create_deployment(
            name="My Module Deployment",
            entrypoint="my.module.pretend_flow",
            flow_id=flow_id,
        )

        flow_run = await prefect_client.create_flow_run_from_deployment(
            deployment_id=deployment_id
        )

        result = await load_flow_from_flow_run(flow_run)

        assert result == pretend_flow
        load_flow_from_entrypoint.assert_called_once_with(
            "my.module.pretend_flow", use_placeholder_flow=True
        )

    async def test_load_flow_from_module_entrypoint_runs_pull_steps(
        self, prefect_client: "PrefectClient", monkeypatch
    ):
        """Module-path entrypoints must run pull steps before importing the flow.

        Regression test for https://github.com/PrefectHQ/prefect/issues/18138
        """

        @flow
        def pretend_flow():
            pass

        load_flow_from_entrypoint = mock.MagicMock(return_value=pretend_flow)
        monkeypatch.setattr(
            "prefect.flows.load_flow_from_entrypoint",
            load_flow_from_entrypoint,
        )

        run_steps = mock.AsyncMock(return_value={})
        monkeypatch.setattr(
            "prefect.deployments.steps.core.run_steps",
            run_steps,
        )

        flow_id = await prefect_client.create_flow_from_name(pretend_flow.__name__)

        deployment_id = await prefect_client.create_deployment(
            name="My Module Deployment",
            entrypoint="my.module.pretend_flow",
            flow_id=flow_id,
            pull_steps=[
                {"prefect.deployments.steps.set_working_directory": {"directory": "."}}
            ],
        )

        flow_run = await prefect_client.create_flow_run_from_deployment(
            deployment_id=deployment_id
        )

        result = await load_flow_from_flow_run(flow_run)

        assert result == pretend_flow
        run_steps.assert_awaited_once()
        load_flow_from_entrypoint.assert_called_once_with(
            "my.module.pretend_flow", use_placeholder_flow=True
        )

    async def test_load_flow_from_module_entrypoint_skips_pull_steps_when_ignoring_storage(
        self, prefect_client: "PrefectClient", monkeypatch
    ):
        """ignore_storage=True assumes the flow is local, so pull steps are skipped.

        Regression test for https://github.com/PrefectHQ/prefect/issues/18138
        """

        @flow
        def pretend_flow():
            pass

        load_flow_from_entrypoint = mock.MagicMock(return_value=pretend_flow)
        monkeypatch.setattr(
            "prefect.flows.load_flow_from_entrypoint",
            load_flow_from_entrypoint,
        )

        run_steps = mock.AsyncMock(return_value={})
        monkeypatch.setattr(
            "prefect.deployments.steps.core.run_steps",
            run_steps,
        )

        flow_id = await prefect_client.create_flow_from_name(pretend_flow.__name__)

        deployment_id = await prefect_client.create_deployment(
            name="My Module Deployment",
            entrypoint="my.module.pretend_flow",
            flow_id=flow_id,
            pull_steps=[
                {"prefect.deployments.steps.set_working_directory": {"directory": "."}}
            ],
        )

        flow_run = await prefect_client.create_flow_run_from_deployment(
            deployment_id=deployment_id
        )

        result = await load_flow_from_flow_run(flow_run, ignore_storage=True)

        assert result == pretend_flow
        run_steps.assert_not_awaited()
        load_flow_from_entrypoint.assert_called_once_with(
            "my.module.pretend_flow", use_placeholder_flow=True
        )

    async def test_load_flow_from_non_flow_func(
        self, prefect_client: "PrefectClient", monkeypatch
    ):
        def not_quite_a_flow():
            pass

        _load_flow_from_entrypoint = mock.Mock(side_effect=MissingFlowError)
        monkeypatch.setattr(
            "prefect.flows.load_flow_from_entrypoint",
            _load_flow_from_entrypoint,
        )

        _import_object = mock.Mock(return_value=not_quite_a_flow)
        monkeypatch.setattr(
            "prefect.flows.import_object",
            _import_object,
        )

        flow_id = await prefect_client.create_flow_from_name(not_quite_a_flow.__name__)

        deployment_id = await prefect_client.create_deployment(
            name="My Module Deployment",
            entrypoint="my_file.py:not_quite_a_flow",
            flow_id=flow_id,
        )

        flow_run = await prefect_client.create_flow_run_from_deployment(
            deployment_id=deployment_id
        )

        result = await load_flow_from_flow_run(flow_run)

        assert isinstance(result, Flow)
        assert result.fn == not_quite_a_flow


class TestTransactions:
    def test_grouped_rollback_behavior(self):
        data1, data2 = {}, {}

        @task
        def task1():
            pass

        @task1.on_rollback
        def rollback(txn):
            data1["called"] = True

        @task
        def task2():
            pass

        @task2.on_rollback
        def rollback2(txn):
            data2["called"] = True

        @flow
        def main():
            with transaction():
                task1()
                task2()
                raise ValueError("oopsie")

        main(return_state=True)

        assert data2["called"] is True
        assert data1["called"] is True

    def test_isolated_shared_state_on_txn_between_tasks(self):
        data1, data2 = {}, {}

        @task
        def task1():
            get_transaction().set("task", 1)

        @task1.on_rollback
        def rollback(txn):
            data1["hook"] = txn.get("task")

        @task
        def task2():
            get_transaction().set("task", 2)

        @task2.on_rollback
        def rollback2(txn):
            data2["hook"] = txn.get("task")

        @flow
        def main():
            with transaction():
                task1()
                task2()
                raise ValueError("oopsie")

        main(return_state=True)

        assert data2["hook"] == 2
        assert data1["hook"] == 1

    def test_task_failure_causes_previous_to_rollback(self):
        data1, data2 = {}, {}

        @task
        def task1():
            pass

        @task1.on_rollback
        def rollback(txn):
            data1["called"] = True

        @task
        def task2():
            raise RuntimeError("oopsie")

        @task2.on_rollback
        def rollback2(txn):
            data2["called"] = True

        @flow
        def main():
            with transaction():
                task1()
                task2()

        main(return_state=True)

        assert "called" not in data2
        assert data1["called"] is True

    def test_task_doesnt_persist_prior_to_commit(self, tmp_path):
        result_storage = LocalFileSystem(basepath=tmp_path)
        result_storage.save("txn-results", _sync=True)

        @task(result_storage=result_storage, result_storage_key="task1-result")
        def task1():
            pass

        @task(result_storage=result_storage, result_storage_key="task2-result")
        def task2():
            raise RuntimeError("oopsie")

        @flow
        def main():
            with transaction():
                task1()
                task2()

        main(return_state=True)

        with pytest.raises(ValueError, match="does not exist"):
            result_storage.read_path("task1-result", _sync=True)

    def test_task_persists_only_at_commit(self, tmp_path):
        result_storage = LocalFileSystem(basepath=tmp_path)
        result_storage.save("moar-results", _sync=True)

        @task(
            result_storage=result_storage,
            result_storage_key="task1-result-A",
            persist_result=True,
        )
        def task1():
            return dict(some="data")

        @task(
            result_storage=result_storage,
            result_storage_key="task2-result-B",
            persist_result=True,
        )
        def task2():
            pass

        @flow
        def main():
            retval = None

            with transaction():
                task1()

                try:
                    result_storage.read_path("task1-result-A", _sync=True)
                except ValueError as exc:
                    retval = exc

                task2()

            return retval

        val = main()

        assert isinstance(val, ValueError)
        assert "does not exist" in str(val)
        content = result_storage.read_path("task1-result-A", _sync=True)
        record = ResultRecord.deserialize(content)
        assert record.result == {"some": "data"}

    def test_commit_isnt_called_on_rollback(self):
        data = {}

        @task
        def task1():
            pass

        @task1.on_commit
        def rollback(txn):
            data["called"] = True

        @task
        def task2():
            raise ValueError("oopsie")

        @flow
        def main():
            with transaction(None):
                task1()
                task2()

        main(return_state=True)

        assert data == {}


class TestLoadFlowArgumentFromEntrypoint:
    def test_async_flow_decorator_argument_preserves_source_order(self, tmp_path: Path):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow

                names = iter(["first", "second"])

                @flow(name=next(names))
                async def sample():
                    pass

                async def helper(y=next(names)):
                    return y
                """
            )
        )
        assert load_flow_arguments_from_entrypoint(f"{path}:sample")["name"] == "first"

    @pytest.mark.parametrize("names", ["['first']", "['first', 'second']"])
    def test_async_flow_decorator_argument_is_evaluated_once(
        self, tmp_path: Path, names: str
    ):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                f"""
                from prefect import flow

                names = iter({names})

                @flow(name=next(names))
                async def sample():
                    pass
                """
            )
        )

        assert load_flow_arguments_from_entrypoint(f"{path}:sample")["name"] == "first"

    def test_async_flow_decorator_argument_before_later_assignment(
        self, tmp_path: Path
    ):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow

                flow_name = "first"

                @flow(name=flow_name)
                async def sample():
                    pass

                flow_name: str = "second"
                """
            )
        )
        assert load_flow_arguments_from_entrypoint(f"{path}:sample")["name"] == "first"

    def test_dynamic_arguments_share_one_namespace(self, tmp_path: Path):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow
                from uuid import uuid4

                version = str(uuid4())

                @flow(name=f"report-{version}", version=version)
                def report():
                    pass
                """
            )
        )
        arguments = load_flow_arguments_from_entrypoint(f"{path}:report")
        assert arguments["name"] == f"report-{arguments['version']}"

    def test_load_flow_name_from_entrypoint(self, tmp_path: Path):
        flow_source = dedent(
            """

        from prefect import flow

        @flow(name="My custom name")
        def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert result["name"] == "My custom name"

    def test_load_flow_name_from_entrypoint_no_name(self, tmp_path: Path):
        flow_source = dedent(
            """

        from prefect import flow

        @flow
        def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert result["name"] == "flow-function"

    def test_load_flow_name_from_entrypoint_dynamic_name_fstring(self, tmp_path: Path):
        flow_source = dedent(
            """

        from prefect import flow

        version = "1.0"

        @flow(name=f"flow-function-{version}")
        def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert result["name"] == "flow-function-1.0"

    def test_load_flow_name_from_entrypoint_dyanmic_name_function(self, tmp_path: Path):
        flow_source = dedent(
            """

        from prefect import flow

        def get_name():
            return "from-a-function"

        @flow(name=get_name())
        def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert result["name"] == "from-a-function"

    def test_load_flow_name_from_entrypoint_dynamic_name_depends_on_missing_import(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        flow_source = dedent(
            """

        from prefect import flow

        from non_existent import get_name

        @flow(name=get_name())
        def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert result["name"] == "flow-function"
        assert "Failed to parse @flow argument: `name=get_name()`" in caplog.text

    def test_load_flow_name_from_entrypoint_dynamic_name_fstring_multiline(
        self, tmp_path: Path
    ):
        flow_source = dedent(
            """

        from prefect import flow

        flow_base_name = "flow-function"
        version = "1.0"

        @flow(
            name=(
                f"{flow_base_name}-"
                f"{version}"
            )
        )
        def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert result["name"] == "flow-function-1.0"

    def test_load_async_flow_from_entrypoint_no_name(self, tmp_path: Path):
        flow_source = dedent(
            """
        from prefect import flow

        @flow
        async def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert result["name"] == "flow-function"

    def test_load_flow_description_from_entrypoint(self, tmp_path: Path):
        flow_source = dedent(
            """

        from prefect import flow

        @flow(description="My custom description")
        def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert result["description"] == "My custom description"

    def test_load_flow_description_from_entrypoint_no_description(self, tmp_path: Path):
        flow_source = dedent(
            """

        from prefect import flow

        @flow
        def flow_function(name: str) -> str:
            return name
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = load_flow_arguments_from_entrypoint(entrypoint)

        assert "description" not in result

    def test_load_no_flow(self, tmp_path: Path):
        flow_source = dedent(
            """

        from prefect import flow
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        with pytest.raises(ValueError, match="Could not find object"):
            load_flow_arguments_from_entrypoint(entrypoint)


class TestSafeLoadFlowFromEntrypoint:
    def test_async_entrypoint_preserves_postponed_annotation(self, tmp_path: Path):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from __future__ import annotations

                from prefect import flow
                from pydantic import BaseModel

                @flow
                async def sample(x: Later):
                    return x

                class Later(BaseModel):
                    value: int
                """
            )
        )
        result = safe_load_flow_from_entrypoint(f"{path}:sample")
        assert result is not None
        assert result.parameters.properties["x"]["$ref"] == "#/definitions/Later"

    async def test_async_entrypoint_preserves_default_order(self, tmp_path: Path):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow

                values = iter([10, 20])

                @flow
                async def sample(x: int = next(values)):
                    return (x, await helper())

                async def helper(y=next(values)):
                    return y
                """
            )
        )
        result = safe_load_flow_from_entrypoint(f"{path}:sample")
        assert result is not None
        assert result.parameters.properties["x"]["default"] == 10
        assert await result.fn() == (10, 20)

    async def test_async_entrypoint_preserves_default_before_later_assignment(
        self, tmp_path: Path
    ):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow

                size = 10

                @flow
                async def sample(x: int = size):
                    return x

                size: int = 20
                """
            )
        )
        result = safe_load_flow_from_entrypoint(f"{path}:sample")
        assert result is not None
        assert result.parameters.properties["x"]["default"] == 10
        assert await result.fn() == 10

    def test_decorator_arguments_are_evaluated_before_defaults(self, tmp_path: Path):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow
                from missing_dependency import missing

                version = "old"

                @flow(version=(version := "new"))
                async def sample(x: str = version):
                    return x
                """
            )
        )
        result = safe_load_flow_from_entrypoint(f"{path}:sample")
        assert result is not None
        assert result.parameters.properties["x"]["default"] == "new"

    def test_default_initializes_return_annotation(self, tmp_path: Path):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow
                from missing_dependency import missing

                @flow
                async def sample(x=(Result := str)("value")) -> Result:
                    return x
                """
            )
        )
        result = safe_load_flow_from_entrypoint(f"{path}:sample")
        assert result is not None
        assert result.fn.__annotations__["return"] == "Result"

    async def test_async_entrypoint_loads_async_helpers_and_annotated_assignments(
        self, tmp_path: Path
    ):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow
                from missing_dependency import missing

                label: str = "value"

                async def helper(value):
                    return value.upper()

                @flow
                async def sample(x=label) -> str:
                    return await helper(x)
                """
            )
        )
        result = safe_load_flow_from_entrypoint(f"{path}:sample")
        assert result is not None
        assert result.fn.__annotations__["return"] == "str"
        assert await result.fn() == "VALUE"

    @pytest.mark.skipif(
        sys.version_info >= (3, 14), reason="Requires eager annotations"
    )
    def test_unavailable_assignment_in_return_annotation(self, tmp_path: Path):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                """
                from prefect import flow
                from missing_dependency import missing

                @flow
                async def sample(x: str = "value") -> (Result := missing):
                    return x
                """
            )
        )
        result = safe_load_flow_from_entrypoint(f"{path}:sample")
        assert result is not None
        assert "return" not in result.fn.__annotations__
        assert result.parameters.properties["x"]["default"] == "value"

    @pytest.mark.parametrize("prefix", ["", "async "])
    async def test_reuses_computed_defaults_after_missing_import(
        self, tmp_path: Path, prefix: str
    ):
        path = tmp_path / "flow.py"
        path.write_text(
            dedent(
                f"""
                from prefect import flow
                from missing_dependency import missing

                calls = []

                def make_default(label):
                    calls.append(label)
                    return [label]

                @flow
                {prefix}def sample(x=missing, y=make_default("y"), *, z=make_default("z")):
                    return x, y, z, calls
                """
            )
        )
        result = safe_load_flow_from_entrypoint(f"{path}:sample")
        assert result is not None
        values = result.fn()
        if prefix:
            values = await values
        assert values == (None, ["y"], ["z"], ["y", "z"])

    def test_flow_not_found(self, tmp_path: Path):
        source_code = dedent(
            """
        from prefect import flow

        @flow
        def f():
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)

        with pytest.raises(ValueError):
            safe_load_flow_from_entrypoint(f"{tmp_path}/test.py:g")

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename",
        [
            (
                '''
                from prefect import flow

                @flow(name="My custom name")
                def flow_function(name: str) -> str:
                    """
                    My docstring

                    Args:
                        name (str): A name
                    """
                    return name
                ''',
                "flow_function",
            ),
            (
                '''
                from prefect import flow

                class ClassName:               
                    @flow(name="My custom name")
                    @staticmethod
                    def flow_method(name: str) -> str:
                        """
                        My docstring

                        Args:
                            name (str): A name
                        """
                        return name
                ''',
                "ClassName.flow_method",
            ),
            (
                '''
                from prefect import flow

                class ClassName:               
                    @flow(name="My custom name")
                    @classmethod
                    def flow_method(cls, name: str) -> str:
                        """
                        My docstring

                        Args:
                            name (str): A name
                        """
                        return name
                ''',
                "ClassName.flow_method",
            ),
        ],
    )
    def test_basic_operation(
        self, tmp_path: Path, source_code: str, entrypoint_without_filename: str
    ):
        tmp_path.joinpath("flow.py").write_text(dedent(source_code))

        entrypoint = f"{tmp_path.joinpath('flow.py')}:{entrypoint_without_filename}"

        result = safe_load_flow_from_entrypoint(entrypoint)

        assert result is not None
        assert isinstance(result, Flow)
        assert result.name == "My custom name"
        assert result("marvin") == "marvin"
        assert result.__doc__ is not None
        assert "My docstring" in result.__doc__
        assert "Args:" in result.__doc__
        assert "name (str): A name" in result.__doc__

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename, expected_parameter_schema",
        [
            (
                """
                from prefect import flow

                @flow
                def flow_function(name: str) -> str:
                    return name
                """,
                "flow_function",
                {
                    "definitions": {},
                    "properties": {
                        "name": {"position": 0, "title": "name", "type": "string"}
                    },
                    "required": ["name"],
                    "title": "Parameters",
                    "type": "object",
                },
            ),
            (
                """
                from prefect import flow

                class ClassName:               
                    @flow
                    @staticmethod
                    def flow_method(name: str) -> str:
                        return name
                """,
                "ClassName.flow_method",
                {
                    "definitions": {},
                    "properties": {
                        "name": {"position": 0, "title": "name", "type": "string"}
                    },
                    "required": ["name"],
                    "title": "Parameters",
                    "type": "object",
                },
            ),
            (
                """
                from prefect import flow

                class ClassName:               
                    @flow
                    @classmethod
                    def flow_method(cls, name: str) -> str:
                        return name
                """,
                "ClassName.flow_method",
                {
                    "definitions": {},
                    "properties": {
                        "name": {"position": 1, "title": "name", "type": "string"},
                    },
                    "required": ["name"],
                    "title": "Parameters",
                    "type": "object",
                },
            ),
        ],
    )
    def test_get_parameter_schema_from_safe_loaded_flow(
        self,
        tmp_path: Path,
        source_code: str,
        entrypoint_without_filename: str,
        expected_parameter_schema: Dict[str, Any],
    ):
        tmp_path.joinpath("flow.py").write_text(dedent(source_code))

        entrypoint = f"{tmp_path.joinpath('flow.py')}:{entrypoint_without_filename}"

        result = safe_load_flow_from_entrypoint(entrypoint)

        assert result is not None
        assert parameter_schema(result).model_dump() == expected_parameter_schema

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename, expected_name",
        [
            # from function
            (
                """
                from prefect import flow

                def get_name():
                    return "from-a-function"

                @flow(name=get_name())
                def flow_function(name: str) -> str:
                    return name
                """,
                "flow_function",
                "from-a-function",
            ),
            (
                """
                from prefect import flow

                def get_name():
                    return "from-a-function"

                class ClassName:
                    @flow(name=get_name())
                    @staticmethod 
                    def flow_method(name: str) -> str:
                        return name
                """,
                "ClassName.flow_method",
                "from-a-function",
            ),
            (
                """
                from prefect import flow

                def get_name():
                    return "from-a-function"

                class ClassName:
                    @flow(name=get_name())
                    @classmethod 
                    def flow_method(cls, name: str) -> str:
                        return name
                """,
                "ClassName.flow_method",
                "from-a-function",
            ),
            # fstring
            (
                """
                from prefect import flow

                version = "1.0"

                @flow(name=f"flow-function-{version}")
                def flow_function(name: str) -> str:
                    return name
                """,
                "flow_function",
                "flow-function-1.0",
            ),
            (
                """
                from prefect import flow

                version = "1.0"
                class ClassName:
                    @flow(name=f"flow-function-{version}")
                    @staticmethod  
                    def flow_method(name: str) -> str:
                        return name
                """,
                "ClassName.flow_method",
                "flow-function-1.0",
            ),
            (
                """
                from prefect import flow

                version = "1.0"
                class ClassName:
                    @flow(name=f"flow-function-{version}")
                    @classmethod  
                    def flow_method(cls, name: str) -> str:
                        return name
                """,
                "ClassName.flow_method",
                "flow-function-1.0",
            ),
        ],
    )
    def test_dynamic_name(
        self,
        tmp_path: Path,
        source_code: str,
        entrypoint_without_filename: str,
        expected_name: str,
    ):
        tmp_path.joinpath("flow.py").write_text(dedent(source_code))

        entrypoint = f"{tmp_path.joinpath('flow.py')}:{entrypoint_without_filename}"

        result = safe_load_flow_from_entrypoint(entrypoint)

        assert result is not None
        assert result.name == expected_name

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename",
        [
            (
                """
                from prefect import flow

                from non_existent import get_name

                @flow(name=get_name())
                def flow_function(name: str) -> str:
                    return name
                """,
                "flow_function",
            ),
            (
                """
                from prefect import flow

                from non_existent import get_name

                class ClassName:
                    @flow(name=get_name())
                    @staticmethod
                    def flow_method(name: str) -> str:
                        return name
                """,
                "ClassName.flow_method",
            ),
        ],
    )
    def test_dynamic_name_depends_on_missing_import(
        self, tmp_path: Path, source_code: str, entrypoint_without_filename: str
    ):
        tmp_path.joinpath("flow.py").write_text(dedent(source_code))

        entrypoint = f"{tmp_path.joinpath('flow.py')}:{entrypoint_without_filename}"

        result = safe_load_flow_from_entrypoint(entrypoint)

        # We expect this to be None because the flow function cannot be loaded
        assert result is None

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename",
        [
            (
                """
                import datetime
                from prefect import flow
                from prefect.types import DateTime
                from zoneinfo import ZoneInfo

                @flow
                def flow_function(
                    x: datetime.datetime,
                    y: DateTime = DateTime(2025, 1, 1, tzinfo=ZoneInfo("UTC")),
                    z: datetime.timedelta = datetime.timedelta(seconds=5),
                ):
                    return x, y, z
                """,
                "flow_function",
            ),
            (
                """
                import datetime
                from prefect import flow
                from prefect.types import DateTime
                from zoneinfo import ZoneInfo

                class ClassName:            
                    @flow
                    @staticmethod
                    def flow_method(
                        x: datetime.datetime,
                        y: DateTime = DateTime(2025, 1, 1, tzinfo=ZoneInfo("UTC")),
                        z: datetime.timedelta = datetime.timedelta(seconds=5),
                    ):
                        return x, y, z
                """,
                "ClassName.flow_method",
            ),
            (
                """
                import datetime
                from prefect import flow
                from prefect.types import DateTime
                from zoneinfo import ZoneInfo

                class ClassName:            
                    @flow
                    @classmethod
                    def flow_method(
                        cls,
                        x: datetime.datetime,
                        y: DateTime = DateTime(2025, 1, 1, tzinfo=ZoneInfo("UTC")),
                        z: datetime.timedelta = datetime.timedelta(seconds=5),
                    ):
                        return x, y, z
                """,
                "ClassName.flow_method",
            ),
        ],
    )
    def test_annotations_and_defaults_rely_on_imports(
        self, tmp_path: Path, source_code: str, entrypoint_without_filename: str
    ):
        tmp_path.joinpath("test.py").write_text(dedent(source_code))
        result = safe_load_flow_from_entrypoint(
            f"{tmp_path}/test.py:{entrypoint_without_filename}"
        )
        assert result is not None
        assert result(datetime.datetime(2025, 1, 1)) == (
            datetime.datetime(2025, 1, 1),
            DateTime(2025, 1, 1, tzinfo=ZoneInfo("UTC")),
            datetime.timedelta(seconds=5),
        )

    def test_annotations_rely_on_missing_import(self, tmp_path: Path):
        """
        This test ensures missing types for annotations are handled gracefully
        for all argument types (positional-only, positional-or-keyword,
        keyword-only, varargs, and varkwargs).
        """
        flow_source = dedent(
            """

        from prefect import flow
        from typing import Dict, Tuple

        from non_existent import Type1, Type2, Type3, Type4, Type5

        @flow
        def flow_function(x: Type1, /, y: Type2, *args: Type4, z: Type3, **kwargs: Type5) -> str:
            return x, y, z, args, kwargs
        """
        )

        tmp_path.joinpath("flow.py").write_text(flow_source)

        entrypoint = f"{tmp_path.joinpath('flow.py')}:flow_function"

        result = safe_load_flow_from_entrypoint(entrypoint)
        assert result is not None
        assert result(1, 2, 4, z=3, a=5) == (1, 2, 3, (4,), {"a": 5})

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename",
        [
            (
                """
                from prefect import flow

                from non_existent import DEFAULT_NAME, DEFAULT_AGE

                @flow
                def flow_function(name = DEFAULT_NAME, age = DEFAULT_AGE) -> str:
                    return name, age
                """,
                "flow_function",
            ),
            pytest.param(
                """
                from prefect import flow

                from non_existent import DEFAULT_NAME, DEFAULT_AGE

                class ClassName:
                    @flow
                    @staticmethod
                    def flow_method(name = DEFAULT_NAME, age = DEFAULT_AGE) -> str:
                        return name, age
                """,
                "ClassName.flow_method",
                marks=pytest.mark.skipif(
                    sys.version_info < (3, 12),
                    reason="static methods from __dict__ are only callable directly on Python 3.12+",
                ),
            ),
        ],
    )
    def test_defaults_rely_on_missing_import(
        self, tmp_path: Path, source_code: str, entrypoint_without_filename: str
    ):
        tmp_path.joinpath("flow.py").write_text(dedent(source_code))

        entrypoint = f"{tmp_path.joinpath('flow.py')}:{entrypoint_without_filename}"

        result = safe_load_flow_from_entrypoint(entrypoint)
        assert result is not None
        assert result() == (None, None)

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename",
        [
            (
                """
                from enum import Enum
                from prefect import flow

                class Color(Enum):
                    RED = "RED"
                    GREEN = "GREEN"
                    BLUE = "BLUE"

                @flow
                def flow_function(x: Color = Color.RED):
                    return x
                """,
                "flow_function",
            ),
            (
                """
                from enum import Enum
                from prefect import flow

                class Color(Enum):
                    RED = "RED"
                    GREEN = "GREEN"
                    BLUE = "BLUE"
                
                class ClassName:
                    @flow
                    @staticmethod
                    def flow_method(x: Color = Color.RED):
                        return x
                """,
                "ClassName.flow_method",
            ),
            (
                """
                from enum import Enum
                from prefect import flow

                class Color(Enum):
                    RED = "RED"
                    GREEN = "GREEN"
                    BLUE = "BLUE"
                
                class ClassName:
                    @flow
                    @classmethod
                    def flow_method(cls, x: Color = Color.RED):
                        return x
                """,
                "ClassName.flow_method",
            ),
        ],
    )
    def test_function_with_enum_argument(
        self, tmp_path: Path, source_code: str, entrypoint_without_filename: str
    ):
        class Color(enum.Enum):
            RED = "RED"
            GREEN = "GREEN"
            BLUE = "BLUE"

        tmp_path.joinpath("test.py").write_text(dedent(source_code))

        entrypoint = f"{tmp_path.joinpath('test.py')}:{entrypoint_without_filename}"

        result = safe_load_flow_from_entrypoint(entrypoint)
        assert result is not None
        assert result().value == Color.RED.value

    def test_handles_dynamically_created_models(self, tmp_path: Path):
        source_code = dedent(
            """
            from typing import Optional
            from prefect import flow
            from pydantic import BaseModel, create_model, Field


            def get_model() -> BaseModel:
                return create_model(
                    "MyModel",
                    param=(
                        int,
                        Field(
                            title="param",
                            default=1,
                        ),
                    ),
                )


            MyModel = get_model()


            @flow
            def f(
                param: Optional[MyModel] = None,
            ) -> None:
                return MyModel()
            """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        entrypoint = f"{tmp_path.joinpath('test.py')}:f"

        result = safe_load_flow_from_entrypoint(entrypoint)
        assert result is not None
        assert result().param == 1

    @pytest.mark.parametrize(
        "source_code, entrypoint_without_filename",
        [
            (
                """
                from not_a_module import not_a_function

                from prefect import flow

                @flow(description="Says woof!")
                def dog():
                    return not_a_function('dog')
                    """,
                "dog",
            ),
            (
                """
                from not_a_module import not_a_function

                from prefect import flow
                class Dog:
                    @flow(description="Says woof!")
                    @staticmethod
                    def dog():
                        return not_a_function('dog')
                """,
                "Dog.dog",
            ),
            (
                """
                from not_a_module import not_a_function

                from prefect import flow
                class Dog:
                    @flow(description="Says woof!")
                    @classmethod
                    def dog(cls):
                        return not_a_function('dog')
                """,
                "Dog.dog",
            ),
        ],
    )
    def test_raises_name_error_when_loaded_flow_cannot_run(
        self, tmp_path, source_code: str, entrypoint_without_filename: str
    ):
        tmp_path.joinpath("test.py").write_text(dedent(source_code))
        entrypoint = f"{tmp_path.joinpath('test.py')}:{entrypoint_without_filename}"

        with pytest.raises(NameError, match="name 'not_a_function' is not defined"):
            safe_load_flow_from_entrypoint(entrypoint)()


class TestDeeplyNestedFlows:
    async def test_async_flow_inside_mapped_async_tasks(self):
        """this is a regression test for https://github.com/PrefectHQ/prefect/issues/17710"""

        @flow
        async def identity(item: int):
            return item

        @task
        async def async_task(item: int):
            return await identity(item)

        @flow
        async def async_flow():
            return async_task.map([1, 2, 3]).result()

        result = await async_flow()
        assert result == [1, 2, 3]
