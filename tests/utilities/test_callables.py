import datetime
import sys
from collections import deque
from datetime import timezone
from enum import Enum
from pathlib import Path
from textwrap import dedent
from typing import Annotated, Any, Callable, Dict, List, Optional, Tuple, Union

import pytest
from pydantic import BaseModel, Field, SecretStr

from prefect.exceptions import ParameterBindError
from prefect.types._datetime import Date, DateTime, Duration
from prefect.utilities import callables


class TestFunctionToSchema:
    def test_simple_function_with_no_arguments(self):
        def f():
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "properties": {},
            "title": "Parameters",
            "type": "object",
            "definitions": {},
        }

    def test_function_with_pydantic_base_model_collisions(self):
        # TODO: this test actually fails with pydantic v2 attributes like model_dump
        # and friends.  We need a new test for these.
        def f(
            json,
            copy,
            parse_obj,
            parse_raw,
            parse_file,
            from_orm,
            schema,
            schema_json,
            construct,
            validate,
            foo,
        ):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "json": {"title": "json", "position": 0},
                "copy": {"title": "copy", "position": 1},
                "parse_obj": {"title": "parse_obj", "position": 2},
                "parse_raw": {"title": "parse_raw", "position": 3},
                "parse_file": {"title": "parse_file", "position": 4},
                "from_orm": {"title": "from_orm", "position": 5},
                "schema": {"title": "schema", "position": 6},
                "schema_json": {"title": "schema_json", "position": 7},
                "construct": {"title": "construct", "position": 8},
                "validate": {"title": "validate", "position": 9},
                "foo": {"title": "foo", "position": 10},
            },
            "required": [
                "json",
                "copy",
                "parse_obj",
                "parse_raw",
                "parse_file",
                "from_orm",
                "schema",
                "schema_json",
                "construct",
                "validate",
                "foo",
            ],
            "definitions": {},
        }

    def test_function_with_one_required_argument(self):
        def f(x):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"title": "x", "position": 0}},
            "required": ["x"],
            "definitions": {},
        }

    def test_function_with_one_optional_argument(self):
        def f(x=42):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"default": 42, "position": 0, "title": "x"}},
            "definitions": {},
        }

    def test_function_with_one_optional_annotated_argument(self):
        def f(x: int = 42):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "default": 42,
                    "position": 0,
                    "title": "x",
                    "type": "integer",
                }
            },
            "definitions": {},
        }

    def test_function_with_two_arguments(self):
        def f(x: int, y: float = 5.0):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {"title": "x", "type": "integer", "position": 0},
                "y": {"title": "y", "default": 5.0, "type": "number", "position": 1},
            },
            "required": ["x"],
            "definitions": {},
        }

    def test_function_with_datetime_arguments(self):
        def f(
            x: datetime.datetime,
            y: DateTime = DateTime(2025, 1, 1, tzinfo=timezone.utc),
            z: datetime.timedelta = datetime.timedelta(seconds=5),
        ):
            pass

        schema = callables.parameter_schema(f)
        expected_schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "format": "date-time",
                    "position": 0,
                    "title": "x",
                    "type": "string",
                },
                "y": {
                    "default": "2025-01-01T00:00:00Z",
                    "format": "date-time",
                    "position": 1,
                    "title": "y",
                    "type": "string",
                },
                "z": {
                    "default": "PT5S",
                    "format": "duration",
                    "position": 2,
                    "title": "z",
                    "type": "string",
                },
            },
            "required": ["x"],
            "definitions": {},
        }
        assert schema.model_dump_for_openapi() == expected_schema

    def test_function_with_enum_argument(self):
        class Color(Enum):
            RED = "RED"
            GREEN = "GREEN"
            BLUE = "BLUE"

        def f(x: Color = "RED"):
            pass

        schema = callables.parameter_schema(f)

        expected_schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "$ref": "#/definitions/Color",
                    "default": "RED",
                    "position": 0,
                    "title": "x",
                }
            },
            "definitions": {
                "Color": {
                    "enum": ["RED", "GREEN", "BLUE"],
                    "title": "Color",
                    "type": "string",
                    "x-enum-varnames": ["RED", "GREEN", "BLUE"],
                }
            },
        }

        assert schema.model_dump_for_openapi() == expected_schema

    def test_function_with_enum_argument_includes_member_names(self):
        class Color(Enum):
            RED = 1
            GREEN = 2

        class Size(str, Enum):
            SMALL = "s"
            LARGE = "l"

        def f(color: Color, size: Size = Size.SMALL):
            pass

        schema = callables.parameter_schema(f)

        assert schema.definitions == {
            "Color": {
                "enum": [1, 2],
                "title": "Color",
                "type": "integer",
                "x-enum-varnames": ["RED", "GREEN"],
            },
            "Size": {
                "enum": ["s", "l"],
                "title": "Size",
                "type": "string",
                "x-enum-varnames": ["SMALL", "LARGE"],
            },
        }

    def test_function_with_generic_arguments(self):
        def f(
            a: List[str],
            b: Dict[str, Any],
            c: Any,
            d: Tuple[int, float],
            e: Union[str, bytes, int],
        ):
            pass

        schema = callables.parameter_schema(f)

        expected_schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "a": {
                    "items": {"type": "string"},
                    "position": 0,
                    "title": "a",
                    "type": "array",
                },
                "b": {
                    "additionalProperties": True,
                    "position": 1,
                    "title": "b",
                    "type": "object",
                },
                "c": {"position": 2, "title": "c"},
                "d": {
                    "maxItems": 2,
                    "minItems": 2,
                    "position": 3,
                    "prefixItems": [{"type": "integer"}, {"type": "number"}],
                    "title": "d",
                    "type": "array",
                },
                "e": {
                    "anyOf": [
                        {"type": "string"},
                        {"format": "binary", "type": "string"},
                        {"type": "integer"},
                    ],
                    "position": 4,
                    "title": "e",
                },
            },
            "required": ["a", "b", "c", "d", "e"],
            "definitions": {},
        }

        assert schema.model_dump_for_openapi() == expected_schema

    def test_function_with_user_defined_type(self):
        class Foo:
            y: int

        def f(x: Foo):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "definitions": {},
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"title": "x", "position": 0}},
            "required": ["x"],
        }

    def test_function_with_callable_parameter(self):
        def f(handler: Optional[Callable] = None, name: str = "default"):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "definitions": {},
            "properties": {
                "handler": {"default": None, "position": 0, "title": "handler"},
                "name": {
                    "default": "default",
                    "position": 1,
                    "title": "name",
                    "type": "string",
                },
            },
            "title": "Parameters",
            "type": "object",
        }

    def test_function_with_user_defined_pydantic_model(self):
        class Foo(BaseModel):
            y: int
            z: str

        def f(x: Foo):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "definitions": {
                "Foo": {
                    "properties": {
                        "y": {"title": "Y", "type": "integer"},
                        "z": {"title": "Z", "type": "string"},
                    },
                    "required": ["y", "z"],
                    "title": "Foo",
                    "type": "object",
                }
            },
            "properties": {
                "x": {
                    "$ref": "#/definitions/Foo",
                    "title": "x",
                    "position": 0,
                }
            },
            "required": ["x"],
            "title": "Parameters",
            "type": "object",
        }

    def test_function_with_pydantic_model_default_across_v1_and_v2(self):
        # this import ensures this test imports the installed version of
        # pydantic (not pydantic.v1) and allows us to test that we
        # generate consistent schemas across v1 and v2

        class Foo(BaseModel):
            bar: str

        def f(foo: Foo = Foo(bar="baz")): ...

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "foo": {
                    "$ref": "#/definitions/Foo",
                    "default": {"bar": "baz"},
                    "position": 0,
                    "title": "foo",
                }
            },
            "definitions": {
                "Foo": {
                    "properties": {"bar": {"title": "Bar", "type": "string"}},
                    "required": ["bar"],
                    "title": "Foo",
                    "type": "object",
                }
            },
        }

    def test_function_with_complex_args_across_v1_and_v2(self):
        # this import ensures this test imports the installed version of
        # pydantic (not pydantic.v1) and allows us to test that we
        # generate consistent schemas across v1 and v2

        class Foo(BaseModel):
            bar: str

        class Color(Enum):
            RED = "RED"
            GREEN = "GREEN"
            BLUE = "BLUE"

        def f(
            a: int,
            s: list[None],
            m: Foo,
            i: int = 0,
            x: float = 1.0,
            model: Foo = Foo(bar="bar"),
            pdt: DateTime = DateTime(2025, 1, 1, tzinfo=timezone.utc),
            pdate: Date = Date(2025, 1, 1),
            pduration: Duration = Duration(seconds=5),
            c: Color = Color.BLUE,
        ): ...

        datetime_schema = {
            "title": "pdt",
            "default": "2025-01-01T00:00:00+00:00",
            "position": 6,
            "type": "string",
            "format": "date-time",
        }
        duration_schema = {
            "title": "pduration",
            "default": 5.0,
            "position": 8,
            "type": "number",
            "format": "time-delta",
        }
        enum_schema = {
            "enum": ["RED", "GREEN", "BLUE"],
            "title": "Color",
            "type": "string",
            "description": "An enumeration.",
            "x-enum-varnames": ["RED", "GREEN", "BLUE"],
        }

        # these overrides represent changes in how pydantic generates schemas in v2
        datetime_schema["default"] = "2025-01-01T00:00:00Z"
        duration_schema["default"] = "PT5S"
        duration_schema["type"] = "string"
        duration_schema["format"] = "duration"
        enum_schema.pop("description")

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "a": {"position": 0, "title": "a", "type": "integer"},
                "s": {
                    "items": {"type": "null"},
                    "position": 1,
                    "title": "s",
                    "type": "array",
                },
                "m": {
                    "$ref": "#/definitions/Foo",
                    "position": 2,
                    "title": "m",
                },
                "i": {"default": 0, "position": 3, "title": "i", "type": "integer"},
                "x": {"default": 1.0, "position": 4, "title": "x", "type": "number"},
                "model": {
                    "$ref": "#/definitions/Foo",
                    "default": {"bar": "bar"},
                    "position": 5,
                    "title": "model",
                },
                "pdt": datetime_schema,
                "pdate": {
                    "title": "pdate",
                    "default": "2025-01-01",
                    "position": 7,
                    "type": "string",
                    "format": "date",
                },
                "pduration": duration_schema,
                "c": {
                    "title": "c",
                    "default": "BLUE",
                    "position": 9,
                    "$ref": "#/definitions/Color",
                },
            },
            "required": ["a", "s", "m"],
            "definitions": {
                "Foo": {
                    "properties": {"bar": {"title": "Bar", "type": "string"}},
                    "required": ["bar"],
                    "title": "Foo",
                    "type": "object",
                },
                "Color": enum_schema,
            },
        }

    def test_function_with_secretstr(self):
        def f(x: SecretStr):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "title": "x",
                    "position": 0,
                    "format": "password",
                    "type": "string",
                    "writeOnly": True,
                },
            },
            "required": ["x"],
            "definitions": {},
        }

    @pytest.mark.skipif(
        sys.version_info >= (3, 14),
        reason="pydantic v1 is not supported in Python 3.14+",
    )
    def test_function_with_v1_secretstr_from_compat_module(self):
        import pydantic.v1 as pydantic

        def f(x: pydantic.SecretStr):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "title": "x",
                    "position": 0,
                    "type": "string",
                    "writeOnly": True,
                    "format": "password",
                },
            },
            "required": ["x"],
            "definitions": {},
        }

    def test_function_with_variadic_arguments(self):
        def f(x: int, *args, **kwargs):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {"title": "x", "type": "integer", "position": 0},
                "args": {
                    "title": "args",
                    "type": "array",
                    "items": {},
                    "default": [],
                    "position": 1,
                },
                "kwargs": {
                    "title": "kwargs",
                    "type": "object",
                    "additionalProperties": True,
                    "default": {},
                    "position": 2,
                },
            },
            "required": ["x"],
            "definitions": {},
        }

    def test_function_with_annotated_variadic_arguments(self):
        def f(*args: int, **kwargs: str):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "args": {
                    "title": "args",
                    "type": "array",
                    "items": {"type": "integer"},
                    "default": [],
                    "position": 0,
                },
                "kwargs": {
                    "title": "kwargs",
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "default": {},
                    "position": 1,
                },
            },
            "definitions": {},
        }

    def test_function_with_annotated_variadic_arguments_and_v1_types(self):
        import pydantic.v1 as pydantic

        def f(x: pydantic.SecretStr, *args: int, **kwargs: str):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "title": "x",
                    "position": 0,
                    "type": "string",
                    "writeOnly": True,
                    "format": "password",
                },
                "args": {
                    "title": "args",
                    "position": 1,
                    "type": "array",
                    "items": {"type": "integer"},
                    "default": [],
                },
                "kwargs": {
                    "title": "kwargs",
                    "position": 2,
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "default": {},
                },
            },
            "required": ["x"],
            "definitions": {},
        }


class TestMethodToSchema:
    def test_methods_with_no_arguments(self):
        class Foo:
            def f(self):
                pass

            @classmethod
            def g(cls):
                pass

            @staticmethod
            def h():
                pass

        for method in [Foo().f, Foo.g, Foo.h]:
            schema = callables.parameter_schema(method)
            assert schema.model_dump_for_openapi() == {
                "properties": {},
                "title": "Parameters",
                "type": "object",
                "definitions": {},
            }

    def test_methods_with_enum_arguments(self):
        class Color(Enum):
            RED = "RED"
            GREEN = "GREEN"
            BLUE = "BLUE"

        class Foo:
            def f(self, color: Color = "RED"):
                pass

            @classmethod
            def g(cls, color: Color = "RED"):
                pass

            @staticmethod
            def h(color: Color = "RED"):
                pass

        for method in [Foo().f, Foo.g, Foo.h]:
            schema = callables.parameter_schema(method)

            expected_schema = {
                "title": "Parameters",
                "type": "object",
                "properties": {
                    "color": {
                        "$ref": "#/definitions/Color",
                        "default": "RED",
                        "position": 0,
                        "title": "color",
                    }
                },
                "definitions": {
                    "Color": {
                        "enum": ["RED", "GREEN", "BLUE"],
                        "title": "Color",
                        "type": "string",
                        "x-enum-varnames": ["RED", "GREEN", "BLUE"],
                    }
                },
            }

            assert schema.model_dump_for_openapi() == expected_schema

    def test_methods_with_complex_arguments(self):
        class Foo:
            def f(self, x: datetime.datetime, y: int = 42, z: Optional[bool] = None):
                pass

            @classmethod
            def g(cls, x: datetime.datetime, y: int = 42, z: Optional[bool] = None):
                pass

            @staticmethod
            def h(x: datetime.datetime, y: int = 42, z: Optional[bool] = None):
                pass

        for method in [Foo().f, Foo.g, Foo.h]:
            schema = callables.parameter_schema(method)
            expected_schema = {
                "title": "Parameters",
                "type": "object",
                "properties": {
                    "x": {
                        "format": "date-time",
                        "position": 0,
                        "title": "x",
                        "type": "string",
                    },
                    "y": {
                        "default": 42,
                        "position": 1,
                        "title": "y",
                        "type": "integer",
                    },
                    "z": {
                        "default": None,
                        "position": 2,
                        "title": "z",
                        "anyOf": [{"type": "boolean"}, {"type": "null"}],
                    },
                },
                "required": ["x"],
                "definitions": {},
            }
            assert schema.model_dump_for_openapi() == expected_schema

    def test_method_with_kwargs_only(self):
        def f(
            *,
            x: int,
        ):
            pass

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "properties": {"x": {"title": "x", "position": 0, "type": "integer"}},
            "title": "Parameters",
            "type": "object",
            "definitions": {},
            "required": ["x"],
        }


class TestParseFlowDescriptionToSchema:
    def test_flow_with_args_docstring(self):
        def f(x):
            """Function f.

            Args:
                x: required argument x
            """

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {"title": "x", "description": "required argument x", "position": 0}
            },
            "required": ["x"],
            "definitions": {},
        }

    def test_flow_without_args_docstring(self):
        def f(x):
            """Function f."""

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"title": "x", "position": 0}},
            "required": ["x"],
            "definitions": {},
        }

    def test_flow_with_complex_args_docstring(self):
        def f(x, y):
            """Function f.

            Second line of docstring.

            Args:
                x: required argument x
                y (str): required typed argument y
                  with second line

            Returns:
                None: nothing
            """

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "title": "x",
                    "description": "required argument x",
                    "position": 0,
                },
                "y": {
                    "title": "y",
                    "description": "required typed argument y\nwith second line",
                    "position": 1,
                },
            },
            "required": ["x", "y"],
            "definitions": {},
        }

    def test_flow_with_annotated_field_description(self):
        def f(
            x: Annotated[int, Field(description="x from Field")],
            y: Annotated[int, Field(ge=0)] = 0,
            z: Annotated[int, Field(description="z from Field")] = Field(
                default=1, description="z from default Field"
            ),
            w: Annotated[
                int, Field(description="w from Field"), Field(description=None)
            ] = 2,
        ):
            """Function f.

            Args:
                y: y from docstring
                w: w from docstring
            """

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "title": "x",
                    "description": "x from Field",
                    "position": 0,
                    "type": "integer",
                },
                "y": {
                    "title": "y",
                    "description": "y from docstring",
                    "default": 0,
                    "minimum": 0,
                    "position": 1,
                    "type": "integer",
                },
                "z": {
                    "title": "z",
                    "description": "z from default Field",
                    "default": 1,
                    "position": 2,
                    "type": "integer",
                },
                "w": {
                    "title": "w",
                    "description": "w from docstring",
                    "default": 2,
                    "position": 3,
                    "type": "integer",
                },
            },
            "required": ["x"],
            "definitions": {},
        }

    def test_flow_with_annotated_fields_pydantic_cannot_merge(self):
        def f(
            x: Annotated[
                tuple[int, ...], Field(default=(1,)), Field(default_factory=tuple)
            ] = (),
        ):
            """Function f.

            Args:
                x: x from docstring
            """

        schema = callables.parameter_schema(f)
        assert schema.model_dump_for_openapi()["properties"] == {
            "x": {
                "title": "x",
                "description": "x from docstring",
                "default": [],
                "position": 0,
            },
        }


class TestGetCallParameters:
    def test_raises_parameter_bind_with_no_kwargs(self):
        def dog(x):
            pass

        with pytest.raises(ParameterBindError):
            callables.get_call_parameters(dog, call_args=(), call_kwargs={})

    def test_raises_parameter_bind_with_wrong_kwargs_same_number(self):
        def dog(x, y):
            pass

        with pytest.raises(ParameterBindError):
            callables.get_call_parameters(
                dog, call_args=(), call_kwargs={"x": 2, "a": 42}
            )

    def test_raises_parameter_bind_with_missing_kwargs(self):
        def dog(x, y):
            pass

        with pytest.raises(ParameterBindError):
            callables.get_call_parameters(dog, call_args=(), call_kwargs={"x": 2})

    def test_raises_parameter_bind_error_with_excess_kwargs(self):
        def dog(x):
            pass

        with pytest.raises(ParameterBindError):
            callables.get_call_parameters(
                dog, call_args=(), call_kwargs={"x": "y", "a": "b"}
            )

    def test_raises_parameter_bind_error_with_excess_kwargs_no_args(self):
        def dog():
            pass

        with pytest.raises(ParameterBindError):
            callables.get_call_parameters(dog, call_args=(), call_kwargs={"x": "y"})

    def test_field_defaults_are_unwrapped(self):
        """Quick Run passes no parameters; apply_defaults() must not return FieldInfo objects."""

        def run(
            some_string: str = Field(default="", description="a string param"),
            name: str = Field(default="hello", description="a non-empty string param"),
            count: int = Field(default=0, description="a count param"),
            retries: int = Field(default=3, description="a non-zero int param"),
            tags: list[str] = Field(default=[], description="a list param"),
            labels: list[str] = Field(
                default=["a", "b"], description="a non-empty list param"
            ),
        ):
            pass

        result = callables.get_call_parameters(run, call_args=(), call_kwargs={})
        assert result == {
            "some_string": "",
            "name": "hello",
            "count": 0,
            "retries": 3,
            "tags": [],
            "labels": ["a", "b"],
        }
        assert isinstance(result["some_string"], str)
        assert isinstance(result["name"], str)
        assert isinstance(result["count"], int)
        assert isinstance(result["retries"], int)
        assert isinstance(result["tags"], list)
        assert isinstance(result["labels"], list)

    def test_default_factory_is_called(self):
        def fn(a: int, tags: list[str] = Field(default_factory=list)):
            pass

        assert callables.get_call_parameters(fn, (1,), {}) == {"a": 1, "tags": []}

    def test_default_factory_is_not_called_for_supplied_values(self):
        def fail() -> list[str]:
            raise AssertionError("factory should not be called")

        def fn(a: int, tags: list[str] = Field(default_factory=fail)):
            pass

        result = callables.get_call_parameters(fn, (1,), {"tags": ["x"]})
        assert result == {"a": 1, "tags": ["x"]}

    def test_non_factory_field_default_is_returned_as_is(self):
        resource = object()

        def fn(a: int, resource: Any = Field(default=resource)):
            pass

        result = callables.get_call_parameters(fn, (1,), {})
        assert result["resource"] is resource


class TestGetParameterDefaults:
    def test_returns_signature_defaults(self):
        def fn(a, b=1, c="x"):
            pass

        assert callables.get_parameter_defaults(fn) == {"b": 1, "c": "x"}

    def test_field_defaults_are_unwrapped(self):
        def fn(a: int, y: int = Field(default=3), tags: list[str] = Field(default=[])):
            pass

        result = callables.get_parameter_defaults(fn)
        assert result == {"y": 3, "tags": []}
        assert isinstance(result["y"], int)
        assert isinstance(result["tags"], list)

    def test_default_factory_is_called(self):
        def fn(a: int, tags: list[str] = Field(default_factory=list)):
            pass

        assert callables.get_parameter_defaults(fn) == {"tags": []}

    def test_default_factory_is_not_called_for_provided_parameters(self):
        def fail() -> list[str]:
            raise AssertionError("factory should not be called")

        def fn(a: int, tags: list[str] = Field(default_factory=fail)):
            pass

        assert callables.get_parameter_defaults(fn, provided={"tags": ["x"]}) == {}


class TestExpandMappingParameters:
    def test_field_defaults_are_unwrapped(self):
        def fn(a: int, y: int = Field(default=3)):
            pass

        assert callables.expand_mapping_parameters(fn, {"a": [1, 2]}) == [
            {"a": 1, "y": 3},
            {"a": 2, "y": 3},
        ]

    def test_default_factory_gives_each_call_its_own_value(self):
        def fn(a: int, tags: list[str] = Field(default_factory=list)):
            pass

        result = callables.expand_mapping_parameters(fn, {"a": [1, 2]})
        assert result == [{"a": 1, "tags": []}, {"a": 2, "tags": []}]
        assert result[0]["tags"] is not result[1]["tags"]

    def test_default_factory_is_not_called_for_supplied_values(self):
        def fail() -> list[str]:
            raise AssertionError("factory should not be called")

        def fn(a: int, tags: list[str] = Field(default_factory=fail)):
            pass

        result = callables.expand_mapping_parameters(
            fn, {"a": [1, 2], "tags": [["x"], ["y"]]}
        )
        assert result == [{"a": 1, "tags": ["x"]}, {"a": 2, "tags": ["y"]}]


class TestExplodeVariadicParameter:
    def test_no_error_if_no_variadic_parameter(self):
        def foo(a, b):
            pass

        parameters = {"a": 1, "b": 2}
        new_params = callables.explode_variadic_parameter(foo, parameters)

        assert parameters == new_params

    def test_no_error_if_variadic_parameter_and_kwargs_provided(self):
        def foo(a, b, **kwargs):
            pass

        parameters = {"a": 1, "b": 2, "kwargs": {"c": 3, "d": 4}}
        new_params = callables.explode_variadic_parameter(foo, parameters)

        assert new_params == {"a": 1, "b": 2, "c": 3, "d": 4}

    def test_no_error_if_variadic_parameter_and_no_kwargs_provided(self):
        def foo(a, b, **kwargs):
            pass

        parameters = {"a": 1, "b": 2}
        new_params = callables.explode_variadic_parameter(foo, parameters)

        assert new_params == parameters


class TestCollapseVariadicParameter:
    def test_no_error_if_no_variadic_parameter(self):
        def foo(a, b):
            pass

        parameters = {"a": 1, "b": 2}
        new_params = callables.collapse_variadic_parameters(foo, parameters)

        assert new_params == parameters

    def test_no_error_if_variadic_parameter_and_kwargs_provided(self):
        def foo(a, b, **kwargs):
            pass

        parameters = {"a": 1, "b": 2, "c": 3, "d": 4}
        new_params = callables.collapse_variadic_parameters(foo, parameters)

        assert new_params == {"a": 1, "b": 2, "kwargs": {"c": 3, "d": 4}}

    def test_params_unchanged_if_variadic_parameter_and_no_kwargs_provided(self):
        def foo(a, b, **kwargs):
            pass

        parameters = {"a": 1, "b": 2}
        new_params = callables.collapse_variadic_parameters(foo, parameters)

        assert new_params == parameters

    def test_value_error_raised_if_extra_args_but_no_variadic_parameter(self):
        def foo(a, b):
            pass

        parameters = {"a": 1, "b": 2, "kwargs": {"c": 3, "d": 4}}

        with pytest.raises(ValueError):
            callables.collapse_variadic_parameters(foo, parameters)


class TestParametersToArgsKwargs:
    def test_kwargs_with_defaults_stay_as_kwargs(self):
        """POSITIONAL_OR_KEYWORD parameters with defaults should be passed as
        keyword arguments, not positional ones."""

        def fn(a, b, logger=None):
            pass

        args, kwargs = callables.parameters_to_args_kwargs(
            fn, {"a": 1, "b": 2, "logger": "test"}
        )
        assert args == (1, 2)
        assert kwargs == {"logger": "test"}

    def test_decorator_with_wraps_and_task_scenario(self):
        """When a @task-decorated function is wrapped with functools.wraps and
        the wrapper accepts **kwargs, parameters originally passed as keyword
        arguments must remain kwargs so the wrapper doesn't receive them as
        extra positional args."""
        from functools import wraps

        def decorator(fn):
            @wraps(fn)
            def wrapper(a, b, **kwargs):
                return fn(a, b, **kwargs)

            return wrapper

        @decorator
        def add(a, b, logger=None):
            return a + b

        args, kwargs = callables.parameters_to_args_kwargs(
            add, {"a": 1, "b": 2, "logger": "test"}
        )
        # The wrapper signature is (a, b, **kwargs), so logger should be in
        # kwargs so it flows through **kwargs rather than as a third positional
        # arg.
        assert args == (1, 2)
        assert kwargs == {"logger": "test"}

        # Verify the actual call works without TypeError
        result = add(*args, **kwargs)
        assert result == 3

    def test_positional_only_args_without_defaults_unaffected(self):
        """POSITIONAL_ONLY parameters without defaults should still be passed
        as positional arguments."""

        def fn(a, b, /, c=None):
            pass

        args, kwargs = callables.parameters_to_args_kwargs(
            fn, {"a": 1, "b": 2, "c": "test"}
        )
        assert args == (1, 2)
        assert kwargs == {"c": "test"}

    def test_required_positional_or_keyword_stays_positional(self):
        """POSITIONAL_OR_KEYWORD parameters *without* defaults should still be
        passed as positional arguments."""

        def fn(a, b, c):
            pass

        args, kwargs = callables.parameters_to_args_kwargs(fn, {"a": 1, "b": 2, "c": 3})
        assert args == (1, 2, 3)
        assert kwargs == {}

    def test_var_positional_with_defaulted_param_does_not_raise(self):
        """When the signature contains *args, the rewrite must be skipped so
        that we don't produce an invalid parameter ordering."""

        def fn(a=1, *args):
            pass

        # Should not raise ValueError
        args, kwargs = callables.parameters_to_args_kwargs(fn, {"a": 1, "args": (2, 3)})
        assert args == (1, 2, 3)
        assert kwargs == {}

    def test_var_positional_with_omitted_defaulted_param(self):
        def fn(a=1, *args, **kwargs):
            return a, args, kwargs

        args, kwargs = callables.parameters_to_args_kwargs(
            fn, {"args": [2, 3], "kwargs": {"b": 4}}
        )
        assert fn(*args, **kwargs) == (1, (2, 3), {"b": 4})

    def test_empty_var_positional_with_omitted_defaulted_param(self):
        def fn(a=1, *args):
            return a, args

        args, kwargs = callables.parameters_to_args_kwargs(fn, {"args": []})
        assert fn(*args, **kwargs) == (1, ())

    @pytest.mark.parametrize(
        "value", [range(2, 4), (i for i in [2, 3]), deque([2, 3]), iter([2, 3])]
    )
    def test_iterable_var_positional_with_omitted_defaulted_param(self, value):
        def fn(a=1, *args):
            return a, args

        args, kwargs = callables.parameters_to_args_kwargs(fn, {"args": value})
        assert fn(*args, **kwargs) == (1, (2, 3))

    @pytest.mark.parametrize("value", [None, 0, False, "ab", {"b": 2}])
    def test_non_iterable_var_positional_is_not_dropped(self, value):
        def fn(a=1, *args):
            return a, args

        args, kwargs = callables.parameters_to_args_kwargs(fn, {"args": value})
        assert (args, kwargs) == ((), {"args": value})

    def test_var_positional_with_omitted_field_defaulted_param(self):
        def fn(a: int = Field(default=1), *args):
            return a, args

        args, kwargs = callables.parameters_to_args_kwargs(fn, {"args": [2]})
        assert fn(*args, **kwargs) == (1, (2,))

    def test_wraps_with_fewer_positional_params_routes_rest_via_kwargs(self):
        """When the wrapper accepts fewer positional params than the wrapped
        function, the extra params (even required ones) must move to kwargs
        so they flow through **kwargs."""
        from functools import wraps

        def decorator(fn):
            @wraps(fn)
            def wrapper(a, **kwargs):
                return fn(a, **kwargs)

            return wrapper

        @decorator
        def add(a, b, logger=None):
            return a + b

        args, kwargs = callables.parameters_to_args_kwargs(
            add, {"a": 1, "b": 2, "logger": "test"}
        )
        # wrapper only accepts `a` positionally; b and logger go via **kwargs
        assert args == (1,)
        assert kwargs == {"b": 2, "logger": "test"}

        # Verify the actual call works
        result = add(*args, **kwargs)
        assert result == 3

    def test_wraps_with_keyword_only_wrapper_params(self):
        """When the wrapper uses explicit keyword-only params (no **kwargs),
        parameters not in the wrapper's positional set should still become
        kwargs."""
        from functools import wraps

        def decorator(fn):
            @wraps(fn)
            def wrapper(a, *, b, logger=None):
                return fn(a, b=b, logger=logger)

            return wrapper

        @decorator
        def add(a, b, logger=None):
            return a + b

        args, kwargs = callables.parameters_to_args_kwargs(
            add, {"a": 1, "b": 2, "logger": "test"}
        )
        # wrapper accepts `a` positionally, `b` and `logger` as keyword-only
        assert args == (1,)
        assert kwargs == {"b": 2, "logger": "test"}

        # Verify the actual call works
        result = add(*args, **kwargs)
        assert result == 3

    def test_wraps_with_different_positional_param_names(self):
        """When the wrapper uses different parameter names than the wrapped
        function, the positional slot count (not names) determines which
        params stay positional."""
        from functools import wraps

        def decorator(fn):
            @wraps(fn)
            def wrapper(x, y, **kwargs):
                return fn(x, y, **kwargs)

            return wrapper

        @decorator
        def add(a, b, logger=None):
            return a + b

        args, kwargs = callables.parameters_to_args_kwargs(
            add, {"a": 1, "b": 2, "logger": "test"}
        )
        # wrapper has 2 positional slots (x, y), so first 2 POK params stay
        assert args == (1, 2)
        assert kwargs == {"logger": "test"}

        # Verify the actual call works
        result = add(*args, **kwargs)
        assert result == 3

    def test_wraps_with_args_only_wrapper_keeps_positional(self):
        """A @wraps decorator whose wrapper accepts only *args (no **kwargs)
        must keep defaulted params as positional so the call succeeds."""
        from functools import wraps

        def decorator(fn):
            @wraps(fn)
            def wrapper(*args):
                return fn(*args)

            return wrapper

        @decorator
        def add(a, b, logger=None):
            return a + b

        args, kwargs = callables.parameters_to_args_kwargs(
            add, {"a": 1, "b": 2, "logger": "test"}
        )
        # wrapper only accepts *args, so logger must stay positional
        assert args == (1, 2, "test")
        assert kwargs == {}

        # Verify the actual call works
        result = add(*args, **kwargs)
        assert result == 3

    def test_partial_of_wraps_decorated_with_args_only_wrapper(self):
        """When fn is a functools.partial of a @wraps-decorated callable whose
        wrapper only accepts *args, defaulted params must stay positional so
        the call through the wrapper succeeds."""
        from functools import partial, wraps

        def decorator(fn):
            @wraps(fn)
            def wrapper(*args):
                return fn(*args)

            return wrapper

        @decorator
        def add(a, b, logger=None):
            return a + b

        partial_add = partial(add, 1)

        args, kwargs = callables.parameters_to_args_kwargs(
            partial_add, {"b": 2, "logger": "test"}
        )
        # wrapper only accepts *args, so logger must stay positional
        assert args == (2, "test")
        assert kwargs == {}

        # Verify the actual call works
        result = partial_add(*args, **kwargs)
        assert result == 3

    def test_conflicting_explicit_and_variadic_kwargs_raises(self):
        """When the parameters dict has both an explicit param and the same key
        inside a **kwargs dict, a TypeError must be raised instead of silently
        letting the variadic entry overwrite the explicit one."""

        def fn(b, **kwargs):
            pass

        import pytest

        with pytest.raises(TypeError, match="got multiple values for argument"):
            callables.parameters_to_args_kwargs(fn, {"b": 2, "kwargs": {"b": 3}})

    def test_var_positional_name_does_not_conflict_with_variadic_kwargs(self):
        def fn(*args, **kwargs):
            return (args, kwargs)

        args, kwargs = callables.parameters_to_args_kwargs(
            fn, {"args": (1,), "kwargs": {"args": 2}}
        )
        assert fn(*args, **kwargs) == ((1,), {"args": 2})

        def with_default(a=0, *args, **kwargs):
            return (a, args, kwargs)

        args, kwargs = callables.parameters_to_args_kwargs(
            with_default, {"args": (1,), "kwargs": {"args": 2}}
        )
        assert with_default(*args, **kwargs) == (0, (1,), {"args": 2})

    def test_var_positional_does_not_hide_a_real_conflict(self):
        def fn(*args, b=1, **kwargs):
            pass

        with pytest.raises(TypeError, match=r"multiple values for argument\(s\): b$"):
            callables.parameters_to_args_kwargs(
                fn, {"args": (1,), "b": 2, "kwargs": {"b": 3}}
            )

    def test_var_positional_name_conflicts_when_it_cannot_bind_by_position(self):
        def fn(a, *args, **kwargs):
            return a, args, kwargs

        # Without `a`, the values of *args cannot be passed by position, so
        # they would be lost.
        with pytest.raises(TypeError, match="got multiple values for argument"):
            callables.parameters_to_args_kwargs(
                fn, {"args": (1,), "kwargs": {"a": 3, "args": 2}}
            )

    def test_positional_only_param_does_not_conflict_with_variadic_kwargs(self):
        """fn(a, /, **kwargs) called as fn(1, **{'a': 2}) is legal Python.
        The duplicate-key guard must not reject this pattern."""

        def fn(a, /, **kwargs):
            return (a, kwargs)

        args, kwargs = callables.parameters_to_args_kwargs(
            fn, {"a": 1, "kwargs": {"a": 2}}
        )
        assert args == (1,)
        assert kwargs == {"a": 2}

        result = fn(*args, **kwargs)
        assert result == (1, {"a": 2})

    def test_conflicting_kwargs_on_partial_uses_type_name(self):
        """The duplicate-key error message must not crash when fn is a
        functools.partial (which has no __name__)."""
        from functools import partial

        def fn(a, b, **kwargs):
            pass

        p = partial(fn, 1)

        with pytest.raises(TypeError, match="got multiple values for argument"):
            callables.parameters_to_args_kwargs(p, {"b": 2, "kwargs": {"b": 3}})


class TestEntrypointToSchema:
    def test_function_not_found(self, tmp_path: Path):
        source_code = dedent(
            """
        def f():
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)

        with pytest.raises(ValueError):
            callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:g")

    def test_simple_function_with_no_arguments(self, tmp_path: Path):
        source_code = dedent(
            """
        def f():
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)

        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "properties": {},
            "title": "Parameters",
            "type": "object",
            "definitions": {},
        }

    def test_function_with_pydantic_base_model_collisions(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(
            json,
            copy,
            parse_obj,
            parse_raw,
            parse_file,
            from_orm,
            schema,
            schema_json,
            construct,
            validate,
            foo,
        ):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "foo": {"title": "foo", "position": 10},
                "json": {"title": "json", "position": 0},
                "copy": {"title": "copy", "position": 1},
                "parse_obj": {"title": "parse_obj", "position": 2},
                "parse_raw": {"title": "parse_raw", "position": 3},
                "parse_file": {"title": "parse_file", "position": 4},
                "from_orm": {"title": "from_orm", "position": 5},
                "schema": {"title": "schema", "position": 6},
                "schema_json": {"title": "schema_json", "position": 7},
                "construct": {"title": "construct", "position": 8},
                "validate": {"title": "validate", "position": 9},
            },
            "required": [
                "json",
                "copy",
                "parse_obj",
                "parse_raw",
                "parse_file",
                "from_orm",
                "schema",
                "schema_json",
                "construct",
                "validate",
                "foo",
            ],
            "definitions": {},
        }

    def test_function_with_one_required_argument(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(x):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"title": "x", "position": 0}},
            "required": ["x"],
            "definitions": {},
        }

    def test_function_with_one_optional_argument(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(x=42):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"title": "x", "default": 42, "position": 0}},
            "definitions": {},
        }

    def test_function_with_varargs_before_keyword_only_parameter(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(*items, enabled=True):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        properties = schema.model_dump_for_openapi()["properties"]
        assert "items" in properties
        assert properties["enabled"]["default"] is True

    def test_function_with_one_optional_annotated_argument(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(x: int = 42):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {"title": "x", "default": 42, "type": "integer", "position": 0}
            },
            "definitions": {},
        }

    def test_function_with_two_arguments(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(x: int, y: float = 5.0):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {"title": "x", "type": "integer", "position": 0},
                "y": {"title": "y", "default": 5.0, "type": "number", "position": 1},
            },
            "required": ["x"],
            "definitions": {},
        }

    def test_function_with_datetime_arguments(self, tmp_path: Path):
        source_code = dedent(
            """
        import datetime                 
        from prefect.types import DateTime

        def f(
            x: datetime.datetime,
            y: DateTime = DateTime(2025, 1, 1, tzinfo=datetime.timezone.utc),
            z: datetime.timedelta = datetime.timedelta(seconds=5),
        ):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        expected_schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "format": "date-time",
                    "position": 0,
                    "title": "x",
                    "type": "string",
                },
                "y": {
                    "default": "2025-01-01T00:00:00Z",
                    "format": "date-time",
                    "position": 1,
                    "title": "y",
                    "type": "string",
                },
                "z": {
                    "default": "PT5S",
                    "format": "duration",
                    "position": 2,
                    "title": "z",
                    "type": "string",
                },
            },
            "required": ["x"],
            "definitions": {},
        }
        assert schema.model_dump_for_openapi() == expected_schema

    def test_function_with_enum_argument(self, tmp_path: Path):
        class Color(Enum):
            RED = "RED"
            GREEN = "GREEN"
            BLUE = "BLUE"

        source_code = dedent(
            """
        from enum import Enum

        class Color(Enum):
            RED = "RED"
            GREEN = "GREEN"
            BLUE = "BLUE"

        def f(x: Color = Color.RED):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")

        expected_schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "$ref": "#/definitions/Color",
                    "default": "RED",
                    "position": 0,
                    "title": "x",
                }
            },
            "definitions": {
                "Color": {
                    "enum": ["RED", "GREEN", "BLUE"],
                    "title": "Color",
                    "type": "string",
                    "x-enum-varnames": ["RED", "GREEN", "BLUE"],
                }
            },
        }
        assert schema.model_dump_for_openapi() == expected_schema

    def test_function_with_generic_arguments(self, tmp_path: Path):
        source_code = dedent(
            """
        from typing import List, Dict, Any, Tuple, Union

        def f(
            a: List[str],
            b: Dict[str, Any],
            c: Any,
            d: Tuple[int, float],
            e: Union[str, bytes, int],
        ):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")

        expected_schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "a": {
                    "items": {"type": "string"},
                    "position": 0,
                    "title": "a",
                    "type": "array",
                },
                "b": {
                    "additionalProperties": True,
                    "position": 1,
                    "title": "b",
                    "type": "object",
                },
                "c": {"position": 2, "title": "c"},
                "d": {
                    "maxItems": 2,
                    "minItems": 2,
                    "position": 3,
                    "prefixItems": [{"type": "integer"}, {"type": "number"}],
                    "title": "d",
                    "type": "array",
                },
                "e": {
                    "anyOf": [
                        {"type": "string"},
                        {"format": "binary", "type": "string"},
                        {"type": "integer"},
                    ],
                    "position": 4,
                    "title": "e",
                },
            },
            "required": ["a", "b", "c", "d", "e"],
            "definitions": {},
        }

        assert schema.model_dump_for_openapi() == expected_schema

    def test_function_with_user_defined_type(self, tmp_path: Path):
        source_code = dedent(
            """
        class Foo:
            y: int

        def f(x: Foo):
            pass
        """
        )

        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"title": "x", "position": 0}},
            "required": ["x"],
            "definitions": {},
        }

    def test_function_with_user_defined_pydantic_model(self, tmp_path: Path):
        source_code = dedent(
            """
        from pydantic import BaseModel

        class Foo(BaseModel):
            y: int
            z: str

        def f(x: Foo):
            pass
        """
        )

        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "definitions": {
                "Foo": {
                    "properties": {
                        "y": {"title": "Y", "type": "integer"},
                        "z": {"title": "Z", "type": "string"},
                    },
                    "required": ["y", "z"],
                    "title": "Foo",
                    "type": "object",
                }
            },
            "properties": {
                "x": {
                    "$ref": "#/definitions/Foo",
                    "title": "x",
                    "position": 0,
                }
            },
            "required": ["x"],
            "title": "Parameters",
            "type": "object",
        }

    def test_function_with_pydantic_model_default_across_v1_and_v2(
        self, tmp_path: Path
    ):
        source_code = dedent(
            """
        from pydantic import BaseModel

        class Foo(BaseModel):
            bar: str

        def f(foo: Foo = Foo(bar="baz")):
            pass
        """
        )

        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "foo": {
                    "$ref": "#/definitions/Foo",
                    "default": {"bar": "baz"},
                    "position": 0,
                    "title": "foo",
                }
            },
            "definitions": {
                "Foo": {
                    "properties": {"bar": {"title": "Bar", "type": "string"}},
                    "required": ["bar"],
                    "title": "Foo",
                    "type": "object",
                }
            },
        }

    def test_function_with_complex_args_across_v1_and_v2(self, tmp_path: Path):
        source_code = dedent(
            """
        from datetime import timezone
        from pydantic import BaseModel
        from enum import Enum

        from prefect.types._datetime import DateTime, Date, Duration

        class Foo(BaseModel):
            bar: str

        class Color(Enum):
            RED = "RED"
            GREEN = "GREEN"
            BLUE = "BLUE"

        def f(
            a: int,
            s: list[None],
            m: Foo,
            i: int = 0,
            x: float = 1.0,
            model: Foo = Foo(bar="bar"),
            pdt: DateTime = DateTime(2025, 1, 1, tzinfo=timezone.utc),
            pdate: Date = Date(2025, 1, 1),
            pduration: Duration = Duration(seconds=5),
            c: Color = Color.BLUE,
        ):
            pass
        """
        )

        datetime_schema = {
            "title": "pdt",
            "default": "2025-01-01T00:00:00+00:00",
            "position": 6,
            "type": "string",
            "format": "date-time",
        }
        duration_schema = {
            "title": "pduration",
            "default": 5.0,
            "position": 8,
            "type": "number",
            "format": "time-delta",
        }
        enum_schema = {
            "enum": ["RED", "GREEN", "BLUE"],
            "title": "Color",
            "type": "string",
            "description": "An enumeration.",
            "x-enum-varnames": ["RED", "GREEN", "BLUE"],
        }

        # these overrides represent changes in how pydantic generates schemas in v2
        datetime_schema["default"] = "2025-01-01T00:00:00Z"
        duration_schema["default"] = "PT5S"
        duration_schema["type"] = "string"
        duration_schema["format"] = "duration"
        enum_schema.pop("description")

        schema = tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")

        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "a": {"position": 0, "title": "a", "type": "integer"},
                "s": {
                    "items": {"type": "null"},
                    "position": 1,
                    "title": "s",
                    "type": "array",
                },
                "m": {
                    "$ref": "#/definitions/Foo",
                    "position": 2,
                    "title": "m",
                },
                "i": {"default": 0, "position": 3, "title": "i", "type": "integer"},
                "x": {"default": 1.0, "position": 4, "title": "x", "type": "number"},
                "model": {
                    "$ref": "#/definitions/Foo",
                    "default": {"bar": "bar"},
                    "position": 5,
                    "title": "model",
                },
                "pdt": datetime_schema,
                "pdate": {
                    "title": "pdate",
                    "default": "2025-01-01",
                    "position": 7,
                    "type": "string",
                    "format": "date",
                },
                "pduration": duration_schema,
                "c": {
                    "title": "c",
                    "default": "BLUE",
                    "position": 9,
                    "$ref": "#/definitions/Color",
                },
            },
            "required": ["a", "s", "m"],
            "definitions": {
                "Foo": {
                    "properties": {"bar": {"title": "Bar", "type": "string"}},
                    "required": ["bar"],
                    "title": "Foo",
                    "type": "object",
                },
                "Color": enum_schema,
            },
        }

    def test_function_with_secretstr(self, tmp_path: Path):
        source_code = dedent(
            """
        from pydantic import SecretStr

        def f(x: SecretStr):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "title": "x",
                    "position": 0,
                    "format": "password",
                    "type": "string",
                    "writeOnly": True,
                },
            },
            "required": ["x"],
            "definitions": {},
        }

    @pytest.mark.skipif(
        sys.version_info >= (3, 14),
        reason="pydantic v1 is not supported in Python 3.14+",
    )
    def test_function_with_v1_secretstr_from_compat_module(self, tmp_path: Path):
        source_code = dedent(
            """
        import pydantic.v1 as pydantic

        def f(x: pydantic.SecretStr):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "title": "x",
                    "position": 0,
                    "type": "string",
                    "writeOnly": True,
                    "format": "password",
                },
            },
            "required": ["x"],
            "definitions": {},
        }

    def test_flow_with_args_docstring(self, tmp_path: Path):
        source_code = dedent(
            '''
        def f(x):
            """Function f.

            Args:
                x: required argument x
            """
        '''
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {"title": "x", "description": "required argument x", "position": 0}
            },
            "required": ["x"],
            "definitions": {},
        }

    def test_flow_without_args_docstring(self, tmp_path: Path):
        source_code = dedent(
            '''
        def f(x):
            """Function f."""
        '''
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"title": "x", "position": 0}},
            "required": ["x"],
            "definitions": {},
        }

    def test_flow_with_complex_args_docstring(self, tmp_path: Path):
        source_code = dedent(
            '''
        def f(x, y):
            """Function f.

            Second line of docstring.

            Args:
                x: required argument x
                y (str): required typed argument y
                  with second line

            Returns:
                None: nothing
            """
        '''
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "x": {
                    "title": "x",
                    "description": "required argument x",
                    "position": 0,
                },
                "y": {
                    "title": "y",
                    "description": "required typed argument y\nwith second line",
                    "position": 1,
                },
            },
            "required": ["x", "y"],
            "definitions": {},
        }

    def test_does_not_raise_when_missing_dependencies(self, tmp_path: Path):
        source_code = dedent(
            """
        import bipitty_boopity
                             
        def f(x):
            pass
        """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")

        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {"x": {"title": "x", "position": 0}},
            "required": ["x"],
            "definitions": {},
        }

    def test_handles_dynamically_created_models(self, tmp_path: Path):
        source_code = dedent(
            """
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


            def f(
                param: MyModel,
            ) -> None:
                pass        
            """
        )
        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "$ref": "#/definitions/MyModel",
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "param": {
                            "default": 1,
                            "title": "param",
                            "type": "integer",
                        }
                    },
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }

    def test_function_with_kwargs_only(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(
            *,
            x: int = 42,
        ):
            pass
        """
        )

        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "properties": {
                "x": {"title": "x", "position": 0, "type": "integer", "default": 42}
            },
            "title": "Parameters",
            "type": "object",
            "definitions": {},
        }

    def test_function_with_positional_only_args(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(x=1, /, y=2, z=3):
            pass
        """
        )

        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "properties": {
                "x": {"title": "x", "position": 0, "default": 1},
                "y": {"title": "y", "position": 1, "default": 2},
                "z": {"title": "z", "position": 2, "default": 3},
            },
            "title": "Parameters",
            "type": "object",
            "definitions": {},
        }

    def test_function_with_annotated_variadic_arguments(self, tmp_path: Path):
        source_code = dedent(
            """
        def f(x: int, *args: int, **kwargs: str):
            pass
        """
        )

        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "properties": {
                "x": {"title": "x", "position": 0, "type": "integer"},
                "args": {
                    "title": "args",
                    "position": 1,
                    "type": "array",
                    "items": {"type": "integer"},
                    "default": [],
                },
                "kwargs": {
                    "title": "kwargs",
                    "position": 2,
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "default": {},
                },
            },
            "title": "Parameters",
            "type": "object",
            "required": ["x"],
            "definitions": {},
        }

    def test_function_with_positional_only_args_and_mixed_defaults(
        self, tmp_path: Path
    ):
        # Defaults apply to the trailing positional parameters, which span both
        # positional-only and positional-or-keyword args. A required
        # positional-only arg followed by defaulted args must not shift the
        # defaults onto the wrong parameters.
        source_code = dedent(
            """
        def f(a, b=5, /, c=10):
            pass
        """
        )

        tmp_path.joinpath("test.py").write_text(source_code)
        schema = callables.parameter_schema_from_entrypoint(f"{tmp_path}/test.py:f")
        assert schema.model_dump_for_openapi() == {
            "properties": {
                "a": {"title": "a", "position": 0},
                "b": {"title": "b", "position": 1, "default": 5},
                "c": {"title": "c", "position": 2, "default": 10},
            },
            "title": "Parameters",
            "type": "object",
            "required": ["a"],
            "definitions": {},
        }
