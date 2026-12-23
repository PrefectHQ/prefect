import dis
import hashlib
import inspect
import sys
from copy import deepcopy
from dataclasses import dataclass, field, replace
from logging import Logger
from pathlib import Path
from types import CodeType
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Literal,
    Optional,
    Union,
)

from typing_extensions import Self

from prefect.context import TaskRunContext
from prefect.exceptions import HashError
from prefect.logging import get_logger
from prefect.utilities.hashing import hash_objects

if TYPE_CHECKING:
    from prefect.filesystems import WritableFileSystem
    from prefect.locking.protocol import LockManager
    from prefect.transactions import IsolationLevel

STABLE_TRANSFORMS: dict[type, Callable[[Any], Any]] = {}

logger: Logger = get_logger(__name__)


def _stable_dataframe(df: Any) -> tuple[Any, ...]:
    columns = list(df.columns)
    if not columns:
        # with no column Series to carry it, the row index must be kept
        return (columns, [], df.index)
    return (columns, [df.iloc[:, i] for i in range(len(columns))])


def _register_stable_transforms() -> None:
    """
    Some inputs do not reliably produce deterministic byte strings when serialized via
    `cloudpickle`. This utility registers stabilizing transformations of such types
    so that cache keys that utilize them are deterministic across invocations.

    Transforms are only registered for modules that the user has already imported so
    that optional dependencies are never imported on their behalf. A value of a given
    type cannot exist before its module is imported, so this runs when inputs are
    hashed instead of at import time.
    """
    if sys.modules.get("pandas") is not None:
        import pandas as pd  # pyright: ignore

        STABLE_TRANSFORMS[pd.DataFrame] = _stable_dataframe  # pyright: ignore


@dataclass
class CachePolicy:
    """
    Base class for all cache policies.
    """

    key_storage: Union["WritableFileSystem", str, Path, None] = None
    isolation_level: Union[
        Literal["READ_COMMITTED", "SERIALIZABLE"],
        "IsolationLevel",
        None,
    ] = None
    lock_manager: Optional["LockManager"] = None

    @classmethod
    def from_cache_key_fn(
        cls, cache_key_fn: Callable[["TaskRunContext", Dict[str, Any]], Optional[str]]
    ) -> "CacheKeyFnPolicy":
        """
        Given a function generates a key policy.
        """
        return CacheKeyFnPolicy(cache_key_fn=cache_key_fn)

    def configure(
        self,
        key_storage: Union["WritableFileSystem", str, Path, None] = None,
        lock_manager: Optional["LockManager"] = None,
        isolation_level: Union[
            Literal["READ_COMMITTED", "SERIALIZABLE"], "IsolationLevel", None
        ] = None,
    ) -> Self:
        """
        Configure the cache policy with the given key storage, lock manager, and isolation level.

        Args:
            key_storage: The storage to use for cache keys. If not provided,
                the current key storage will be used.
            lock_manager: The lock manager to use for the cache policy. If not provided,
                the current lock manager will be used.
            isolation_level: The isolation level to use for the cache policy. If not provided,
                the current isolation level will be used.

        Returns:
            A new cache policy with the given key storage, lock manager, and isolation level.
        """
        new = deepcopy(self)
        if key_storage is not None:
            new.key_storage = key_storage
        if lock_manager is not None:
            new.lock_manager = lock_manager
        if isolation_level is not None:
            new.isolation_level = isolation_level
        return new

    def compute_key(
        self,
        task_ctx: TaskRunContext,
        inputs: dict[str, Any],
        flow_parameters: dict[str, Any],
        **kwargs: Any,
    ) -> Optional[str]:
        raise NotImplementedError

    def __sub__(self, other: str) -> "CachePolicy":
        "No-op for all policies except Inputs and Compound"

        # for interface compatibility
        if not isinstance(other, str):  # type: ignore[reportUnnecessaryIsInstance]
            raise TypeError("Can only subtract strings from key policies.")
        return self

    def __add__(self, other: "CachePolicy") -> "CachePolicy":
        # adding _None is a no-op
        if isinstance(other, _None):
            return self

        if (
            other.key_storage is not None
            and self.key_storage is not None
            and other.key_storage != self.key_storage
        ):
            raise ValueError(
                "Cannot add CachePolicies with different storage locations."
            )
        if (
            other.isolation_level is not None
            and self.isolation_level is not None
            and other.isolation_level != self.isolation_level
        ):
            raise ValueError(
                "Cannot add CachePolicies with different isolation levels."
            )
        if (
            other.lock_manager is not None
            and self.lock_manager is not None
            and other.lock_manager != self.lock_manager
        ):
            raise ValueError(
                "Cannot add CachePolicies with different lock implementations."
            )

        return CompoundCachePolicy(
            policies=[self, other],
            key_storage=self.key_storage or other.key_storage,
            isolation_level=self.isolation_level or other.isolation_level,
            lock_manager=self.lock_manager or other.lock_manager,
        )


@dataclass
class CacheKeyFnPolicy(CachePolicy):
    """
    This policy accepts a custom function with signature f(task_run_context, task_parameters, flow_parameters) -> str
    and uses it to compute a task run cache key.
    """

    # making it optional for tests
    cache_key_fn: Optional[
        Callable[["TaskRunContext", dict[str, Any]], Optional[str]]
    ] = None

    def compute_key(
        self,
        task_ctx: TaskRunContext,
        inputs: dict[str, Any],
        flow_parameters: dict[str, Any],
        **kwargs: Any,
    ) -> Optional[str]:
        if self.cache_key_fn:
            return self.cache_key_fn(task_ctx, inputs)


@dataclass
class CompoundCachePolicy(CachePolicy):
    """
    This policy is constructed from two or more other cache policies and works by computing the keys
    for each policy individually, and then hashing a sorted tuple of all computed keys.

    Any keys that return `None` will be ignored.
    """

    policies: list[CachePolicy] = field(default_factory=lambda: [])

    def __post_init__(self) -> None:
        # flatten any CompoundCachePolicies
        self.policies = [
            policy
            for p in self.policies
            for policy in (p.policies if isinstance(p, CompoundCachePolicy) else [p])
        ]

        # deduplicate any Inputs policies
        inputs_policies = [p for p in self.policies if isinstance(p, Inputs)]
        self.policies = [p for p in self.policies if not isinstance(p, Inputs)]
        if inputs_policies:
            all_excludes: set[str] = set()
            for inputs_policy in inputs_policies:
                all_excludes.update(inputs_policy.exclude)
            self.policies.append(Inputs(exclude=sorted(all_excludes)))

    def compute_key(
        self,
        task_ctx: TaskRunContext,
        inputs: dict[str, Any],
        flow_parameters: dict[str, Any],
        **kwargs: Any,
    ) -> Optional[str]:
        keys: list[str] = []
        for policy in self.policies:
            policy_key = policy.compute_key(
                task_ctx=task_ctx,
                inputs=inputs,
                flow_parameters=flow_parameters,
                **kwargs,
            )
            if policy_key is not None:
                keys.append(policy_key)
        if not keys:
            return None
        return hash_objects(*keys, raise_on_failure=True)

    def __add__(self, other: "CachePolicy") -> "CachePolicy":
        # Call the superclass add method to handle validation
        super().__add__(other)

        if isinstance(other, CompoundCachePolicy):
            policies = [*self.policies, *other.policies]
        else:
            policies = [*self.policies, other]

        return CompoundCachePolicy(
            policies=policies,
            key_storage=self.key_storage or other.key_storage,
            isolation_level=self.isolation_level or other.isolation_level,
            lock_manager=self.lock_manager or other.lock_manager,
        )

    def __sub__(self, other: str) -> "CachePolicy":
        if not isinstance(other, str):  # type: ignore[reportUnnecessaryIsInstance]
            raise TypeError("Can only subtract strings from key policies.")

        inputs_policies = [p for p in self.policies if isinstance(p, Inputs)]

        if inputs_policies:
            new = Inputs(exclude=[other])
            return replace(self, policies=[*self.policies, new])
        else:
            # no dependency on inputs already
            return self


@dataclass
class _None(CachePolicy):
    """
    Policy that always returns `None` for the computed cache key.
    This policy prevents persistence and avoids caching entirely.
    """

    def compute_key(
        self,
        task_ctx: TaskRunContext,
        inputs: dict[str, Any],
        flow_parameters: dict[str, Any],
        **kwargs: Any,
    ) -> Optional[str]:
        return None

    def __add__(self, other: "CachePolicy") -> "CachePolicy":
        # adding _None is a no-op
        return other


def _normalize_code_location(code: CodeType) -> CodeType:
    """Remove compilation locations, including those in nested code constants."""
    return code.replace(
        co_filename="",
        co_firstlineno=1,
        co_linetable=b"",
        co_consts=tuple(
            _normalize_code_location(const) if isinstance(const, CodeType) else const
            for const in code.co_consts
        ),
    )


_MAX_SNAPSHOT_DEPTH = 16
_MAX_SNAPSHOT_NODES = 1024
_UNSUPPORTED = object()
_TRUNCATED = ("truncated",)


def _is_plain_scalar_type(val_type: type) -> bool:
    return (
        val_type is type(None)
        or val_type is bool
        or val_type is int
        or val_type is float
        or val_type is str
        or val_type is bytes
    )


def _feed_canonical(sink: Callable[[bytes], Any], value: Any) -> None:
    """Feed a shallow canonical encoding atom into `sink`."""
    val_type = type(value)
    if val_type is tuple:
        sink(b"T")
        sink(len(value).to_bytes(4, "little"))
        for item in value:
            _feed_canonical(sink, item)
    elif val_type is str:
        # Preserve lone surrogates (e.g. os.fsdecode on non-UTF-8 paths).
        encoded = value.encode("utf-8", errors="surrogatepass")
        sink(b"s")
        sink(len(encoded).to_bytes(8, "little"))
        sink(encoded)
    elif val_type is bytes:
        sink(b"b")
        sink(len(value).to_bytes(8, "little"))
        sink(value)
    elif val_type is bool:
        sink(b"B\x01" if value else b"B\x00")
    elif val_type is int:
        # Encode sign + binary magnitude to avoid the 4,300-digit int->str limit.
        if value < 0:
            sign = b"\x01"
            magnitude = -value
        else:
            sign = b"\x00"
            magnitude = value
        encoded = magnitude.to_bytes((magnitude.bit_length() + 7) // 8, "little")
        sink(b"i")
        sink(sign)
        sink(len(encoded).to_bytes(8, "little"))
        sink(encoded)


def _canonical_sort_key(item: Any) -> bytes:
    """Produce a deterministic, repr-free sort key for encoded container items."""
    buf = bytearray()
    _feed_canonical(buf.extend, item)
    return bytes(buf)


def _digest_container_node(tag: str, items: tuple[Any, ...]) -> tuple[str, str]:
    """Collapse a container's encoded children into a fixed-size canonical digest."""
    hasher = hashlib.sha256()
    _feed_canonical(hasher.update, (tag, items))
    return ("node", hasher.hexdigest())


def _encode_plain_value(
    value: Any,
    seen: dict[int, int],
    memo: dict[int, Any],
    kept_refs: list[Any],
    budget: list[int],
    depth: int = 0,
) -> tuple[Any, int]:
    """Encode plain built-in data into a bounded canonical representation without invoking methods."""
    no_back = _MAX_SNAPSHOT_DEPTH + 1
    val_type = type(value)
    if val_type is type(None):
        return ("none",), no_back
    if val_type is bool:
        return ("bool", value), no_back
    if val_type is int:
        return ("int", value), no_back
    if val_type is float:
        return ("float", repr(value)), no_back
    if val_type is str:
        return ("str", value), no_back
    if val_type is bytes:
        return ("bytes", value), no_back

    if depth >= _MAX_SNAPSHOT_DEPTH:
        return _UNSUPPORTED, no_back

    obj_id = id(value)
    if obj_id in seen:
        back_depth = seen[obj_id]
        return ("cycle", depth - back_depth), back_depth
    if obj_id in memo:
        return memo[obj_id], no_back
    if budget[0] <= 0:
        budget[1] += 1
        return _TRUNCATED, no_back

    if (
        val_type is tuple
        or val_type is list
        or val_type is set
        or val_type is frozenset
    ):
        is_unordered = val_type is set or val_type is frozenset
        truncations_before = budget[1]
        memo_len_before = len(memo)
        budget[0] -= 1
        kept_refs.append(value)
        seen[obj_id] = depth
        min_back = no_back
        try:
            encoded_items: list[Any] = []
            for item in value:
                encoded, child_back = _encode_plain_value(
                    item, seen, memo, kept_refs, budget, depth + 1
                )
                min_back = min(min_back, child_back)
                encoded_items.append(
                    encoded if encoded is not _UNSUPPORTED else ("unsupported",)
                )
                if is_unordered and budget[1] != truncations_before:
                    break
            if is_unordered and budget[1] == truncations_before:
                encoded_items.sort(key=_canonical_sort_key)
        finally:
            del seen[obj_id]
        if is_unordered and budget[1] != truncations_before:
            # Discard incomplete unordered snapshots so set iteration order
            # cannot affect the resulting digest or memoized sibling nodes.
            while len(memo) > memo_len_before:
                memo.popitem()
            return _TRUNCATED, no_back
        result = _digest_container_node(val_type.__name__, tuple(encoded_items))
        if min_back >= depth:
            memo[obj_id] = result
        return result, min_back

    if val_type is dict:
        budget[0] -= 1
        kept_refs.append(value)
        seen[obj_id] = depth
        min_back = no_back
        try:
            entries: list[tuple[Any, Any]] = []
            for k, v in value.items():
                if not _is_plain_scalar_type(type(k)):
                    continue
                k_enc, _ = _encode_plain_value(
                    k, seen, memo, kept_refs, budget, depth + 1
                )
                v_enc, child_back = _encode_plain_value(
                    v, seen, memo, kept_refs, budget, depth + 1
                )
                if child_back < min_back:
                    min_back = child_back
                if v_enc is _UNSUPPORTED:
                    v_enc = ("unsupported",)
                entries.append((k_enc, v_enc))
        finally:
            del seen[obj_id]
        result = _digest_container_node("dict", tuple(entries))
        if min_back >= depth:
            memo[obj_id] = result
        return result, min_back

    return _UNSUPPORTED, no_back


def _collect_load_global_names(code: CodeType) -> list[str]:
    """Collect sorted LOAD_GLOBAL names from a code object and its nested code constants."""
    names: set[str] = set()
    stack: list[CodeType] = [code]
    visited: set[int] = set()
    while stack:
        current = stack.pop()
        cid = id(current)
        if cid in visited:
            continue
        visited.add(cid)
        if current.co_names:
            for instr in dis.get_instructions(current):
                if instr.opname == "LOAD_GLOBAL" and type(instr.argval) is str:
                    names.add(instr.argval)
        for const in current.co_consts:
            if type(const) is CodeType:
                stack.append(const)
    return sorted(names)


def snapshot_source_context(fn: Any) -> Optional[tuple[Any, ...]]:
    """
    Snapshot plain-data closure cells and referenced module globals for `fn`
    (and any `__wrapped__` targets) at task definition time.

    Returns `None` when no plain-data closure or global values are found.
    """
    if (
        getattr(fn, "__closure__", None) is None
        and getattr(fn, "__wrapped__", None) is None
    ):
        code = getattr(fn, "__code__", None)
        if type(code) is not CodeType or (
            not code.co_names and not any(type(c) is CodeType for c in code.co_consts)
        ):
            return None

    layers: list[tuple[Any, ...]] = []
    current = fn
    visited: set[int] = set()
    memo: dict[int, Any] = {}
    kept_refs: list[Any] = []
    budget = [_MAX_SNAPSHOT_NODES, 0]

    while current is not None and id(current) not in visited and len(visited) < 16:
        visited.add(id(current))
        code = getattr(current, "__code__", None)
        if type(code) is not CodeType:
            break

        closure_entries: list[tuple[str, Any]] = []
        closure = getattr(current, "__closure__", None)
        if closure and len(closure) == len(code.co_freevars):
            for name, cell in zip(code.co_freevars, closure):
                try:
                    cell_val = cell.cell_contents
                except ValueError:
                    continue
                encoded, _ = _encode_plain_value(cell_val, {}, memo, kept_refs, budget)
                if encoded is not _UNSUPPORTED:
                    closure_entries.append((name, encoded))

        global_entries: list[tuple[str, Any]] = []
        func_globals = getattr(current, "__globals__", None)
        if type(func_globals) is dict:
            for gname in _collect_load_global_names(code):
                if gname in func_globals:
                    encoded, _ = _encode_plain_value(
                        func_globals[gname], {}, memo, kept_refs, budget
                    )
                    if encoded is not _UNSUPPORTED:
                        global_entries.append((gname, encoded))

        if closure_entries or global_entries:
            layers.append((tuple(closure_entries), tuple(global_entries)))

        current = getattr(current, "__wrapped__", None)

    return tuple(layers) if layers else None


@dataclass
class TaskSource(CachePolicy):
    """
    Policy for computing a cache key based on the source code of the task.

    This policy only considers raw lines of code in the task, and not the source code of nested tasks.
    """

    def compute_key(
        self,
        task_ctx: TaskRunContext,
        inputs: Optional[dict[str, Any]],
        flow_parameters: Optional[dict[str, Any]],
        **kwargs: Any,
    ) -> Optional[str]:
        if not task_ctx:
            return None

        # Use stored source code if available (works after cloudpickle serialization)
        lines = getattr(task_ctx.task, "source_code", None)
        source_context = getattr(task_ctx.task, "_source_context", None)
        if not isinstance(source_context, tuple):
            source_context = None

        if lines is not None:
            if source_context is not None:
                return hash_objects((lines, source_context), raise_on_failure=True)
            return hash_objects(lines, raise_on_failure=True)

        # Fall back to inspect.getsource for local execution
        try:
            lines = inspect.getsource(task_ctx.task)
        except TypeError:
            lines = inspect.getsource(task_ctx.task.fn.__class__)
        except OSError as exc:
            if "source code" in str(exc):
                normalized_code = _normalize_code_location(task_ctx.task.fn.__code__)
                if source_context is not None:
                    return hash_objects(
                        (normalized_code, source_context), raise_on_failure=True
                    )
                return hash_objects(normalized_code, raise_on_failure=True)
            else:
                raise

        if source_context is not None:
            return hash_objects((lines, source_context), raise_on_failure=True)
        return hash_objects(lines, raise_on_failure=True)


@dataclass
class FlowParameters(CachePolicy):
    """
    Policy that computes the cache key based on a hash of the flow parameters.
    """

    def compute_key(
        self,
        task_ctx: TaskRunContext,
        inputs: dict[str, Any],
        flow_parameters: dict[str, Any],
        **kwargs: Any,
    ) -> Optional[str]:
        if not flow_parameters:
            return None
        return hash_objects(flow_parameters, raise_on_failure=True)


@dataclass
class RunId(CachePolicy):
    """
    Returns either the prevailing flow run ID, or if not found, the prevailing task
    run ID.
    """

    def compute_key(
        self,
        task_ctx: TaskRunContext,
        inputs: dict[str, Any],
        flow_parameters: dict[str, Any],
        **kwargs: Any,
    ) -> Optional[str]:
        if not task_ctx:
            return None
        run_id = task_ctx.task_run.flow_run_id
        if run_id is None:
            run_id = task_ctx.task_run.id
        return str(run_id)


@dataclass
class Inputs(CachePolicy):
    """
    Policy that computes a cache key based on a hash of the runtime inputs provided to the task..
    """

    exclude: list[str] = field(default_factory=lambda: [])

    def compute_key(
        self,
        task_ctx: TaskRunContext,
        inputs: dict[str, Any],
        flow_parameters: dict[str, Any],
        **kwargs: Any,
    ) -> Optional[str]:
        hashed_inputs = {}
        inputs = inputs or {}
        exclude = self.exclude or []

        if not inputs:
            return None

        _register_stable_transforms()

        for key, val in inputs.items():
            if key not in exclude:
                transformer = STABLE_TRANSFORMS.get(type(val))  # type: ignore[reportUnknownMemberType]
                hashed_inputs[key] = transformer(val) if transformer else val

        try:
            return hash_objects(hashed_inputs, raise_on_failure=True)
        except HashError as exc:
            msg = (
                f"{exc}\n\n"
                "This often occurs when task inputs contain objects that cannot be cached "
                "like locks, file handles, or other system resources.\n\n"
                "To resolve this, you can:\n"
                "  1. Exclude these arguments by defining a custom `cache_key_fn`\n"
                "  2. Disable caching by passing `cache_policy=NO_CACHE`\n"
            )
            raise ValueError(msg) from exc

    def __sub__(self, other: str) -> "CachePolicy":
        if not isinstance(other, str):  # type: ignore[reportUnnecessaryIsInstance]
            raise TypeError("Can only subtract strings from key policies.")
        return replace(self, exclude=self.exclude + [other])


INPUTS = Inputs()
NONE = _None()
NO_CACHE = _None()
TASK_SOURCE = TaskSource()
FLOW_PARAMETERS = FlowParameters()
RUN_ID = RunId()
DEFAULT = INPUTS + TASK_SOURCE + RUN_ID
