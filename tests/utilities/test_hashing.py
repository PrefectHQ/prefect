import hashlib
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

from prefect.exceptions import HashError
from prefect.utilities.hashing import file_hash, hash_objects, stable_hash


@pytest.mark.parametrize(
    "inputs,hash_algo,expected",
    [
        (("hello",), None, "5d41402abc4b2a76b9719d911017c592"),
        (("goodbye",), None, "69faab6268350295550de7d587bc323d"),
        ((b"goodbye",), None, "69faab6268350295550de7d587bc323d"),
        (("hello", "goodbye"), None, "441add4718519b71e42d329a834d6d5e"),
        (("hello", b"goodbye"), None, "441add4718519b71e42d329a834d6d5e"),
        (("goodbye", "hello"), None, "c04d8ccb6b9368703e62be93358094f9"),
        (
            ("goodbye", "hello"),
            hashlib.sha256,
            "b0ea3cd336c7962e2be976c5ee262bb986df79ea32d1fda1872cf146d982a641",
        ),
        (
            ("hello", b"goodbye"),
            hashlib.sha256,
            "3e4dc8cb9fce3f3e0aea6905faf58fd5baba4981c4f043ae03f58ef6a331de2f",
        ),
    ],
)
def test_stable_hash(inputs, hash_algo, expected):
    if hash_algo is None:
        assert stable_hash(*inputs) == expected
    else:
        assert stable_hash(*inputs, hash_algo=hash_algo) == expected


class TestFileHash:
    def test_file_hash_returns_string(self):
        assert isinstance(file_hash(__file__), str)

    def test_file_hash_requires_path(self):
        with pytest.raises(TypeError, match="path"):
            file_hash()

    def test_file_hash_raises_if_path_doesnt_exist(self, tmp_path):
        fake_path = tmp_path.joinpath("foobar.txt")

        with pytest.raises(FileNotFoundError):
            file_hash(path=fake_path)

    def test_file_hash_hashes(self, tmp_path):
        with open(tmp_path.joinpath("test.py"), "w") as f:
            f.write("0")

        val = file_hash(tmp_path.joinpath("test.py"))
        assert val == hashlib.md5(b"0").hexdigest()
        # Check if the hash is stable
        assert val == "cfcd208495d565ef66e7dff9f98764da"


class TestHashObjects:
    def test_hash_objects_handles_unhashable_objects_gracefully(self):
        """Test that unhashable objects return None by default"""
        lock = threading.Lock()
        result = hash_objects({"data": "hello", "lock": lock})
        assert result is None

    def test_hash_objects_raises_with_helpful_message(self):
        """Test that unhashable objects raise HashError when raise_on_failure=True"""
        lock = threading.Lock()
        mock_file = MagicMock()
        mock_file.__str__ = lambda _: "<file object>"

        with pytest.raises(HashError) as exc:
            hash_objects(
                {"data": "hello", "lock": lock, "file": mock_file},
                raise_on_failure=True,
            )

        error_msg = str(exc.value)
        assert "Unable to create hash" in error_msg
        assert "JSON error" in error_msg
        assert "Pickle error" in error_msg

    @pytest.mark.parametrize(
        "a,b",
        [
            ((1, 2, 3), [1, 2, 3]),
            ({"x": (1, 2, 3)}, {"x": [1, 2, 3]}),
            ({"x": [(1, 2)]}, {"x": [[1, 2]]}),
            ({1: "a", 2: "b"}, {"1": "a", "2": "b"}),
            ({True: "a"}, {"true": "a"}),
            ({None: "a"}, {"null": "a"}),
            ({1: "a"}, {True: "a"}),
            ({"x": {1: "a"}}, {"x": {"1": "a"}}),
            ((1, 2), {"__tuple__": [1, 2]}),
            ({1: "a"}, {"__dict__": [[1, "a"]]}),
            (((1, 2),), ({"__tuple__": [1, 2]},)),
            ({1: {"__dict__": [[1, "a"]]}}, {1: {1: "a"}}),
            ({1, 2}, [1, 2]),
            (frozenset({"a"}), ["a"]),
            ({1, 2}, {"__set__": [1, 2]}),
            ({1, 2}, frozenset({1, 2})),
            (frozenset({1, 2}), {"__frozenset__": [1, 2]}),
        ],
    )
    def test_hash_objects_distinguishes_types_json_conflates(self, a, b):
        assert hash_objects(a) != hash_objects(b)
        assert hash_objects(x=a) != hash_objects(x=b)

    def test_hash_objects_sets_ignore_iteration_order(self):
        assert hash_objects({1, "b", None}) == hash_objects({None, "b", 1})
        assert hash_objects(frozenset({1, 2})) == hash_objects(frozenset({2, 1}))
        assert hash_objects({1, 2}) != hash_objects({1, 3})

    def test_hash_objects_reads_set_items_once(self):
        # A generator can only be consumed once; encoding it twice would hash
        # the exhausted generator and make different inputs collide
        assert hash_objects({(x for x in [1])}) != hash_objects({(x for x in [2])})

    def test_hash_objects_leaves_set_iterators_for_pickle_fallback(self):
        # `a` can't be JSON-encoded, so these are hashed with cloudpickle, which
        # must still see each iterator unread
        assert hash_objects({"a": object(), "z": {iter([1])}}) != hash_objects(
            {"a": object(), "z": {iter([2])}}
        )

    def test_hash_objects_set_subclass_keeps_its_own_state(self):
        @dataclass(frozen=True)
        class LabeledSet(frozenset):
            label: str = ""

        train = LabeledSet([1, 2])
        object.__setattr__(train, "label", "train")
        test = LabeledSet([1, 2])
        object.__setattr__(test, "label", "test")

        assert hash_objects(train) != hash_objects(test)

    def test_hash_objects_set_members_keep_their_own_state(self):
        @dataclass(frozen=True)
        class Batch:
            items: Any

        class Point(tuple):
            def __new__(cls, x, label):
                point = super().__new__(cls, (x,))
                point.label = label
                return point

            def __hash__(self):
                return hash((tuple(self), self.label))

        # `a` can't be JSON-encoded, so these are hashed with cloudpickle, which
        # must still see the iterator inside each member unread
        assert hash_objects({"a": object(), "z": {Batch(iter([1]))}}) != hash_objects(
            {"a": object(), "z": {Batch(iter([2]))}}
        )
        assert hash_objects({Point(1, "train")}) == hash_objects({Point(1, "train")})

    def test_hash_objects_sets_are_stable_across_hash_seeds(self):
        # Str set iteration order changes with PYTHONHASHSEED, so a set input must
        # not make the cache key depend on which process computed it
        code = (
            "from prefect.utilities.hashing import hash_objects; "
            "print(hash_objects({'alpha', 'beta', 'gamma', 'delta'}), "
            "hash_objects(x=[frozenset({'alpha', 'beta', 'gamma'})]), "
            "hash_objects({b'alpha', b'beta', b'gamma', b'delta'}))"
        )
        hashes = {
            subprocess.check_output(
                [sys.executable, "-c", code],
                env={**os.environ, "PYTHONHASHSEED": seed},
                text=True,
            ).strip()
            for seed in ("1", "2", "3", "4")
        }
        assert len(hashes) == 1

    def test_hash_objects_non_string_key_dicts_ignore_insertion_order(self):
        assert hash_objects({1: "a", "b": 2, None: 3}) == hash_objects(
            {None: 3, "b": 2, 1: "a"}
        )

    @pytest.mark.parametrize(
        "value,expected",
        [
            ({"__tuple__": [1, 2]}, "0ec37ee9aedc75d89ae93290c56c0bfa"),
            ({"a": {"__dict__": [[1, "a"]]}}, "27b3f9b96b0f98ea554f86eb4f8555ca"),
        ],
    )
    def test_hash_objects_is_unchanged_for_json_native_inputs_using_tag_keys(
        self, value, expected
    ):
        assert hash_objects(value) == expected

    def test_hash_objects_is_unchanged_for_json_native_inputs(self):
        assert (
            hash_objects({"x": [1, 2, 3], "y": {"z": None}}, k={"q": [1]})
            == "545bbf5dffb19812091387db64bb8755"
        )

    def test_hash_objects_falls_back_to_pickle_for_unsupported_keys(self):
        assert hash_objects({(1, 2): "a"}) == hash_objects({(1, 2): "a"})
        assert hash_objects({(1, 2): "a"}) != hash_objects({(1, 3): "a"})

    def test_hash_objects_handles_self_referential_containers(self):
        data: list[object] = [1]
        data.append(data)
        assert hash_objects(data) is not None
