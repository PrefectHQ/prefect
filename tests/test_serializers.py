import base64
import io
import json
import subprocess
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Generic, TypeVar
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel, ValidationError, field_validator

from prefect.serializers import (
    CompressedSerializer,
    JSONSerializer,
    PickleSerializer,
    Serializer,
    prefect_json_object_decoder,
    prefect_json_object_encoder,
)
from prefect.testing.utilities import exceptions_equal
from prefect.utilities.dispatch import get_registry_for_type
from prefect.utilities.importtools import to_qualified_name

# Freeze a UUID for deterministic tests
TEST_UUID = uuid.UUID("a53e3495-d681-4a53-84b8-9d9542f7237c")


class MyModel(BaseModel):
    x: int
    y: uuid.UUID


T = TypeVar("T")


class GenericResult(BaseModel, Generic[T]):
    """Generic model for testing JSON serialization of parameterized types."""

    data: T | None = None
    message: str = ""


@dataclass
class MyDataclass:
    x: int
    y: str


@dataclass
class GenericDataclass(Generic[T]):
    """Generic dataclass for testing non-Pydantic generic serialization."""

    data: T


@dataclass
class MyDataclassBytes:
    x: int
    y: bytes


# Simple test cases that all serializers should support roundtrips for
SERIALIZER_TEST_CASES = [
    1,
    "test",
    {"foo": "bar"},
    ["x", "y"],
    TEST_UUID,
    MyModel(x=1, y=TEST_UUID),
    MyDataclass(x=1, y="test"),
    "test string".encode("utf-8"),
    "test string".encode("ASCII"),
    MyDataclassBytes(x=1, y="test".encode("utf-8")),
]

# Exceptions are a little trickier to compare, so we test them separately
EXCEPTION_TEST_CASES = [Exception("foo"), ValueError("bar")]


class _CustomMultiArgError(Exception):
    def __init__(self, code: int, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class _CustomKwOnlyError(Exception):
    def __init__(self, message: str, *, context: Any) -> None:
        super().__init__(message)
        self.context = context


class _CustomOSError(OSError):
    def __init__(self, message: str, *, context: Any) -> None:
        super().__init__(message)
        self.context = context


complex_str = """
def dog(some_param: str) -> int:
    print('woof!' + some_param)
    print('These are complex chars: !@#$%^&*()_+-')
"""


class TestBaseSerializer:
    @pytest.fixture(autouse=True)
    def restore_dispatch_registry(self):
        # Clears serializers defined in tests below to prevent warnings on collision
        before = get_registry_for_type(Serializer).copy()

        yield

        registry = get_registry_for_type(Serializer)
        registry.clear()
        registry.update(before)

    def test_serializers_do_not_allow_extra_fields(self):
        class Foo(Serializer):
            type: str = "foo"

            def dumps(self, obj):
                pass

            def loads(self, obj):
                pass

        with pytest.raises(ValidationError):
            Foo(x="test")

    def test_serializers_can_be_created_by_dict(self):
        class Foo(BaseModel):
            serializer: Serializer

        class Bar(Serializer):
            type: str = "bar"

            def dumps(self, obj):
                pass

            def loads(self, obj):
                pass

        model = Foo(serializer={"type": "bar"})
        assert isinstance(model.serializer, Bar)

    def test_serializers_can_be_created_by_object(self):
        class Foo(BaseModel):
            serializer: Serializer

        class Bar(Serializer):
            type: str = "bar"

            def dumps(self, obj):
                pass

            def loads(self, obj):
                pass

        model = Foo(serializer=Bar())
        assert isinstance(model.serializer, Bar)

    def test_serializers_can_be_created_by_type_string(self):
        class Foo(BaseModel):
            serializer: Serializer

            @field_validator("serializer", mode="before")
            def cast_type_to_dict(cls, value):
                if isinstance(value, str):
                    return {"type": value}
                return value

        class Bar(Serializer):
            type: str = "bar"

            def dumps(self, obj):
                pass

            def loads(self, obj):
                pass

        model = Foo(serializer="bar")
        assert isinstance(model.serializer, Bar)

    def test_unknown_serializers_raise_validation_error(self):
        with pytest.raises(ValidationError, match="type"):
            Serializer(type="a-custom-serializer", foo="bar")


class TestPickleSerializer:
    @pytest.mark.parametrize("data", SERIALIZER_TEST_CASES)
    def test_simple_roundtrip(self, data):
        serializer = PickleSerializer()
        serialized = serializer.dumps(data)
        assert serializer.loads(serialized) == data

    @pytest.mark.parametrize("data", EXCEPTION_TEST_CASES)
    def test_exception_roundtrip(self, data):
        serializer = PickleSerializer()
        serialized = serializer.dumps(data)
        assert exceptions_equal(serializer.loads(serialized), data)

    @pytest.mark.parametrize("data", SERIALIZER_TEST_CASES)
    def test_simple_roundtrip_with_builtin_pickle(self, data):
        serializer = PickleSerializer(picklelib="pickle")
        serialized = serializer.dumps(data)
        assert serializer.loads(serialized) == data

    def test_picklelib_must_be_string(self):
        import pickle

        with pytest.raises(ValueError):
            PickleSerializer(picklelib=pickle)

    def test_picklelib_is_used(self, monkeypatch: pytest.MonkeyPatch):
        dumps = MagicMock(return_value=b"test")
        loads = MagicMock(return_value="test")
        monkeypatch.setattr("pickle.dumps", dumps)
        monkeypatch.setattr("pickle.loads", loads)
        serializer = PickleSerializer(picklelib="pickle")
        serializer.dumps("test")
        dumps.assert_called_once_with("test")
        serializer.loads(b"test")
        loads.assert_called_once_with(base64.decodebytes(b"test"))

    def test_picklelib_must_implement_dumps(self, monkeypatch: pytest.MonkeyPatch):
        import pickle

        monkeypatch.delattr(pickle, "dumps")
        with pytest.raises(
            ValueError,
            match="Pickle library at 'pickle' does not have a 'dumps' method.",
        ):
            PickleSerializer(picklelib="pickle")

    def test_picklelib_must_implement_loads(self, monkeypatch: pytest.MonkeyPatch):
        import pickle

        monkeypatch.delattr(pickle, "loads")
        with pytest.raises(
            ValueError,
            match="Pickle library at 'pickle' does not have a 'loads' method.",
        ):
            PickleSerializer(picklelib="pickle")


class TestJSONSerializer:
    @pytest.mark.parametrize("data", SERIALIZER_TEST_CASES)
    def test_simple_roundtrip(self, data: Any):
        serializer = JSONSerializer()
        serialized = serializer.dumps(data)
        assert serializer.loads(serialized) == data

    @pytest.mark.parametrize("data", EXCEPTION_TEST_CASES)
    def test_exception_roundtrip(self, data: Any):
        serializer = JSONSerializer()
        serialized = serializer.dumps(data)
        assert exceptions_equal(serializer.loads(serialized), data)

    @pytest.mark.parametrize(
        "data",
        [
            complex_str.encode("utf-8"),
            complex_str.encode("ASCII"),
            complex_str.encode("latin_1"),
            [complex_str.encode("utf-8")],
            {"key": complex_str.encode("ASCII")},
        ],
    )
    def test_simple_roundtrip_with_complex_bytes(self, data: Any):
        serializer = JSONSerializer()
        serialized = serializer.dumps(data)
        assert serializer.loads(serialized) == data

    def test_reads_result_with_legacy_json_backend(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setitem(sys.modules, "orjson", None)
        serializer = JSONSerializer(
            jsonlib="orjson", object_encoder=None, object_decoder=None
        )
        assert serializer.loads('{"notes":["café",null]}'.encode()) == {
            "notes": ["café", None]
        }

    def test_uses_alternative_json_library(self, monkeypatch: pytest.MonkeyPatch):
        dumps_mock = MagicMock()
        loads_mock = MagicMock()
        backend = MagicMock(dumps=dumps_mock, loads=loads_mock)
        monkeypatch.setitem(sys.modules, "custom_json", backend)
        serializer = JSONSerializer(jsonlib="custom_json")
        serializer.dumps("test")
        serializer.loads(b"test")
        dumps_mock.assert_called_once_with("test", default=prefect_json_object_encoder)
        loads_mock.assert_called_once_with(
            "test", object_hook=prefect_json_object_decoder
        )

    def test_json_serializer_does_not_consume_iobase_objects(self):
        serializer = JSONSerializer()
        string_io_content = "hello world from unit test"
        string_io = io.StringIO(string_io_content)
        data_with_stream = {"my_stream": string_io, "other_data": 123}

        string_io.seek(0)
        assert string_io.tell() == 0, "Initial seek(0) failed"

        serialized_data = serializer.dumps(data_with_stream)

        assert string_io.tell() == 0, "Stream pointer moved after dumps()"
        assert string_io.read() == string_io_content, (
            "Stream content changed or was consumed after dumps()"
        )
        string_io.seek(0)

        deserialized_data = json.loads(serialized_data.decode())

        deserialized_stream_placeholder: dict[str, Any] = deserialized_data.get(
            "my_stream"
        )

        assert isinstance(deserialized_stream_placeholder, dict), (
            f"Deserialized 'my_stream' should be a dict placeholder, "
            f"but got {type(deserialized_stream_placeholder)}"
        )

        assert deserialized_stream_placeholder.get("__class__") == to_qualified_name(
            io.StringIO
        ), (
            f"Placeholder __class__ ('{deserialized_stream_placeholder.get('__class__')}') "
            f"does not match expected ('{to_qualified_name(io.StringIO)}')"
        )

        placeholder_data_string = deserialized_stream_placeholder.get("data")
        assert isinstance(placeholder_data_string, str), (
            f"Placeholder data field should be a string, "
            f"but got {type(placeholder_data_string)}"
        )

        expected_placeholder_prefix = "<Prefect IOStream Placeholder:"
        expected_placeholder_type_info = f"type={string_io.__class__.__name__}"
        expected_placeholder_repr_info = f"repr={repr(string_io)}"
        expected_placeholder_suffix = "(original content not read)>"

        assert expected_placeholder_prefix in placeholder_data_string, (
            f"Placeholder prefix '{expected_placeholder_prefix}' missing in placeholder string: {placeholder_data_string}"
        )
        assert expected_placeholder_type_info in placeholder_data_string, (
            f"Expected type info '{expected_placeholder_type_info}' not in placeholder string: {placeholder_data_string}"
        )
        assert expected_placeholder_repr_info in placeholder_data_string, (
            f"Expected repr info '{expected_placeholder_repr_info}' not in placeholder string: {placeholder_data_string}"
        )
        assert expected_placeholder_suffix in placeholder_data_string, (
            f"Placeholder suffix '{expected_placeholder_suffix}' missing in placeholder string: {placeholder_data_string}"
        )

        assert deserialized_data.get("other_data") == 123, "Other data was altered"

    def test_allows_custom_encoder(self, monkeypatch: pytest.MonkeyPatch):
        fake_object_encoder = MagicMock(return_value="foobar!")
        prefect_object_encoder = MagicMock()

        monkeypatch.setattr(
            "prefect.serializers.fake_object_encoder",
            fake_object_encoder,
            raising=False,
        )
        monkeypatch.setattr(
            "prefect.serializers.prefect_json_object_encoder",
            prefect_object_encoder,
        )

        serializer = JSONSerializer(
            object_encoder="prefect.serializers.fake_object_encoder"
        )

        # Encoder hooks are only called for unsupported objects
        obj = uuid.uuid4()
        result = serializer.dumps(obj)
        assert result == b'"foobar!"'
        prefect_object_encoder.assert_not_called()
        fake_object_encoder.assert_called_once_with(obj)

    def test_allows_custom_decoder(self, monkeypatch: pytest.MonkeyPatch):
        fake_object_decoder = MagicMock(return_value="test")
        prefect_object_decoder = MagicMock()

        monkeypatch.setattr(
            "prefect.serializers.fake_object_decoder",
            fake_object_decoder,
            raising=False,
        )

        monkeypatch.setattr(
            "prefect.serializers.prefect_json_object_decoder",
            prefect_object_decoder,
        )

        serializer = JSONSerializer(
            object_decoder="prefect.serializers.fake_object_decoder"
        )

        # Decoder hooks are only called for dicts
        assert serializer.loads(json.dumps({"foo": "bar"}).encode()) == "test"
        fake_object_decoder.assert_called_once_with({"foo": "bar"})
        prefect_object_decoder.assert_not_called()

    def test_allows_custom_kwargs(self, monkeypatch: pytest.MonkeyPatch):
        dumps_mock = MagicMock()
        loads_mock = MagicMock()
        monkeypatch.setattr("json.dumps", dumps_mock)
        monkeypatch.setattr("json.loads", loads_mock)
        serializer = JSONSerializer(
            dumps_kwargs={"foo": "bar"}, loads_kwargs={"bar": "foo"}
        )
        serializer.dumps("test")
        serializer.loads(b"test")
        dumps_mock.assert_called_once_with(
            "test", default=prefect_json_object_encoder, foo="bar"
        )
        loads_mock.assert_called_once_with(
            "test", object_hook=prefect_json_object_decoder, bar="foo"
        )

    def test_does_not_allow_object_hook_collision(self):
        with pytest.raises(ValidationError):
            JSONSerializer(loads_kwargs={"object_hook": "foo"})

    def test_does_not_allow_default_collision(self):
        with pytest.raises(ValidationError):
            JSONSerializer(dumps_kwargs={"default": "foo"})

    def test_pydantic_generic_model_roundtrip(self):
        """Test that Pydantic generic models with type parameters can be serialized.

        Regression test for: https://github.com/PrefectHQ/prefect/issues/XXXX

        When using parameterized generics like `APIResult[str]`, the class name
        includes brackets which cannot be imported. The serializer should extract
        the origin class for proper roundtrip serialization.
        """
        serializer = JSONSerializer()

        # Test with concrete type parameter
        result = GenericResult[str](data="hello", message="success")
        serialized = serializer.dumps(result)

        # Verify the serialized class name doesn't include type parameters
        decoded = json.loads(serialized)
        assert "[" not in decoded["__class__"], (
            f"Class name should not contain brackets: {decoded['__class__']}"
        )

        # Verify roundtrip works
        loaded = serializer.loads(serialized)
        assert loaded.data == "hello"
        assert loaded.message == "success"

    def test_dataclass_generic_model_roundtrip(self):
        """Test that non-Pydantic generic models still work correctly.

        Ensures the fix for Pydantic generics doesn't break standard
        Generic dataclasses, which don't have the bracketed name issue.
        """
        serializer = JSONSerializer()

        # Non-Pydantic generics don't create distinct classes per parameterization
        result = GenericDataclass[str](data="hello")
        serialized = serializer.dumps(result)

        # Verify roundtrip works
        loaded = serializer.loads(serialized)
        assert loaded.data == "hello"


class TestJSONObjectDecoderSecurity:
    def test_exc_type_rejects_non_exception_class(self):
        with pytest.raises(ValueError, match="Invalid exception type"):
            prefect_json_object_decoder(
                {"__exc_type__": "builtins.int", "message": "42"}
            )

    def test_exc_type_allows_real_exception(self):
        result = prefect_json_object_decoder(
            {"__exc_type__": "builtins.ValueError", "message": "test error"}
        )
        assert isinstance(result, ValueError)
        assert str(result) == "test error"

    def test_exception_with_multiple_args_roundtrip(self):
        serializer = JSONSerializer()

        called_proc_err = subprocess.CalledProcessError(1, ["echo", "hi"])
        decoded_proc = serializer.loads(serializer.dumps(called_proc_err))
        assert isinstance(decoded_proc, subprocess.CalledProcessError)
        assert decoded_proc.returncode == 1
        assert decoded_proc.cmd == ["echo", "hi"]

        multi_val_err = ValueError("first", "second")
        decoded_val = serializer.loads(serializer.dumps(multi_val_err))
        assert isinstance(decoded_val, ValueError)
        assert decoded_val.args == ("first", "second")

    def test_exception_with_custom_required_params_roundtrip(self):
        serializer = JSONSerializer()

        multi_err = _CustomMultiArgError(404, "not found")
        decoded_multi = serializer.loads(serializer.dumps(multi_err))
        assert isinstance(decoded_multi, _CustomMultiArgError)
        assert str(decoded_multi) == "404: not found"

        kw_err = _CustomKwOnlyError("failed", context={"step": 1})
        decoded_kw = serializer.loads(serializer.dumps(kw_err))
        assert isinstance(decoded_kw, _CustomKwOnlyError)
        assert str(decoded_kw) == "failed"

    def test_exception_with_unserializable_args_falls_back_cleanly(self):
        serializer = JSONSerializer()
        err = ValueError("boom", object())
        decoded = serializer.loads(serializer.dumps(err))
        assert isinstance(decoded, ValueError)
        assert "boom" in str(decoded)

    def test_exception_preserves_filesystem_diagnostic_and_handles_edge_cases(self):
        serializer = JSONSerializer()

        fnf = FileNotFoundError(2, "missing", "/tmp/input.csv")
        decoded_fnf = serializer.loads(serializer.dumps(fnf))
        assert isinstance(decoded_fnf, FileNotFoundError)
        assert "/tmp/input.csv" in str(decoded_fnf)

        # Single string arg matching str(exc) omits redundant "args"
        assert prefect_json_object_encoder(ValueError("missing")) == {
            "__exc_type__": "builtins.ValueError",
            "message": "missing",
        }

        # Deeply nested exceptions serialize without exponential recursion
        nested: Exception = RuntimeError("root")
        for i in range(25):
            nested = RuntimeError(nested)
        decoded_nested = serializer.loads(serializer.dumps(nested))
        assert isinstance(decoded_nested, RuntimeError)
        assert "root" in str(decoded_nested)

        # Cyclic container in args falls back to message-only without RecursionError
        cyclic: list[Any] = []
        cyclic_err = ValueError(cyclic)
        cyclic.append(cyclic_err)
        decoded_cyclic = serializer.loads(serializer.dumps(cyclic_err))
        assert isinstance(decoded_cyclic, ValueError)

        # Non-finite floats in args do not break strict allow_nan=False serializers
        strict_serializer = JSONSerializer(dumps_kwargs={"allow_nan": False})
        nan_err = ValueError(float("nan"))
        decoded_nan = strict_serializer.loads(strict_serializer.dumps(nan_err))
        assert isinstance(decoded_nan, ValueError)
        assert str(decoded_nan) == "nan"

        # C-backed exceptions whose __new__ + .args yields an empty str() preserve the message
        with pytest.raises(UnicodeDecodeError) as exc_info:
            b"\xff".decode("utf-8")
        decoded_unicode_err = serializer.loads(serializer.dumps(exc_info.value))
        assert "UnicodeDecodeError" in str(decoded_unicode_err)
        assert "invalid start byte" in str(decoded_unicode_err)

    def test_exception_rejected_by_base_exception_new_uses_generic_fallback(self):
        serializer = JSONSerializer()
        os_err = _CustomOSError("connect failed", context=object())
        decoded = serializer.loads(serializer.dumps(os_err))
        assert type(decoded) is Exception
        assert str(decoded) == "_CustomOSError: connect failed"

    def test_aiohttp_client_connector_error_falls_back_cleanly(self):
        aiohttp = pytest.importorskip("aiohttp")
        key = aiohttp.client_reqrep.ConnectionKey(
            host="127.0.0.1",
            port=12345,
            is_ssl=True,
            ssl=True,
            proxy=None,
            proxy_auth=None,
            proxy_headers_hash=None,
        )
        err = aiohttp.ClientConnectorError(
            key, ConnectionRefusedError(61, "Connect call failed")
        )
        serializer = JSONSerializer()
        decoded = serializer.loads(serializer.dumps(err))
        assert type(decoded) is Exception
        assert str(decoded) == f"ClientConnectorError: {err}"

    def test_exc_type_raises_on_unimportable_class(self):
        with pytest.raises(ValueError, match="Invalid exception type"):
            prefect_json_object_decoder(
                {"__exc_type__": "nonexistent.FakeError", "message": "test"}
            )

    def test_exc_type_raises_on_dotless_name(self):
        with pytest.raises(ValueError, match="Invalid exception type"):
            prefect_json_object_decoder({"__exc_type__": "int", "message": "test"})

    def test_class_path_handles_unimportable_class(self):
        result = prefect_json_object_decoder(
            {"__class__": "nonexistent.Module", "data": {}}
        )
        assert result == {"__class__": "nonexistent.Module", "data": {}}

    def test_class_path_handles_dotless_name(self):
        result = prefect_json_object_decoder({"__class__": "int", "data": {}})
        assert result == {"__class__": "int", "data": {}}


class TestCompressedSerializer:
    @pytest.mark.parametrize("data", SERIALIZER_TEST_CASES)
    def test_simple_roundtrip(self, data: Any):
        serializer = CompressedSerializer(serializer="pickle")
        serialized = serializer.dumps(data)
        assert serializer.loads(serialized) == data

    @pytest.mark.parametrize("lib", ["bz2", "lzma", "zlib"])
    def test_allows_stdlib_compression_libraries(self, lib):
        serializer = CompressedSerializer(compressionlib=lib, serializer="pickle")
        serialized = serializer.dumps("test")
        assert serializer.loads(serialized) == "test"

    def test_uses_alternative_compression_library(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        compress_mock = MagicMock(return_value=b"test")
        decompress_mock = MagicMock(return_value=PickleSerializer().dumps("test"))
        monkeypatch.setattr("zlib.compress", compress_mock)
        monkeypatch.setattr("zlib.decompress", decompress_mock)
        serializer = CompressedSerializer(compressionlib="zlib", serializer="pickle")
        serializer.dumps("test")
        serializer.loads(b"test")
        compress_mock.assert_called_once()
        decompress_mock.assert_called_once()

    def test_uses_given_serializer(self, monkeypatch: pytest.MonkeyPatch):
        compress_mock = MagicMock(return_value=b"test")
        decompress_mock = MagicMock(return_value=JSONSerializer().dumps("test"))
        monkeypatch.setattr("zlib.compress", compress_mock)
        monkeypatch.setattr("zlib.decompress", decompress_mock)
        serializer = CompressedSerializer(compressionlib="zlib", serializer="json")
        serializer.dumps("test")
        serializer.loads(b"test")
        compress_mock.assert_called_once()
        decompress_mock.assert_called_once()

    def test_pickle_shorthand(self):
        serializer = Serializer(type="compressed/pickle")
        assert isinstance(serializer, CompressedSerializer)
        assert isinstance(serializer.serializer, PickleSerializer)

    def test_json_shorthand(self):
        serializer = Serializer(type="compressed/json")
        assert isinstance(serializer, CompressedSerializer)
        assert isinstance(serializer.serializer, JSONSerializer)
