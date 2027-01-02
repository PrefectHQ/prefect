"""
Interface and implementations of the Ray Task Runner.
[Task Runners](https://www.prefect.io/docs/v3/concepts/task-runners)
in Prefect are responsible for managing the execution of Prefect task runs.
Generally speaking, users are not expected to interact with
task runners outside of configuring and initializing them for a flow.

Example:
    ```python
    import time

    from prefect import flow, task

    @task
    def shout(number):
        time.sleep(0.5)
        print(f"#{number}")

    @flow
    def count_to(highest_number):
        for number in range(highest_number):
            shout.submit(number)

    if __name__ == "__main__":
        count_to(10)

    # outputs
    #0
    #1
    #2
    #3
    #4
    #5
    #6
    #7
    #8
    #9
    ```

    Switching to a `RayTaskRunner`:
    ```python
    import time

    from prefect import flow, task
    from prefect_ray import RayTaskRunner

    @task
    def shout(number):
        time.sleep(0.5)
        print(f"#{number}")

    @flow(task_runner=RayTaskRunner)
    def count_to(highest_number):
        shout.map(range(highest_number)).wait()

    if __name__ == "__main__":
        count_to(10)

    # outputs
    #3
    #7
    #2
    #6
    #4
    #0
    #1
    #5
    #8
    #9
    ```
"""

from __future__ import annotations

import asyncio  # noqa: I001
import inspect
from collections.abc import Mapping
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Coroutine,
    Iterable,
    Optional,
    TypeVar,
    overload,
)
from uuid import UUID, uuid4

from pydantic import AliasChoices, AliasPath
from typing_extensions import ParamSpec, Self

from prefect.client.schemas.objects import RunInput
from prefect.context import serialize_context
from prefect.futures import PrefectFuture, PrefectFutureList, PrefectWrappedFuture
from prefect.logging.loggers import get_logger
from prefect.settings import Settings
from prefect.settings.base import PrefectBaseSettings
from prefect.settings.sources import EnvFilterSettingsSource
from prefect.states import State, exception_to_crashed_state
from prefect.task_engine import run_task_async, run_task_sync
from prefect.task_runners import TaskRunner
from prefect.tasks import Task
from prefect.utilities.asyncutils import run_coro_as_sync
from prefect.utilities.collections import visit_collection
from prefect.utilities.engine import collect_task_run_inputs_sync
from prefect.utilities.importtools import lazy_import
from prefect_ray.context import RemoteOptionsContext

if TYPE_CHECKING:
    import ray

ray = lazy_import("ray")

logger = get_logger(__name__)

P = ParamSpec("P")
T = TypeVar("T")
F = TypeVar("F", bound=PrefectFuture[Any])
R = TypeVar("R")


class _MappingEnvFilterSettingsSource(EnvFilterSettingsSource):
    """`EnvFilterSettingsSource` reading from an explicit env-var mapping."""

    def __init__(
        self,
        settings_cls: type[PrefectBaseSettings],
        env_vars: Mapping[str, str],
        **kwargs: Any,
    ) -> None:
        self._mapping_env_vars = env_vars
        super().__init__(settings_cls, **kwargs)

    def _load_env_vars(self) -> Mapping[str, str | None]:
        return {
            (k if self.case_sensitive else k.lower()): v
            for k, v in self._mapping_env_vars.items()
        }


def _merge_settings_dict(
    settings_cls: type[PrefectBaseSettings],
    base: Mapping[str, Any],
    overrides: Mapping[str, Any],
) -> dict[str, Any]:
    """Recursively merge `PrefectBaseSettings` groups while replacing leaf values."""
    merged = dict(base)
    for key, value in overrides.items():
        field = settings_cls.model_fields.get(key)
        if (
            field is not None
            and inspect.isclass(field.annotation)
            and issubclass(field.annotation, PrefectBaseSettings)
            and isinstance(value, Mapping)
        ):
            existing = merged.get(key)
            merged[key] = _merge_settings_dict(
                field.annotation,
                existing if isinstance(existing, Mapping) else {},
                value,
            )
        else:
            merged[key] = value
    return merged


def _read_runtime_env_settings(
    settings_cls: type[PrefectBaseSettings],
    env_vars: Mapping[str, str],
) -> dict[str, Any]:
    """Parse `env_vars` using Prefect's `EnvFilterSettingsSource`."""
    env_filter: set[str] = set()
    for field_name, field in settings_cls.model_fields.items():
        if isinstance(field.validation_alias, AliasChoices):
            for alias in field.validation_alias.choices:
                if (
                    isinstance(alias, AliasPath)
                    and len(alias.path) > 0
                    and isinstance(alias.path[0], str)
                ):
                    env_filter.add(alias.path[0])
        env_filter.add(field_name)

    source = _MappingEnvFilterSettingsSource(
        settings_cls,
        env_vars=env_vars,
        case_sensitive=settings_cls.model_config.get("case_sensitive"),
        env_prefix=settings_cls.model_config.get("env_prefix"),
        env_nested_delimiter=settings_cls.model_config.get("env_nested_delimiter"),
        env_ignore_empty=settings_cls.model_config.get("env_ignore_empty"),
        env_parse_none_str=settings_cls.model_config.get("env_parse_none_str"),
        env_parse_enums=settings_cls.model_config.get("env_parse_enums"),
        env_filter=list(env_filter),
    )
    data = source()
    if settings_cls is Settings and hasattr(
        Settings, "_hoist_legacy_experiments_plugins"
    ):
        data = Settings._hoist_legacy_experiments_plugins(data)

    for field_name, field in settings_cls.model_fields.items():
        if inspect.isclass(field.annotation) and issubclass(
            field.annotation, PrefectBaseSettings
        ):
            child = _read_runtime_env_settings(field.annotation, env_vars)
            if child:
                existing = data.get(field_name)
                if isinstance(existing, Mapping):
                    data[field_name] = _merge_settings_dict(
                        field.annotation, child, existing
                    )
                else:
                    data[field_name] = child
    return data


class PrefectRayFuture(PrefectWrappedFuture[R, "ray.ObjectRef"]):
    def wait(self, timeout: float | None = None) -> None:
        try:
            result = ray.get(self.wrapped_future, timeout=timeout)
        except ray.exceptions.GetTimeoutError:
            return
        except Exception as exc:
            result = run_coro_as_sync(exception_to_crashed_state(exc))
        if isinstance(result, State):
            self._final_state = result

    def result(
        self,
        timeout: float | None = None,
        raise_on_failure: bool = True,
    ) -> R:
        if not self._final_state:
            try:
                object_ref_result = ray.get(self.wrapped_future, timeout=timeout)
            except ray.exceptions.GetTimeoutError as exc:
                raise TimeoutError(
                    f"Task run {self.task_run_id} did not complete within {timeout} seconds"
                ) from exc

            if isinstance(object_ref_result, State):
                self._final_state = object_ref_result
            else:
                return object_ref_result

        _result = self._final_state.result(raise_on_failure=raise_on_failure)
        # state.result is a `sync_compatible` function that may or may not return an awaitable
        # depending on whether the parent frame is sync or not
        if asyncio.iscoroutine(_result):
            _result = run_coro_as_sync(_result)
        return _result

    def add_done_callback(self, fn: Callable[["PrefectRayFuture[R]"], Any]):
        if not self._final_state:

            def call_with_self(future: "PrefectRayFuture[R]"):
                """Call the callback with self as the argument, this is necessary to ensure we remove the future from the pending set"""
                fn(self)

            self._wrapped_future._on_completed(call_with_self)
            return
        fn(self)


class RayTaskRunner(TaskRunner[PrefectRayFuture[R]]):
    """
    A parallel task_runner that submits tasks to `ray`.
    By default, a temporary Ray cluster is created for the duration of the flow run.
    Alternatively, if you already have a `ray` instance running, you can provide
    the connection URL via the `address` kwarg.
    Args:
        address (string, optional): Address of a currently running `ray` instance; if
            one is not provided, a temporary instance will be created.
        init_kwargs (dict, optional): Additional kwargs to use when calling `ray.init`.
    Examples:
        Using a temporary local ray cluster:
        ```python
        from prefect import flow
        from prefect_ray.task_runners import RayTaskRunner

        @flow(task_runner=RayTaskRunner())
        def my_flow():
            ...
        ```
        Connecting to an existing ray instance:
        ```python
        RayTaskRunner(address="ray://<head_node_host>:10001")
        ```
    """

    def __init__(
        self,
        address: Optional[str] = None,
        init_kwargs: dict[str, Any] | None = None,
    ):
        # Store settings
        self.address = address
        self.init_kwargs = init_kwargs.copy() if init_kwargs else {}

        self.init_kwargs.setdefault("namespace", "prefect")

        # Runtime attributes
        self._ray_context = None
        self._owns_ray = False

        super().__init__()

    def duplicate(self):
        """
        Return a new instance of with the same settings as this one.
        """
        return type(self)(address=self.address, init_kwargs=self.init_kwargs)

    def __eq__(self, other: object) -> bool:
        """
        Check if an instance has the same settings as this task runner.
        """
        if isinstance(other, RayTaskRunner):
            return (
                self.address == other.address and self.init_kwargs == other.init_kwargs
            )
        else:
            return False

    @overload
    def submit(
        self,
        task: "Task[P, Coroutine[Any, Any, R]]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
        dependencies: dict[str, set[RunInput]] | None = None,
    ) -> PrefectRayFuture[R]: ...

    @overload
    def submit(
        self,
        task: "Task[P, R]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
        dependencies: dict[str, set[RunInput]] | None = None,
    ) -> PrefectRayFuture[R]: ...

    def submit(
        self,
        task: Task[P, R],
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
        dependencies: dict[str, set[RunInput]] | None = None,
    ):
        if not self._started:
            raise RuntimeError(
                "The task runner must be started before submitting work."
            )
        task_run_id = uuid4()
        task_inputs = {
            k: collect_task_run_inputs_sync(v, future_cls=PrefectRayFuture)
            for k, v in parameters.items()
        }
        remote_options = RemoteOptionsContext.get().current_remote_options
        context = serialize_context(
            asset_ctx_kwargs={
                "task": task,
                "task_run_id": task_run_id,
                "task_inputs": task_inputs,
                "copy_to_child_ctx": True,
            }
        )
        setting_updates = self._get_runtime_env_setting_updates(remote_options)
        if setting_updates:
            settings_context = context.get("settings_context")
            if isinstance(settings_context, dict) and isinstance(
                settings_context.get("settings"), dict
            ):
                settings_context["settings"] = _merge_settings_dict(
                    Settings, settings_context["settings"], setting_updates
                )

        parameters, upstream_ray_obj_refs = self._exchange_prefect_for_ray_futures(
            parameters
        )

        if remote_options:
            ray_decorator = ray.remote(**remote_options)
        else:
            ray_decorator = ray.remote

        object_ref = (
            ray_decorator(self._run_prefect_task)
            .options(name=task.name)
            .remote(
                *upstream_ray_obj_refs,
                task=task,
                task_run_id=task_run_id,
                parameters=parameters,
                wait_for=wait_for,
                dependencies=dependencies,
                context=context,
            )
        )
        return PrefectRayFuture[R](task_run_id=task_run_id, wrapped_future=object_ref)

    @overload
    def map(
        self,
        task: "Task[P, Coroutine[Any, Any, R]]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
    ) -> PrefectFutureList[PrefectRayFuture[R]]: ...

    @overload
    def map(
        self,
        task: "Task[Any, R]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
    ) -> PrefectFutureList[PrefectRayFuture[R]]: ...

    def map(
        self,
        task: "Task[P, R]",
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
    ) -> PrefectFutureList[PrefectRayFuture[R]]:
        return super().map(task, parameters, wait_for)

    def _get_runtime_env_setting_updates(
        self, remote_options: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Extract Prefect setting overrides configured in Ray `runtime_env.env_vars`."""
        sources: tuple[Mapping[str, Any], ...] = (
            (self.init_kwargs, remote_options or {})
            if self._owns_ray
            else (remote_options or {},)
        )
        env_vars: dict[str, str] = {}
        for source in sources:
            runtime_env = source.get("runtime_env")
            if not isinstance(runtime_env, Mapping):
                continue
            source_env_vars = runtime_env.get("env_vars")
            if not isinstance(source_env_vars, Mapping):
                continue
            for key, value in source_env_vars.items():
                if isinstance(key, str) and value is not None:
                    env_vars[key] = str(value)
        if not env_vars:
            return {}
        return _read_runtime_env_settings(Settings, env_vars)

    def _exchange_prefect_for_ray_futures(self, kwargs_prefect_futures: dict[str, Any]):
        """Exchanges Prefect futures for Ray futures."""

        upstream_ray_obj_refs: list[Any] = []

        def exchange_prefect_for_ray_future(expr: Any):
            """Exchanges Prefect future for Ray future."""
            if isinstance(expr, PrefectRayFuture):
                ray_future = expr.wrapped_future
                upstream_ray_obj_refs.append(ray_future)
                return ray_future
            return expr

        kwargs_ray_futures = visit_collection(
            kwargs_prefect_futures,
            visit_fn=exchange_prefect_for_ray_future,
            return_data=True,
        )

        return kwargs_ray_futures, upstream_ray_obj_refs

    @staticmethod
    def _run_prefect_task(
        *upstream_ray_obj_refs: Any,
        task: Task[P, R],
        task_run_id: UUID,
        context: dict[str, Any],
        parameters: dict[str, Any],
        wait_for: Iterable[PrefectFuture[Any]] | None = None,
        dependencies: dict[str, set[RunInput]] | None = None,
    ) -> Any:
        """Resolves Ray futures before calling the actual Prefect task function.

        Passing upstream_ray_obj_refs directly as args enables Ray to wait for
        upstream tasks before running this remote function.
        This variable is otherwise unused as the ray object refs are also
        contained in parameters.
        """

        # Resolve Ray futures to ensure that the task function receives the actual values
        def resolve_ray_future(expr: Any):
            """Resolves Ray future."""
            if isinstance(expr, ray.ObjectRef):
                return ray.get(expr)
            return expr

        parameters = visit_collection(
            parameters, visit_fn=resolve_ray_future, return_data=True
        )

        run_task_kwargs: dict[str, Any] = {
            "task": task,
            "task_run_id": task_run_id,
            "parameters": parameters,
            "wait_for": wait_for,
            "dependencies": dependencies,
            "context": context,
            "return_type": "state",
        }

        # Ray does not support the submission of async functions and we must create a
        # sync entrypoint
        if task.isasync:
            return asyncio.run(run_task_async(**run_task_kwargs))
        else:
            return run_task_sync(**run_task_kwargs)

    def __enter__(self) -> Self:
        super().__enter__()

        if ray.is_initialized():
            self._owns_ray = False
            self.logger.debug(
                "Local Ray instance is already initialized. "
                "Using existing local instance."
            )
            return self
        elif self.address and self.address != "auto":
            self.logger.info(
                f"Connecting to an existing Ray instance at {self.address}"
            )
            init_args = (self.address,)
        else:
            self.logger.info("Creating a local Ray instance")
            init_args = ()

        self._owns_ray = True
        self._ray_context = ray.init(*init_args, **self.init_kwargs)
        dashboard_url = getattr(self._ray_context, "dashboard_url", None)

        # Display some information about the cluster
        nodes = ray.nodes()
        living_nodes = [node for node in nodes if node.get("alive")]
        self.logger.info(f"Using Ray cluster with {len(living_nodes)} nodes.")

        if dashboard_url:
            self.logger.info(
                f"The Ray UI is available at {dashboard_url}",
            )

        return self

    def __exit__(self, *exc_info: Any):
        """
        Shuts down the Ray cluster if this task runner created it.
        """
        if self._owns_ray and ray.get_runtime_context().worker.mode == 0:
            self.logger.debug("Shutting down Ray driver...")
            ray.shutdown()
        super().__exit__(*exc_info)
