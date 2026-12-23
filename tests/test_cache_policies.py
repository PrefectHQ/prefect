import functools
import itertools
import os
import subprocess
import sys
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Callable
from unittest.mock import MagicMock

import pytest

from prefect import task
from prefect.cache_policies import (
    DEFAULT,
    INPUTS,
    CachePolicy,
    CompoundCachePolicy,
    Inputs,
    RunId,
    TaskSource,
    _None,
)
from prefect.context import TaskRunContext
from prefect.utilities.hashing import hash_objects


class TestBaseClass:
    def test_cache_policy_initializes(self):
        policy = CachePolicy()
        assert isinstance(policy, CachePolicy)

    def test_compute_key_not_implemented(self):
        policy = CachePolicy()
        with pytest.raises(NotImplementedError):
            policy.compute_key(task_ctx=None, inputs=None, flow_parameters=None)


class TestNonePolicy:
    def test_initializes(self):
        policy = _None()
        assert isinstance(policy, CachePolicy)

    def test_doesnt_compute_a_key(self):
        policy = _None()
        key = policy.compute_key(task_ctx=None, inputs=None, flow_parameters=None)
        assert key is None

    @pytest.mark.parametrize("typ", CachePolicy.__subclasses__())
    def test_addition_of_none_is_noop(self, typ):
        policy = _None()
        other = typ()
        assert policy + other == other


class TestInputsPolicy:
    def test_initializes(self):
        policy = Inputs()
        assert isinstance(policy, CachePolicy)

    def test_key_varies_on_inputs(self):
        policy = Inputs()
        none_key = policy.compute_key(task_ctx=None, inputs=None, flow_parameters=None)
        x_key = policy.compute_key(
            task_ctx=None, inputs={"x": 42}, flow_parameters=None
        )
        y_key = policy.compute_key(
            task_ctx=None, inputs={"y": 42}, flow_parameters=None
        )

        assert x_key != y_key
        assert x_key != none_key
        assert y_key != none_key

        z_key = policy.compute_key(
            task_ctx=None, inputs={"z": "foo"}, flow_parameters=None
        )

        assert z_key not in [x_key, y_key]

    def test_key_doesnt_vary_on_other_kwargs(self):
        policy = Inputs()
        key = policy.compute_key(task_ctx=None, inputs={"x": 42}, flow_parameters=None)

        other_keys = []
        for kwarg_vals in itertools.permutations([None, 1, "foo", {}]):
            kwargs = dict(zip(["task_ctx", "flow_parameters", "other"], kwarg_vals))

            other_keys.append(policy.compute_key(inputs={"x": 42}, **kwargs))

        assert all([key == okey for okey in other_keys])

    def test_key_excludes_excluded_inputs(self):
        policy = Inputs(exclude=["y"])

        key = policy.compute_key(task_ctx=None, inputs={"x": 42}, flow_parameters=None)

        for val in [42, "foo", None]:
            new_key = policy.compute_key(
                task_ctx=None, inputs={"x": 42, "y": val}, flow_parameters=None
            )
            assert new_key == key

    def test_key_applies_stabilizing_transformations(self, monkeypatch):
        patched = {dict: lambda val: "foobar"}
        monkeypatch.setattr("prefect.cache_policies.STABLE_TRANSFORMS", patched)

        policy = Inputs()

        # confirm dictionaries hash to the same because of the transform
        key = policy.compute_key(
            task_ctx=None, inputs={"y": dict(x="string")}, flow_parameters=None
        )
        other_key = policy.compute_key(
            task_ctx=None, inputs={"y": dict(z="otherstring")}, flow_parameters=None
        )

        assert key == other_key

        # confirm no changes to other types of inputs
        key = policy.compute_key(task_ctx=None, inputs={"x": 42}, flow_parameters=None)
        other_key = policy.compute_key(
            task_ctx=None, inputs={"x": 43}, flow_parameters=None
        )

        assert key != other_key

    def test_key_registers_transforms_for_already_imported_modules(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        class FakeDataFrame:
            def __init__(self, columns: dict[str, str]):
                self._columns = columns
                self.iloc = self

            @property
            def columns(self) -> list[str]:
                return list(self._columns)

            def __getitem__(self, key: tuple[slice, int]) -> str:
                return self._columns[self.columns[key[1]]]

        fake_pandas = ModuleType("pandas")
        fake_pandas.DataFrame = FakeDataFrame  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "pandas", fake_pandas)
        monkeypatch.setattr("prefect.cache_policies.STABLE_TRANSFORMS", {})

        policy = Inputs()

        # Identical column ordering yields stable keys; reordering changes the key.
        key = policy.compute_key(
            task_ctx=None,
            inputs={"df": FakeDataFrame({"a": "1", "b": "2"})},
            flow_parameters=None,
        )
        other_key = policy.compute_key(
            task_ctx=None,
            inputs={"df": FakeDataFrame({"b": "2", "a": "1"})},
            flow_parameters=None,
        )

        assert key != other_key
        assert key == policy.compute_key(
            task_ctx=None,
            inputs={"df": FakeDataFrame({"a": "1", "b": "2"})},
            flow_parameters=None,
        )

    @pytest.mark.parametrize("columns", [["a", "b"], ["a", "a"]])
    def test_dataframe_cache_preserves_order_and_ignores_legacy_results(
        self, tmp_path: Path, columns: list[str]
    ):
        pd = pytest.importorskip("pandas")
        df = pd.DataFrame([[1, 10], [2, 20]], columns=columns)
        reordered = df.iloc[:, ::-1]
        executions = []

        for frame in (df, reordered):
            assert INPUTS.compute_key(None, {"df": frame}, {}) != hash_objects(
                {"df": [frame[col] for col in sorted(frame.columns)]}
            )

        @task(cache_policy=INPUTS, persist_result=True, result_storage=tmp_path)
        def first_column(df) -> list[int]:
            executions.append(list(df.columns))
            return df.iloc[:, 0].tolist()

        # Persist a result using the pre-fix transform, as an older version would.
        legacy_task = first_column.with_options(
            cache_key_fn=lambda _, inputs: hash_objects(
                {"df": [inputs["df"][col] for col in sorted(inputs["df"].columns)]}
            )
        )
        legacy = legacy_task(reordered, return_state=True)
        original = first_column(df, return_state=True)
        changed = first_column(reordered, return_state=True)
        repeated = first_column(df.copy(), return_state=True)

        assert legacy.result() == [10, 20]
        assert original.name == "Completed"
        assert original.result() == [1, 2]
        assert changed.name == "Completed"
        assert changed.result() == [10, 20]
        assert repeated.name == "Cached"
        assert repeated.result() == [1, 2]
        assert executions == [
            list(reordered.columns),
            list(df.columns),
            list(reordered.columns),
        ]

    @pytest.mark.parametrize(
        "make_indexes",
        [
            pytest.param(lambda pd: ([1, 2], [3, 4, 5]), id="row-count"),
            pytest.param(lambda pd: (["a", "b"], ["c", "d"]), id="index-labels"),
            pytest.param(
                lambda pd: (
                    pd.MultiIndex.from_tuples([("a", 1), ("b", 2)]),
                    pd.MultiIndex.from_tuples([("a", 1), ("b", 3)]),
                ),
                id="multiindex-labels",
            ),
        ],
    )
    def test_zero_column_dataframe_cache_respects_row_index(
        self, tmp_path: Path, make_indexes: Callable[[Any], tuple[Any, Any]]
    ):
        pd = pytest.importorskip("pandas")
        first_index, second_index = make_indexes(pd)
        first = pd.DataFrame(index=first_index)
        second = pd.DataFrame(index=second_index)

        def legacy_key(_: Any, inputs: dict[str, Any]) -> str | None:
            return hash_objects({"frame": ([], [])})

        executions = []

        @task(cache_policy=INPUTS, persist_result=True, result_storage=tmp_path)
        def index_labels(frame) -> list[Any]:
            executions.append(frame.index.tolist())
            return frame.index.tolist()

        # Persist a result under the collided key an older version produced.
        legacy = index_labels.with_options(cache_key_fn=legacy_key)(
            second, return_state=True
        )
        original = index_labels(first, return_state=True)
        changed = index_labels(second, return_state=True)
        repeated = index_labels(second.copy(), return_state=True)

        assert legacy.result() == second.index.tolist()
        assert original.name == "Completed"
        assert original.result() == first.index.tolist()
        assert changed.name == "Completed"
        assert changed.result() == second.index.tolist()
        assert repeated.name == "Cached"
        assert repeated.result() == second.index.tolist()
        assert executions == [
            second.index.tolist(),
            first.index.tolist(),
            second.index.tolist(),
        ]

    def test_dataframe_with_columns_key_is_unchanged(self):
        pd = pytest.importorskip("pandas")
        df = pd.DataFrame({"b": [10, 20], "a": [1, 2]}, index=[5, 6])

        assert INPUTS.compute_key(None, {"df": df}, {}) == hash_objects(
            {"df": (list(df.columns), [df["b"], df["a"]])}
        )

    @pytest.mark.parametrize(
        "frame_source",
        [
            "pd.DataFrame({'b': [10, 20], 'a': [1, 2]})",
            "pd.DataFrame(index=[3, 4, 5])",
            "pd.DataFrame(index=pd.MultiIndex.from_tuples([('a', 1), ('b', 2)]))",
            "pd.DataFrame(index=pd.Index([3, 4], name='row'))",
            "pd.DataFrame(index=pd.date_range('2024-01-01', periods=2, tz='UTC'))",
        ],
    )
    def test_dataframe_key_is_stable_across_processes(self, frame_source: str):
        pd = pytest.importorskip("pandas")
        df = eval(frame_source, {"pd": pd})
        key = INPUTS.compute_key(task_ctx=None, inputs={"df": df}, flow_parameters={})
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import pandas as pd; from prefect.cache_policies import INPUTS; "
                    f"df = {frame_source}; "
                    "print(INPUTS.compute_key(None, {'df': df}, {}))"
                ),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert key == result.stdout.strip()

    def test_importing_module_does_not_import_optional_dependencies(
        self, tmp_path: Path
    ):
        # a stub package that fails if imported, to detect an eager import of pandas
        (tmp_path / "pandas.py").write_text(
            "raise AssertionError('pandas was eagerly imported')"
        )

        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import prefect.cache_policies;"
                " assert 'pandas' not in sys.modules",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0, result.stderr

    def test_subtraction_results_in_new_policy_for_inputs(self):
        policy = Inputs()
        new_policy = policy - "foo"
        assert policy != new_policy
        assert policy.exclude != new_policy.exclude

    @pytest.mark.parametrize("policy", [RunId(), RunId() + TaskSource()])
    def test_subtraction_is_noop_for_non_inputs_policies(self, policy):
        new_policy = policy - "foo"
        assert policy is new_policy
        assert policy.compute_key(
            task_ctx=None,
            inputs={"foo": 42, "y": "changing-value"},
            flow_parameters=None,
        ) == policy.compute_key(
            task_ctx=None, inputs={"foo": 42, "y": "changed"}, flow_parameters=None
        )

    def test_excluded_can_be_manipulated_via_subtraction(self):
        policy = Inputs() - "y"
        assert policy.exclude == ["y"]

        key = policy.compute_key(task_ctx=None, inputs={"x": 42}, flow_parameters=None)

        for val in [42, "foo", None]:
            new_key = policy.compute_key(
                task_ctx=None, inputs={"x": 42, "y": val}, flow_parameters=None
            )
            assert new_key == key

    def test_subtraction_preserves_configuration(self):
        policy = Inputs().configure(
            key_storage="/path/to/storage",
            lock_manager="/path/to/locks",
            isolation_level="SERIALIZABLE",
        )
        new_policy = policy - "y"
        assert new_policy.exclude == ["y"]
        assert new_policy.key_storage == "/path/to/storage"
        assert new_policy.lock_manager == "/path/to/locks"
        assert new_policy.isolation_level == "SERIALIZABLE"


class TestCompoundPolicy:
    def test_initializes(self):
        policy = CompoundCachePolicy()
        assert isinstance(policy, CachePolicy)

    def test_creation_via_addition(self):
        one, two = Inputs(), TaskSource()
        policy = one + two
        assert isinstance(policy, CompoundCachePolicy)

    def test_addition_creates_new_policies(self):
        one, two = Inputs(), CompoundCachePolicy()
        policy = one + two
        assert isinstance(policy, CompoundCachePolicy)
        assert policy != two
        assert policy.policies != two.policies

    def test_subtraction_creates_new_policies_if_input_dependency(self):
        policy = CompoundCachePolicy(policies=[Inputs()])
        new_policy = policy - "foo"
        assert isinstance(new_policy, CompoundCachePolicy)
        assert policy != new_policy
        assert policy.policies != new_policy.policies

    def test_subtraction_preserves_configuration(self):
        policy = DEFAULT.configure(
            key_storage="/path/to/storage",
            lock_manager="/path/to/locks",
            isolation_level="SERIALIZABLE",
        )
        new_policy = policy - "y"
        assert isinstance(new_policy, CompoundCachePolicy)
        assert new_policy.key_storage == "/path/to/storage"
        assert new_policy.lock_manager == "/path/to/locks"
        assert new_policy.isolation_level == "SERIALIZABLE"

    def test_creation_via_subtraction(self):
        one = DEFAULT
        policy = one - "y"
        assert isinstance(policy, CompoundCachePolicy)

        assert policy.compute_key(
            task_ctx=None, inputs={"x": 42, "y": "foo"}, flow_parameters=None
        ) == (RunId() + Inputs(exclude=["y"])).compute_key(
            task_ctx=None, inputs={"x": 42, "y": "foo"}, flow_parameters=None
        )

    def test_nones_are_ignored(self):
        one, two = _None(), _None()
        policy = CompoundCachePolicy(policies=[one, two])
        assert isinstance(policy, CompoundCachePolicy)

        fparams = dict(x=42, y="foo")
        compound_key = policy.compute_key(
            task_ctx=None, inputs=dict(z=[1, 2]), flow_parameters=fparams
        )
        assert compound_key is None

    def test_adding_two_compound_policies_merges_policies(self):
        one = CompoundCachePolicy(policies=[Inputs(), TaskSource()])
        two = CompoundCachePolicy(policies=[RunId()])
        policy = one + two
        assert isinstance(policy, CompoundCachePolicy)
        assert len(policy.policies) == 3
        assert Inputs() in policy.policies
        assert RunId() in policy.policies
        assert TaskSource() in policy.policies

    def test_nested_compound_policies_are_flattened(self):
        policy = CompoundCachePolicy(
            policies=[
                CompoundCachePolicy(policies=[Inputs(), TaskSource()]),
                CompoundCachePolicy(policies=[RunId()]),
            ]
        )
        assert isinstance(policy, CompoundCachePolicy)
        assert len(policy.policies) == 3
        assert Inputs() in policy.policies
        assert RunId() in policy.policies
        assert TaskSource() in policy.policies

    def test_compound_policy_deduplicates_inputs_on_subtraction(self):
        """Regression test for https://github.com/PrefectHQ/prefect/issues/16773"""
        # Create a compound policy with multiple Inputs policies
        policy = CompoundCachePolicy(
            policies=[
                Inputs(),
                TaskSource(),
                Inputs(exclude=["x"]),
                Inputs(exclude=["y"]),
            ]
        )
        # Inputs get combined into a single policy
        assert len(policy.policies) == 2

        # Subtract a new key
        new_policy = policy - "z"

        # Verify that all Inputs policies were merged into one
        inputs_policies = [p for p in new_policy.policies if isinstance(p, Inputs)]
        assert len(inputs_policies) == 1

        # Verify that all excludes were preserved
        assert sorted(inputs_policies[0].exclude) == ["x", "y", "z"]

        # Each non-Inputs policy gets converted to a CompoundCachePolicy with an Inputs policy
        # So we should have one merged Inputs policy and one CompoundCachePolicy containing TaskSource
        assert len(new_policy.policies) == 2
        assert any(
            isinstance(p, CompoundCachePolicy) or isinstance(p, TaskSource)
            for p in new_policy.policies
        )


class TestTaskSourcePolicy:
    def test_initializes(self):
        policy = TaskSource()
        assert isinstance(policy, CachePolicy)

    @pytest.mark.parametrize(
        "expression_a, expression_b",
        [
            ("x + 1", "x + 100"),
            ("left(x)", "right(x)"),
            ("(lambda: x + 1)()", "(lambda: x + 100)()"),
        ],
    )
    def test_distinguishes_code_without_source(
        self, expression_a: str, expression_b: str
    ):
        policy = TaskSource()
        keys = []
        for expression in (expression_a, expression_b, expression_a):
            namespace: dict[str, Any] = {}
            exec(f"def dynamic(x):\n    return {expression}", namespace)  # noqa: S102
            dynamic_task = task(namespace["dynamic"])
            assert dynamic_task.source_code is None
            ctx = TaskRunContext.model_construct(task=dynamic_task)
            keys.append(policy.compute_key(ctx, inputs=None, flow_parameters=None))

        assert keys[0] is not None
        assert keys[0] == keys[2]
        assert keys[0] != keys[1]

    @pytest.mark.parametrize("expression", ["x + 1", "(lambda: x + 1)()"])
    @pytest.mark.parametrize(
        "filename, prefix, indent",
        [("job-2", "", "    "), ("job-1", "\n\n", "    "), ("job-2", "\n", "        ")],
    )
    def test_code_without_source_ignores_compilation_location(
        self, expression: str, filename: str, prefix: str, indent: str
    ):
        policy = TaskSource()
        keys = []
        for name, padding, spacing in [
            ("job-1", "", "    "),
            (filename, prefix, indent),
        ]:
            namespace: dict[str, Any] = {}
            code = compile(
                f"{padding}def dynamic(x):\n{spacing}return {expression}", name, "exec"
            )
            exec(code, namespace)  # noqa: S102
            dynamic_task = task(namespace["dynamic"])
            assert dynamic_task.source_code is None
            ctx = TaskRunContext.model_construct(task=dynamic_task)
            keys.append(policy.compute_key(ctx, inputs=None, flow_parameters=None))

        assert keys[0] is not None
        assert keys[0] == keys[1]

    def test_changes_in_def_change_key(self):
        policy = TaskSource()

        class TaskCtx:
            pass

        task_ctx = TaskCtx()

        def my_func():
            pass

        task_ctx.task = my_func

        key = policy.compute_key(task_ctx=task_ctx, inputs=None, flow_parameters=None)

        task_ctx = TaskCtx()

        def my_func(x):
            pass

        task_ctx.task = my_func

        new_key = policy.compute_key(
            task_ctx=task_ctx, inputs=None, flow_parameters=None
        )

        assert key != new_key

    def test_uses_stored_source_code(self):
        """Test that TaskSource uses stored source_code attribute when available."""
        policy = TaskSource()

        mock_task_a = MagicMock()
        mock_task_b = MagicMock()

        # Set different source code on each mock task
        mock_task_a.source_code = "def task_a():\n    return 'a'"
        mock_task_b.source_code = "def task_b():\n    return 'b'"

        task_ctx_a = TaskRunContext.model_construct(task=mock_task_a)
        task_ctx_b = TaskRunContext.model_construct(task=mock_task_b)

        key_a = policy.compute_key(
            task_ctx=task_ctx_a, inputs=None, flow_parameters=None
        )
        key_b = policy.compute_key(
            task_ctx=task_ctx_b, inputs=None, flow_parameters=None
        )

        # Keys should be generated and different for different source code
        assert key_a is not None
        assert key_b is not None
        assert key_a != key_b

    def test_distinguishes_identical_source_with_different_closures(self):
        policy = TaskSource()

        def make_scaler(factor: int):
            @task(cache_policy=policy)
            def scale(x: int) -> int:
                return x * factor

            return scale

        double_a = make_scaler(2)
        double_b = make_scaler(2)
        triple = make_scaler(3)

        key_double_a = policy.compute_key(
            TaskRunContext.model_construct(task=double_a),
            inputs=None,
            flow_parameters=None,
        )
        key_double_b = policy.compute_key(
            TaskRunContext.model_construct(task=double_b),
            inputs=None,
            flow_parameters=None,
        )
        key_triple = policy.compute_key(
            TaskRunContext.model_construct(task=triple),
            inputs=None,
            flow_parameters=None,
        )

        assert key_double_a is not None
        assert key_double_a == key_double_b
        assert key_double_a != key_triple

    def test_distinguishes_identical_source_with_different_globals(self):
        policy = TaskSource()
        src = "def compute(x):\n    return x + FACTOR\n"

        ns_a1: dict[str, Any] = {"FACTOR": 2}
        ns_a2: dict[str, Any] = {"FACTOR": 2}
        ns_b: dict[str, Any] = {"FACTOR": 1001}

        exec(src, ns_a1)  # noqa: S102
        exec(src, ns_a2)  # noqa: S102
        exec(src, ns_b)  # noqa: S102

        task_a1 = task(ns_a1["compute"])
        task_a2 = task(ns_a2["compute"])
        task_b = task(ns_b["compute"])

        # Simulate stored source_code as in file-backed modules
        task_a1.source_code = src
        task_a2.source_code = src
        task_b.source_code = src

        key_a1 = policy.compute_key(
            TaskRunContext.model_construct(task=task_a1),
            inputs=None,
            flow_parameters=None,
        )
        key_a2 = policy.compute_key(
            TaskRunContext.model_construct(task=task_a2),
            inputs=None,
            flow_parameters=None,
        )
        key_b = policy.compute_key(
            TaskRunContext.model_construct(task=task_b),
            inputs=None,
            flow_parameters=None,
        )

        assert key_a1 is not None
        assert key_a1 == key_a2
        assert key_a1 != key_b

    def test_closure_snapshot_is_taken_at_definition_time(self):
        policy = TaskSource()
        captured = [1, 2]

        @task(cache_policy=policy)
        def read_captured() -> list[int]:
            return list(captured)

        copied_before = read_captured.with_options(name="copy_before")

        key_before = policy.compute_key(
            TaskRunContext.model_construct(task=read_captured),
            inputs=None,
            flow_parameters=None,
        )
        captured.append(3)
        copied_after = read_captured.with_options(name="copy_after")
        key_after = policy.compute_key(
            TaskRunContext.model_construct(task=read_captured),
            inputs=None,
            flow_parameters=None,
        )
        key_with_options_before = policy.compute_key(
            TaskRunContext.model_construct(task=copied_before),
            inputs=None,
            flow_parameters=None,
        )
        key_with_options_after = policy.compute_key(
            TaskRunContext.model_construct(task=copied_after),
            inputs=None,
            flow_parameters=None,
        )

        assert key_before is not None
        assert key_before == key_after
        assert key_before == key_with_options_before
        assert key_before == key_with_options_after

    def test_closure_snapshot_skips_non_plain_objects_and_eq_metaclasses(self):
        policy = TaskSource()

        class ExplodingRepr:
            def __repr__(self) -> str:
                raise AssertionError("should not be called")

        class ExplodingEqMeta(type):
            def __eq__(cls, other: object) -> bool:
                raise AssertionError("metaclass __eq__ should not be called")

        class ExplodingEq(metaclass=ExplodingEqMeta):
            pass

        sentinel = ExplodingRepr()
        meta_obj = ExplodingEq()

        @task(cache_policy=policy)
        def uses_sentinel() -> tuple[str, str]:
            return type(sentinel).__name__, type(meta_obj).__name__

        key = policy.compute_key(
            TaskRunContext.model_construct(task=uses_sentinel),
            inputs=None,
            flow_parameters=None,
        )
        assert key is not None

    def test_closure_snapshot_bounds_shared_container_dag(self):
        policy = TaskSource()
        node: list[Any] = [1]
        for _ in range(14):
            node = [node, node, node, node]

        @task(cache_policy=policy)
        def uses_dag() -> int:
            return len(node)

        assert uses_dag._source_context is not None
        assert len(repr(uses_dag._source_context)) < 512

        tracemalloc.start()
        try:
            key = policy.compute_key(
                TaskRunContext.model_construct(task=uses_dag),
                inputs=None,
                flow_parameters=None,
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert key is not None
        assert peak < 1_000_000

    def test_wrapped_function_closure_is_captured(self):
        policy = TaskSource()

        def make_wrapped(factor: int):
            def inner(x: int) -> int:
                return x * factor

            @functools.wraps(inner)
            def wrapper(x: int) -> int:
                return inner(x)

            return task(wrapper, cache_policy=policy)

        t1 = make_wrapped(2)
        t2 = make_wrapped(5)

        key_1 = policy.compute_key(
            TaskRunContext.model_construct(task=t1),
            inputs=None,
            flow_parameters=None,
        )
        key_2 = policy.compute_key(
            TaskRunContext.model_construct(task=t2),
            inputs=None,
            flow_parameters=None,
        )

        assert key_1 is not None
        assert key_1 != key_2

    def test_closure_snapshot_supports_surrogate_strings_in_containers(self):
        policy = TaskSource()
        src = "def read_path():\n    return PATHS['path']\n"
        ns_a = {"PATHS": {"path": "/tmp/\udcfe"}}
        ns_b = {"PATHS": {"path": "/tmp/\udcff"}}

        exec(src, ns_a)  # noqa: S102
        exec(src, ns_b)  # noqa: S102

        task_a = task(ns_a["read_path"], cache_policy=policy)
        task_b = task(ns_b["read_path"], cache_policy=policy)
        task_a.source_code = src
        task_b.source_code = src

        key_a = policy.compute_key(
            TaskRunContext.model_construct(task=task_a),
            inputs=None,
            flow_parameters=None,
        )
        key_b = policy.compute_key(
            TaskRunContext.model_construct(task=task_b),
            inputs=None,
            flow_parameters=None,
        )

        assert key_a is not None
        assert key_b is not None
        assert key_a != key_b

    def test_closure_snapshot_supports_large_integers_in_containers(self):
        policy = TaskSource()
        src = "def read_big():\n    return VALUES\n"
        ns_a = {"VALUES": [10**5000]}
        ns_b = {"VALUES": [10**5000 + 1]}
        ns_neg = {"VALUES": [-(10**5000)]}
        ns_set = {"VALUES": {10**5000, -(10**5000)}}

        for ns in (ns_a, ns_b, ns_neg, ns_set):
            exec(src, ns)  # noqa: S102

        tasks = [
            task(ns["read_big"], cache_policy=policy)
            for ns in (ns_a, ns_b, ns_neg, ns_set)
        ]
        for t in tasks:
            t.source_code = src

        keys = [
            policy.compute_key(
                TaskRunContext.model_construct(task=t),
                inputs=None,
                flow_parameters=None,
            )
            for t in tasks
        ]

        assert all(key is not None for key in keys)
        assert len(set(keys)) == len(keys)

    @pytest.mark.parametrize("container_expr", ["set", "frozenset"])
    def test_closure_snapshot_bounded_sets_are_stable_across_hash_seeds(
        self, container_expr: str
    ):
        script = (
            "from prefect import task\n"
            "from prefect.cache_policies import TaskSource\n"
            "from prefect.context import TaskRunContext\n"
            "policy = TaskSource()\n"
            f"items = {container_expr}((str(i),) for i in range(1024))\n"
            "shared = (1, 2)\n"
            "items_with_shared = items | {shared}\n"
            "@task(cache_policy=policy)\n"
            "def f():\n"
            "    return items_with_shared, shared\n"
            "print(policy.compute_key(TaskRunContext.model_construct(task=f), inputs=None, flow_parameters=None))"
        )
        digests = []
        for seed in ("1", "2"):
            env = os.environ.copy()
            env["PYTHONHASHSEED"] = seed
            result = subprocess.run(
                [sys.executable, "-c", script],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            digests.append(result.stdout.strip())

        assert digests[0]
        assert digests[0] == digests[1]


class TestDefaultPolicy:
    def test_changing_the_inputs_busts_the_cache(self):
        inputs = dict(x=42)
        key = DEFAULT.compute_key(task_ctx=None, inputs=inputs, flow_parameters=None)

        inputs = dict(x=43)
        new_key = DEFAULT.compute_key(
            task_ctx=None, inputs=inputs, flow_parameters=None
        )

        assert key != new_key

    def test_changing_the_run_id_busts_the_cache(self):
        @dataclass
        class Run:
            id: str
            flow_run_id: str = None

        def my_task():
            pass

        @dataclass
        class TaskCtx:
            task_run: Run
            task = my_task

        task_run_a = Run(id="a", flow_run_id="a")
        task_run_b = Run(id="b", flow_run_id="b")
        task_run_c = Run(id="c", flow_run_id=None)
        task_run_d = Run(id="d", flow_run_id=None)

        key_a = DEFAULT.compute_key(
            task_ctx=TaskCtx(task_run=task_run_a), inputs=None, flow_parameters=None
        )
        key_b = DEFAULT.compute_key(
            task_ctx=TaskCtx(task_run=task_run_b), inputs=None, flow_parameters=None
        )
        key_c = DEFAULT.compute_key(
            task_ctx=TaskCtx(task_run=task_run_c), inputs=None, flow_parameters=None
        )
        key_d = DEFAULT.compute_key(
            task_ctx=TaskCtx(task_run=task_run_d), inputs=None, flow_parameters=None
        )

        assert key_a not in [key_b, key_c, key_d]
        assert key_b not in [key_a, key_c, key_d]
        assert key_c not in [key_a, key_b, key_d]
        assert key_d not in [key_a, key_b, key_c]

    def test_changing_the_source_busts_the_cache(self):
        @dataclass
        class Run:
            id: str
            flow_run_id: str = None

        @dataclass
        class TaskCtx:
            task_run: Run
            task: Callable = None

        task_run = Run(id="a", flow_run_id="b")
        ctx_one = TaskCtx(task_run=task_run, task=lambda: "foo")
        ctx_two = TaskCtx(task_run=task_run, task=lambda: "bar")

        key_one = DEFAULT.compute_key(
            task_ctx=ctx_one, inputs=None, flow_parameters=None
        )
        key_two = DEFAULT.compute_key(
            task_ctx=ctx_two, inputs=None, flow_parameters=None
        )

        assert key_one != key_two


class TestPolicyConfiguration:
    def test_configure_changes_storage(self):
        policy = Inputs().configure(key_storage="/path/to/storage")
        assert policy.key_storage == "/path/to/storage"

    def test_configure_changes_locks(self):
        policy = Inputs().configure(lock_manager="/path/to/locks")
        assert policy.lock_manager == "/path/to/locks"

    def test_configure_changes_isolation_level(self):
        policy = Inputs().configure(isolation_level="SERIALIZABLE")
        assert policy.isolation_level == "SERIALIZABLE"

    def test_configure_changes_all_attributes(self):
        policy = Inputs().configure(
            key_storage="/path/to/storage",
            lock_manager="/path/to/locks",
            isolation_level="SERIALIZABLE",
        )
        assert policy.key_storage == "/path/to/storage"
        assert policy.lock_manager == "/path/to/locks"
        assert policy.isolation_level == "SERIALIZABLE"

    def test_configure_with_none_is_noop(self):
        policy = Inputs().configure(
            key_storage=None, lock_manager=None, isolation_level=None
        )
        assert policy == Inputs()

    def test_add_policy_with_configuration(self):
        policy = Inputs() + TaskSource().configure(
            lock_manager="/path/to/locks",
            isolation_level="SERIALIZABLE",
            key_storage="/path/to/storage",
        )
        assert policy.lock_manager == "/path/to/locks"
        assert policy.isolation_level == "SERIALIZABLE"
        assert policy.key_storage == "/path/to/storage"

    def test_add_policy_with_conflict_raises(self):
        policy = Inputs() + TaskSource().configure(
            lock_manager="original_locks",
            key_storage="original_storage",
            isolation_level="SERIALIZABLE",
        )
        with pytest.raises(
            ValueError,
            match="Cannot add CachePolicies with different lock implementations.",
        ):
            _policy = policy + TaskSource().configure(lock_manager="other_locks")

        with pytest.raises(
            ValueError,
            match="Cannot add CachePolicies with different storage locations.",
        ):
            _policy = policy + TaskSource().configure(key_storage="other_storage")

        with pytest.raises(
            ValueError,
            match="Cannot add CachePolicies with different isolation levels.",
        ):
            _policy = policy + TaskSource().configure(isolation_level="READ_COMMITTED")

    def test_configure_returns_new_policy(self):
        policy = Inputs()
        new_policy = policy.configure(key_storage="new_storage")
        assert policy is not new_policy
