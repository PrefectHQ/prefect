import asyncio
import inspect
import threading
from collections.abc import Coroutine, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import TYPE_CHECKING, Any, Callable, Optional, TypeVar, Union, cast

from typing_extensions import ParamSpec

if TYPE_CHECKING:
    from prefect.flows import Flow
    from prefect.tasks import Task

R = TypeVar("R")
P = ParamSpec("P")

_ExecutionIdentity = tuple[
    int,
    Optional[asyncio.AbstractEventLoop],
    Optional[asyncio.Task[Any]],
]


class _SyncCallScope:
    __slots__ = ("identity",)

    def __init__(self, identity: _ExecutionIdentity) -> None:
        self.identity: Optional[_ExecutionIdentity] = identity


_SYNC_CALL_SCOPE: ContextVar[Optional[_SyncCallScope]] = ContextVar(
    "prefect_sync_call_scope", default=None
)


def _current_execution_identity() -> _ExecutionIdentity:
    thread_id = threading.get_ident()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return (thread_id, None, None)
    return (thread_id, loop, asyncio.current_task(loop))


def is_in_sync_call_scope() -> bool:
    """
    Returns True if executing directly within a `sync_call_scope` on the same
    thread, event loop, and asyncio task (excluding coroutines or callbacks
    spawned from within that scope).
    """
    scope = _SYNC_CALL_SCOPE.get()
    return (
        scope is not None
        and scope.identity is not None
        and scope.identity == _current_execution_identity()
    )


@contextmanager
def sync_call_scope() -> Generator[None, None, None]:
    """
    Mark the current synchronous call stack so dual sync/async APIs
    (`async_dispatch` and `sync_compatible`) execute synchronously even when
    an enclosing run context or event loop is async.

    Coroutines spawned from within the scope run with a different execution
    identity and are unaffected.
    """
    scope = _SyncCallScope(_current_execution_identity())
    token = _SYNC_CALL_SCOPE.set(scope)
    try:
        yield
    finally:
        scope.identity = None
        _SYNC_CALL_SCOPE.reset(token)


def is_in_async_context() -> bool:
    """
    Returns True if called from within an async context.

    An async context is one of:
        - a coroutine
        - a running event loop
        - a task or flow that is async
    """
    from prefect.context import get_run_context
    from prefect.exceptions import MissingContextError

    try:
        run_ctx = get_run_context()
        parent_obj = getattr(run_ctx, "task", None)
        if not parent_obj:
            parent_obj = getattr(run_ctx, "flow", None)
        return getattr(parent_obj, "isasync", True)
    except MissingContextError:
        # not in an execution context, make best effort to
        # decide whether to syncify
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False


def _is_acceptable_callable(
    obj: Union[
        Callable[P, R], "Flow[P, R]", "Task[P, R]", "classmethod[type[Any], P, R]"
    ],
) -> bool:
    if inspect.iscoroutinefunction(obj):
        return True

    # Check if a task or flow. Need to avoid importing `Task` or `Flow` here
    # due to circular imports.
    if (fn := getattr(obj, "fn", None)) and inspect.iscoroutinefunction(fn):
        return True

    if isinstance(obj, classmethod) and inspect.iscoroutinefunction(obj.__func__):
        return True

    return False


def async_dispatch(
    async_impl: Union[
        Callable[P, Coroutine[Any, Any, R]],
        "classmethod[type[Any], P, Coroutine[Any, Any, R]]",
    ],
) -> Callable[[Callable[P, R]], Callable[P, Union[R, Coroutine[Any, Any, R]]]]:
    """
    Decorator that dispatches to either sync or async implementation based on context.

    Args:
        async_impl: The async implementation to dispatch to when in async context
    """
    if not _is_acceptable_callable(async_impl):
        raise TypeError("async_impl must be an async function")
    if isinstance(async_impl, classmethod):
        async_impl = cast(Callable[P, Coroutine[Any, Any, R]], async_impl.__func__)

    def decorator(
        sync_fn: Callable[P, R],
    ) -> Callable[P, Union[R, Coroutine[Any, Any, R]]]:
        @wraps(sync_fn)
        def wrapper(
            *args: P.args,
            **kwargs: P.kwargs,
        ) -> Union[R, Coroutine[Any, Any, R]]:
            _sync = kwargs.pop("_sync", None)
            should_run_sync = (
                bool(_sync)
                if _sync is not None
                else is_in_sync_call_scope() or not is_in_async_context()
            )
            fn = sync_fn if should_run_sync else async_impl
            return fn(*args, **kwargs)

        # Add the .aio attribute for compatibility with existing code that expects it
        # (e.g., CLI commands, tests that mock .aio)
        wrapper.aio = async_impl  # type: ignore
        return wrapper

    return decorator
