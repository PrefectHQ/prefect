import gc
import uuid
from collections import deque
from copy import deepcopy
from typing import Any, List, Optional, Union

import jsonschema
import pytest

from prefect.utilities.schema_tools.hydration import (
    HydrationError,
    InvalidJSON,
    Placeholder,
    ValueNotFound,
)
from prefect.utilities.schema_tools.validation import (
    CircularSchemaRefError,
    ValidationError,
    build_error_obj,
    is_valid,
    preprocess_schema,
    prioritize_placeholder_errors,
    validate,
)


class MockValidationError(jsonschema.exceptions.ValidationError):
    def __init__(
        self,
        message: str,
        relative_path: List[Union[str, int]],
        instance: Any = None,
        validator: Optional[str] = None,
    ):
        self.message = message
        self.relative_path = deque(relative_path)
        self.instance = instance
        self.validator = validator  # type: ignore


async def test_hydration_error_causes_validation_error():
    error_msg = "Something went real wrong!"

    class CatastrophicError(HydrationError):
        @property
        def message(self):
            return error_msg

    schema = {
        "title": "Parameters",
        "type": "object",
        "properties": {"param": {"title": "user", "position": 0}},
    }
    values = {"param": CatastrophicError()}
    errors = validate(values, schema)
    assert len(errors) == 1
    assert errors[0].message == error_msg


async def test_circular_schema_ref():
    circular_schema = {
        "title": "Parameters",
        "type": "object",
        "properties": {
            "param": {
                "title": "param",
                "position": 0,
                "allOf": [{"$ref": "#/definitions/City"}],
            }
        },
        "required": ["param"],
        "definitions": {
            "City": {
                "title": "City",
                "properties": {
                    "population": {"title": "Population", "type": "integer"},
                    "name": {"title": "Name", "type": "string"},
                },
                "required": ["population", "name"],
                # City definition references itself here
                "allOf": [{"$ref": "#/definitions/City"}],
            }
        },
    }

    # Circular refs are detected by recursing until `RecursionError`. If the
    # garbage collector runs near the recursion limit and finalizes an object
    # whose finalizer raises, pytest's unraisable hook can't format the
    # traceback and fails the test, so keep GC from running during validation.
    gc.disable()
    try:
        with pytest.raises(CircularSchemaRefError):
            validate({"param": {"maybe a city, but we'll never know"}}, circular_schema)
    finally:
        gc.enable()


async def test_ignore_required():
    schema = {
        "title": "Parameters",
        "type": "object",
        "properties": {"param": {"title": "param", "position": 0, "type": "integer"}},
        "required": ["param"],
    }
    values = {}

    res = validate(values, schema, ignore_required=False)
    assert len(res) == 1
    assert res[0].message == "'param' is a required property"

    res = validate(values, schema, ignore_required=True)
    assert len(res) == 0


def test_is_valid():
    schema = {
        "title": "Parameters",
        "type": "object",
        "properties": {"param": {"title": "param", "position": 0, "type": "integer"}},
        "required": ["param"],
    }

    assert is_valid({"param": 10}, schema)
    assert not is_valid({"param": "not an integer"}, schema)
    assert not is_valid({}, schema)


class TestNumber:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {"title": "param", "position": 0, "type": "integer"}
            },
            "required": ["param"],
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": 10}, []),  # Valid integer
            (
                {"param": "not an integer"},
                ["'not an integer' is not of type 'integer'"],
            ),  # Invalid type
            ({}, ["'param' is a required property"]),  # Missing required field
            ({"param": None}, ["None is not of type 'integer'"]),  # Null value
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestBoolean:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {"title": "param", "position": 0, "type": "boolean"}
            },
            "required": ["param"],
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": True}, []),  # Valid boolean (True)
            ({"param": False}, []),  # Valid boolean (False)
            (
                {"param": "not a boolean"},
                ["'not a boolean' is not of type 'boolean'"],
            ),  # Invalid type
            ({}, ["'param' is a required property"]),  # Missing required field
            ({"param": None}, ["None is not of type 'boolean'"]),  # Null value
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestString:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {"title": "param", "position": 0, "type": "string"}
            },
            "required": ["param"],
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": "test string"}, []),  # Valid string
            ({"param": 123}, ["123 is not of type 'string'"]),  # Incorrect type
            ({}, ["'param' is a required property"]),  # Missing required field
            ({"param": None}, ["None is not of type 'string'"]),  # Null value
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestDate:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "value": {
                    "title": "value",
                    "position": 0,
                    "type": "string",
                    "format": "date",
                }
            },
            "required": ["value"],
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"value": "2023-01-01"}, []),
            ({"value": "not a date"}, ["'not a date' is not a 'date'"]),
            ({"value": 123}, ["123 is not of type 'string'"]),
            ({}, ["'value' is a required property"]),
            ({"value": None}, ["None is not of type 'string'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestDateTime:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "type": "string",
                    "format": "date-time",
                }
            },
            "required": ["param"],
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": "2023-01-01T12:00:00Z"}, []),
            ({"param": "not a date"}, ["'not a date' is not a 'date-time'"]),
            ({"param": 123}, ["123 is not of type 'string'"]),
            ({}, ["'param' is a required property"]),
            ({"param": None}, ["None is not of type 'string'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestDict:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {"title": "param", "position": 0, "type": "object"}
            },
            "required": ["param"],
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": {"key": "value"}}, []),
            ({"param": "not a dict"}, ["'not a dict' is not of type 'object'"]),
            ({}, ["'param' is a required property"]),
            ({"param": None}, ["None is not of type 'object'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestObject:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/City"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "City": {
                    "title": "City",
                    "type": "object",
                    "properties": {
                        "population": {"title": "Population", "type": "integer"},
                        "name": {"title": "Name", "type": "string"},
                    },
                    "required": ["population", "name"],
                }
            },
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": {"population": 1, "name": "string"}}, []),
            (
                {"param": {"population": "not an integer", "name": "string"}},
                ["'not an integer' is not of type 'integer'"],
            ),
            ({"param": {"population": 1}}, ["'name' is a required property"]),
            ({}, ["'param' is a required property"]),
            ({"param": None}, ["None is not of type 'object'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestObjectOptionalParameters:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/City"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "City": {
                    "title": "City",
                    "type": "object",
                    "properties": {
                        "population": {"title": "Population", "type": "integer"},
                        "name": {"title": "Name", "type": "string"},
                    },
                }
            },
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": {"population": 100000, "name": "Example City"}}, []),
            ({"param": {"population": 100000}}, []),
            ({"param": {"name": "Example City"}}, []),
            ({"param": {}}, []),
            (
                {"param": {"population": "not an integer", "name": "Example City"}},
                ["'not an integer' is not valid under any of the given schemas"],
            ),
            ({}, ["'param' is a required property"]),
            ({"param": None}, ["None is not of type 'object'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestArray:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {"title": "param", "position": 0, "type": "array", "items": {}}
            },
            "required": ["param"],
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": [1, 2, 3]}, []),
            ({"param": "not an array"}, ["'not an array' is not of type 'array'"]),
            ({}, ["'param' is a required property"]),
            ({"param": None}, ["None is not of type 'array'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestArrayOfStrings:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "type": "array",
                    "items": {"type": "string"},
                }
            },
            "required": ["param"],
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": ["str1", "str2"]}, []),
            (
                {"param": [1, 2, 3]},
                [
                    "1 is not of type 'string'",
                    "2 is not of type 'string'",
                    "3 is not of type 'string'",
                ],
            ),
            ({}, ["'param' is a required property"]),
            ({"param": None}, ["None is not of type 'array'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestArrayOfObjects:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "type": "array",
                    "items": {"$ref": "#/definitions/City"},
                }
            },
            "required": ["param"],
            "definitions": {
                "City": {
                    "title": "City",
                    "type": "object",
                    "properties": {
                        "population": {"title": "Population", "type": "integer"},
                        "name": {"title": "Name", "type": "string"},
                    },
                    "required": ["population", "name"],
                }
            },
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            ({"param": [{"population": 1, "name": "string"}]}, []),
            ({"param": [{"population": 1}]}, ["'name' is a required property"]),
            (
                {"param": [{"population": "string", "name": 1}]},
                ["'string' is not of type 'integer'", "1 is not of type 'string'"],
            ),
            ({"param": [1]}, ["1 is not of type 'object'"]),
            ({}, ["'param' is a required property"]),
            ({"param": None}, ["None is not of type 'array'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestNestedObject:
    @pytest.fixture
    def schema(self) -> dict:
        return {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/City"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "State": {
                    "title": "State",
                    "type": "object",
                    "properties": {
                        "name": {"title": "Name", "type": "string"},
                        "bird": {"title": "Bird", "type": "string"},
                    },
                    "required": ["name", "bird"],
                },
                "City": {
                    "title": "City",
                    "type": "object",
                    "properties": {
                        "population": {"title": "Population", "type": "integer"},
                        "name": {"title": "Name", "type": "string"},
                        "state": {"$ref": "#/definitions/State"},
                    },
                    "required": ["population", "name", "state"],
                },
            },
        }

    @pytest.mark.parametrize(
        "obj, expected_errors",
        [
            (
                {
                    "param": {
                        "population": 100000,
                        "name": "Raccoon City",
                        "state": {"name": "South Dakota", "bird": "Blue Jay"},
                    }
                },
                [],
            ),
            (
                {
                    "param": {
                        "population": "not an integer",
                        "name": "Raccoon City",
                        "state": {"name": "South Dakota", "bird": "Blue Jay"},
                    }
                },
                ["'not an integer' is not of type 'integer'"],
            ),
            (
                {
                    "param": {
                        "population": 100000,
                        "name": "Raccoon City",
                        "state": {"name": "South Dakota"},
                    }
                },
                ["'bird' is a required property"],
            ),
            ({}, ["'param' is a required property"]),
            ({"param": None}, ["None is not of type 'object'"]),
        ],
    )
    def test_validate(self, schema, obj, expected_errors):
        errors = validate(obj, schema)
        assert [e.message for e in errors] == expected_errors


class TestPrioritizePlaceholderErrors:
    def test_prioritize_placeholder_errors(self):
        errors = [
            # error we want to throw away
            MockValidationError(
                message="InvalidJSON() is not of type 'string",
                relative_path=["x"],
                instance=InvalidJSON(),
                validator="type",
            ),
            # error we want to keep
            MockValidationError(
                message="Invalid JSON: Unterminated string starting at: line 1 column 1 (char 0)",
                relative_path=["x"],
                instance=InvalidJSON(),
                validator="_placeholders",
            ),
            # unrelated error
            MockValidationError(
                message="1 is not of type 'string",
                relative_path=["y"],
                instance=1,
                validator="type",
            ),
        ]
        prioritized_errors = prioritize_placeholder_errors(errors)
        assert len(prioritized_errors) == 2
        assert prioritized_errors[0].validator == "_placeholders"
        assert prioritized_errors[1].validator == "type"
        assert prioritized_errors[1].instance == 1


class TestBuildErrorObject:
    def test_field_missing(self):
        errors = [
            MockValidationError(
                message="'param' is a required property",
                relative_path=[],
                instance={"not param": 1},
                validator="required",
            )
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "param",
                    "errors": ["'param' is a required property"],
                }
            ],
        }

    def test_single_field_error(self):
        errors = [
            MockValidationError(
                message="'not an integer' is not of type 'integer'",
                relative_path=["param"],
                instance="not an integer",
            )
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "param",
                    "errors": ["'not an integer' is not of type 'integer'"],
                }
            ],
        }

    def test_multiple_field_errors(self):
        errors = [
            MockValidationError(
                message="1 is not of type 'string'",
                relative_path=["param"],
            ),
            MockValidationError(
                message="2 is not of type 'string'",
                relative_path=["other_param"],
            ),
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {
            "valid": False,
            "errors": [
                {"property": "param", "errors": ["1 is not of type 'string'"]},
                {"property": "other_param", "errors": ["2 is not of type 'string'"]},
            ],
        }

    def test_array_of_strings(self):
        errors = [
            MockValidationError(
                message="2 is not of type 'string'",
                relative_path=["param", 1],
            ),
            MockValidationError(
                message="3 is not of type 'string'",
                relative_path=["param", 2],
            ),
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "param",
                    "errors": [
                        {"index": 1, "errors": ["2 is not of type 'string'"]},
                        {"index": 2, "errors": ["3 is not of type 'string'"]},
                    ],
                }
            ],
        }

    def test_array_of_objects(self):
        errors = [
            MockValidationError(
                message="'not an integer' is not of type 'integer'",
                relative_path=["param", 0, "population"],
                instance="not an integer",
            ),
            MockValidationError(
                message="1 is not of type 'string'",
                relative_path=["param", 0, "name"],
                instance=1,
            ),
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "param",
                    "errors": [
                        {
                            "index": 0,
                            "errors": [
                                {
                                    "property": "population",
                                    "errors": [
                                        "'not an integer' is not of type 'integer'"
                                    ],
                                },
                                {
                                    "property": "name",
                                    "errors": ["1 is not of type 'string'"],
                                },
                            ],
                        }
                    ],
                }
            ],
        }

    async def test_root_level_error(self):
        errors = [
            MockValidationError(
                message="Root level error!!",
                relative_path=[],
                instance=None,
            )
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {"valid": False, "errors": ["Root level error!!"]}

    def test_nested_error_under_property_with_its_own_error(self):
        schema = {
            "type": "object",
            "properties": {
                "param": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "nested": {
                            "type": "object",
                            "properties": {"x": {"type": "integer"}},
                            "required": ["x"],
                        }
                    },
                }
            },
        }
        errors = validate(
            {"param": {"unexpected": 1, "nested": {}}}, schema, preprocess=False
        )

        error_obj = build_error_obj(errors)

        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "param",
                    "errors": [
                        "Additional properties are not allowed"
                        " ('unexpected' was unexpected)",
                        {
                            "property": "nested",
                            "errors": [
                                {
                                    "property": "x",
                                    "errors": ["'x' is a required property"],
                                }
                            ],
                        },
                    ],
                }
            ],
        }

    def test_nested_error_under_index_with_its_own_error(self):
        schema = {
            "type": "object",
            "properties": {
                "rows": {
                    "type": "array",
                    "minItems": 3,
                    "items": {"type": "object", "required": ["id"]},
                }
            },
        }
        errors = validate({"rows": [{}, {}]}, schema, preprocess=False)

        error_obj = build_error_obj(errors)

        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "rows",
                    "errors": [
                        "[{}, {}] is too short",
                        {
                            "index": 0,
                            "errors": [
                                {
                                    "property": "id",
                                    "errors": ["'id' is a required property"],
                                }
                            ],
                        },
                        {
                            "index": 1,
                            "errors": [
                                {
                                    "property": "id",
                                    "errors": ["'id' is a required property"],
                                }
                            ],
                        },
                    ],
                }
            ],
        }


class TestBuildErrorObjectWithPlaceholders:
    def test_non_error_placeholder(self):
        class ValidPlaceholder(Placeholder):
            pass

        placeholder = ValidPlaceholder()
        assert not placeholder.is_error

        errors = [
            MockValidationError(
                message="'object at XXX is not of type 'string'",
                relative_path=["param"],
                instance=placeholder,
            )
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {"valid": True, "errors": []}

    def test_invalid_json(self):
        errors = [
            MockValidationError(
                message=InvalidJSON().message,
                relative_path=["param"],
                instance=InvalidJSON(),
            )
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "param",
                    "errors": ["Invalid JSON"],
                }
            ],
        }

    def test_invalid_json_with_detail(self):
        errors = [
            MockValidationError(
                message=InvalidJSON(detail="error at char 5").message,
                relative_path=["param"],
                instance=InvalidJSON(detail="error at char 5"),
            )
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "param",
                    "errors": ["Invalid JSON: error at char 5"],
                }
            ],
        }

    def test_value_not_found(self):
        errors = [
            MockValidationError(
                message=ValueNotFound().message,
                relative_path=["param"],
                instance=ValueNotFound(),
            )
        ]
        error_obj = build_error_obj(errors)
        assert error_obj == {
            "valid": False,
            "errors": [
                {
                    "property": "param",
                    "errors": ["Missing 'value' key in __prefect object"],
                }
            ],
        }


class TestPreprocessSchemaPydanticV1NullTypes:
    def test_pydantic_v1_required_int(self):
        """
        required_int: int
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "required_int": {
                    "title": "required_int",
                    "position": 0,
                    "type": "integer",
                }
            },
            "required": ["required_int"],
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert schema == preprocessed_schema

    def test_pydantic_v1_optional_int(self):
        """
        optional_int: int = 10
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int": {
                    "title": "optional_int",
                    "default": 10,
                    "position": 0,
                    "type": "integer",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v1_optional_int_default_none(self):
        """
        optional_int_default_none:Optional[int] = None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int_default_none": {
                    "title": "optional_int_default_none",
                    "position": 0,
                    "type": "integer",
                }
            },
        }
        # This is incorrect, the type should be "integer" or "null"
        # so we replace the type with anyOf including "null".
        # this the only time we "change" the type.
        # we cannot detect or fix the default value
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int_default_none": {
                    "title": "optional_int_default_none",
                    "position": 0,
                    "anyOf": [{"type": "integer"}, {"type": "null"}],
                }
            },
        }

    def test_pydantic_v1_required_int_or_none(self):
        """
        required_int_or_none: int | None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "required_int_or_none": {
                    "title": "required_int_or_none",
                    "position": 0,
                    "type": "integer",
                }
            },
            "required": ["required_int_or_none"],
        }
        # This is incorrect, the type should be "integer" or "null"
        # but there is no way to detect that from the schema alone
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v1_optional_int_or_none_default_none(self):
        """
        optional_int_or_none_default_none: int | None = None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int_or_none_default_none": {
                    "title": "optional_int_or_none_default_none",
                    "position": 0,
                    "type": "integer",
                }
            },
        }
        # This is incorrect, the type should be "integer" or "null"
        # so we replace the type with anyOf including "null"
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int_or_none_default_none": {
                    "title": "optional_int_or_none_default_none",
                    "position": 0,
                    "anyOf": [{"type": "integer"}, {"type": "null"}],
                }
            },
        }

    def test_pydantic_v1_optional_int_or_none_default_int(self):
        """
        optional_int_or_none_default_int: int | None = 10
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int_or_none_default_int": {
                    "title": "optional_int_or_none_default_int",
                    "default": 10,
                    "position": 0,
                    "type": "integer",
                }
            },
        }
        # This is incorrect, the type should be "integer" or "null"
        # but there is no way to detect that from the schema alone
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v1_model_required_int(self):
        """
        class MyModel(BaseModel):
            required_int: int
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "required_int": {"title": "Required Int", "type": "integer"}
                    },
                    "required": ["required_int"],
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v1_model_optional_int(self):
        """
        class MyModel(BaseModel):
            optional_int: int = 10
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "optional_int": {
                            "title": "Optional Int",
                            "default": 10,
                            "type": "integer",
                        }
                    },
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v1_model_required_int_or_none(self):
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "required_int_or_none": {
                            "title": "Required Int Or None",
                            "type": "integer",
                        }
                    },
                }
            },
        }
        # This is incorrect, the type should be "integer" or "null"
        # so we replace the type with anyOf including "null"
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "required_int_or_none": {
                            "title": "Required Int Or None",
                            "anyOf": [{"type": "integer"}, {"type": "null"}],
                        }
                    },
                }
            },
        }

    def test_pydantic_v1_model_optional_int_or_none_default_none(self):
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "optional_int_or_none_default_none": {
                            "title": "Optional Int Or None Default None",
                            "type": "integer",
                        }
                    },
                }
            },
        }
        # This is incorrect, the type should be "integer" or "null"
        # so we replace the type with anyOf including "null"
        # we have no way of detecting and fixing the default value
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "optional_int_or_none_default_none": {
                            "title": "Optional Int Or None Default None",
                            "anyOf": [{"type": "integer"}, {"type": "null"}],
                        }
                    },
                }
            },
        }

    def test_pydantic_v1_model_optional_int_or_none_default_int(self):
        """
        class MyModel(BaseModel):
            optional_int_or_none_default_int: int | None = 10
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "optional_int_or_none_default_int": {
                            "title": "Optional Int Or None Default Int",
                            "default": 10,
                            "type": "integer",
                        }
                    },
                }
            },
        }
        # This is incorrect, the type should be "integer" or "null"
        # but there is no way to detect that from the schema alone
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema


class TestPreprocessSchemaPydanticV2NullTypes:
    # We should always be conforming to PydanticV2 and there should
    # be no unintended changes here.
    def test_pydantic_v2_required_int(self):
        """
        required_int: int
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "required_int": {
                    "position": 0,
                    "title": "required_int",
                    "type": "integer",
                }
            },
            "required": ["required_int"],
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_optional_int(self):
        """
        optional_int: int = 10
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int": {
                    "default": 10,
                    "position": 0,
                    "title": "optional_int",
                    "type": "integer",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_optional_int_default_none(self):
        """
        optional_int_default_none:Optional[int] = None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int_default_none": {
                    "default": None,
                    "position": 0,
                    "title": "optional_int_default_none",
                    "type": "integer",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_required_int_or_none(self):
        """
        required_int_or_none: int | None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "required_int_or_none": {
                    "anyOf": [{"type": "integer"}, {"type": "null"}],
                    "position": 0,
                    "title": "required_int_or_none",
                }
            },
            "required": ["required_int_or_none"],
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_optional_int_or_none_default_none(self):
        """
        optional_int_or_none_default_none: int | None = None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int_or_none_default_none": {
                    "anyOf": [{"type": "integer"}, {"type": "null"}],
                    "default": None,
                    "position": 0,
                    "title": "optional_int_or_none_default_none",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_optional_int_or_none_default_int(self):
        """
        optional_int_or_none_default_int: int | None = 10
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "optional_int_or_none_default_int": {
                    "anyOf": [{"type": "integer"}, {"type": "null"}],
                    "default": 10,
                    "position": 0,
                    "title": "optional_int_or_none_default_int",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_required_int(self):
        """
        required_int: int
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "required_int": {"title": "Required Int", "type": "integer"}
                    },
                    "required": ["required_int"],
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_optional_int(self):
        """
        optional_int: int = 10
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "optional_int": {
                            "default": 10,
                            "title": "Optional Int",
                            "type": "integer",
                        }
                    },
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_optional_int_default_none(self):
        """
        optional_int_default_none:Optional[int] = None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "optional_int_default_none": {
                            "default": None,
                            "title": "Optional Int Default None",
                            "type": "integer",
                        }
                    },
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_required_int_or_none(self):
        """
        required_int_or_none: int | None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "required_int_or_none": {
                            "anyOf": [{"type": "integer"}, {"type": "null"}],
                            "title": "Required Int Or None",
                        }
                    },
                    "required": ["required_int_or_none"],
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_optional_int_or_none_default_none(self):
        """
        optional_int_or_none_default_none: int | None = None
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "optional_int_or_none_default_none": {
                            "anyOf": [{"type": "integer"}, {"type": "null"}],
                            "default": None,
                            "title": "Optional Int Or None Default None",
                        }
                    },
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_optional_int_or_none_default_int(self):
        """
        optional_int_or_none_default_int: int | None = 10
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "optional_int_or_none_default_int": {
                            "anyOf": [{"type": "integer"}, {"type": "null"}],
                            "default": 10,
                            "title": "Optional Int Or None Default Int",
                        }
                    },
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema


class TestPreprocessSchemaPydanticV1Tuples:
    async def test_pydantic_v1_single_type_tuple(self):
        """
        single_type_tuple: tuple[str]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "single_type_tuple": {
                    "title": "single_type_tuple",
                    "position": 0,
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 1,
                    "items": [{"type": "string"}],
                }
            },
            "required": ["single_type_tuple"],
        }
        # items cannot be an array with multiple
        # objects in Draft2020-12, so we change it to prefixItems
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "single_type_tuple": {
                    "title": "single_type_tuple",
                    "position": 0,
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 1,
                    "prefixItems": [{"type": "string"}],
                }
            },
            "required": ["single_type_tuple"],
        }

    async def test_pydantic_v1_union_type_tuple(self):
        """
        union_type_tuple: [str | int]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "union_type_tuple": {
                    "title": "union_type_tuple",
                    "position": 0,
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 1,
                    "items": [{"anyOf": [{"type": "string"}, {"type": "integer"}]}],
                }
            },
            "required": ["union_type_tuple"],
        }
        # items cannot be an array with multiple
        # objects in Draft2020-12, so we change it to prefixItems
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "union_type_tuple": {
                    "title": "union_type_tuple",
                    "position": 0,
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 1,
                    "prefixItems": [
                        {"anyOf": [{"type": "string"}, {"type": "integer"}]}
                    ],
                }
            },
            "required": ["union_type_tuple"],
        }

    async def test_pydantic_v1_ordered_multi_type_tuple(self):
        """
        ordered_multi_type_tuple: tuple[str, int]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "ordered_multi_type_tuple": {
                    "title": "ordered_multi_type_tuple",
                    "position": 0,
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 2,
                    "items": [{"type": "string"}, {"type": "integer"}],
                }
            },
            "required": ["ordered_multi_type_tuple"],
        }
        # items cannot be an array with multiple
        # objects in Draft2020-12, so we change it to prefixItems
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "ordered_multi_type_tuple": {
                    "title": "ordered_multi_type_tuple",
                    "position": 0,
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 2,
                    "prefixItems": [{"type": "string"}, {"type": "integer"}],
                }
            },
            "required": ["ordered_multi_type_tuple"],
        }

    async def test_pydantic_v1_model_single_type_tuple(self):
        """
        class MyModel(BaseModel):
            single_type_tuple: tuple[str]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "single_type_tuple": {
                            "title": "Single Type Tuple",
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 1,
                            "items": [{"type": "string"}],
                        }
                    },
                    "required": ["single_type_tuple"],
                }
            },
        }
        # items cannot be an array in Draft2020-12, so we change it to prefixItems
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "single_type_tuple": {
                            "title": "Single Type Tuple",
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 1,
                            "prefixItems": [{"type": "string"}],
                        }
                    },
                    "required": ["single_type_tuple"],
                }
            },
        }

    async def test_pydantic_v1_model_union_type_tuple(self):
        """
        class MyModel(BaseModel):
            union_type_tuple: tuple[str | int]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "union_type_tuple": {
                            "title": "Union Type Tuple",
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 1,
                            "items": [
                                {"anyOf": [{"type": "string"}, {"type": "integer"}]}
                            ],
                        }
                    },
                    "required": ["union_type_tuple"],
                }
            },
        }
        # items cannot be an array with multiple
        # objects in Draft2020-12, so we change it to prefixItems
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "union_type_tuple": {
                            "title": "Union Type Tuple",
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 1,
                            "prefixItems": [
                                {"anyOf": [{"type": "string"}, {"type": "integer"}]}
                            ],
                        }
                    },
                    "required": ["union_type_tuple"],
                }
            },
        }

    async def test_pydantic_v1_model_ordered_multi_type_tuple(self):
        """
        class MyModel(BaseModel):
            ordered_multi_type_tuple: tuple[str, int]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "ordered_multi_type_tuple": {
                            "title": "Ordered Multi Type Tuple",
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 2,
                            "items": [{"type": "string"}, {"type": "integer"}],
                        }
                    },
                    "required": ["ordered_multi_type_tuple"],
                }
            },
        }

        # items cannot be an array with multiple
        # objects in Draft2020-12, so we change it to prefixItems
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "title": "param",
                    "position": 0,
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "ordered_multi_type_tuple": {
                            "title": "Ordered Multi Type Tuple",
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 2,
                            "prefixItems": [{"type": "string"}, {"type": "integer"}],
                        }
                    },
                    "required": ["ordered_multi_type_tuple"],
                }
            },
        }


class TestPreprocessSchemaBlockTypes:
    """Regression tests for block type handling in preprocess_schema.

    See: https://github.com/PrefectHQ/prefect/issues/19935
    """

    def test_block_type_slug_with_mismatched_title_does_not_raise(self):
        """When a definition has block_type_slug and the dict key differs from
        the title, preprocess_schema should not raise RuntimeError.

        This bug occurred because the code modified schema["definitions"] while
        iterating over it - adding a new key when title != dict key.
        """
        schema = {
            "properties": {
                "my_block": {"$ref": "#/definitions/prefect__blocks__system__Secret"}
            },
            "definitions": {
                # Key is the full module path, but title is just "Secret"
                "prefect__blocks__system__Secret": {
                    "title": "Secret",  # Different from the dict key!
                    "block_type_slug": "secret",
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                }
            },
        }

        # This should not raise RuntimeError: dictionary changed size during iteration
        result = preprocess_schema(schema)

        # The referenced definition should allow a block reference
        assert "Secret" not in result["definitions"]
        assert "anyOf" in result["definitions"]["prefect__blocks__system__Secret"]
        assert is_valid(
            {"my_block": {"$ref": {"block_document_id": str(uuid.uuid4())}}}, schema
        )

    @pytest.mark.parametrize("definitions_key", ["definitions", "$defs"])
    def test_block_type_definitions_accept_block_references(self, definitions_key: str):
        schema = {
            "type": "object",
            "properties": {
                "registry_credentials": {
                    "anyOf": [
                        {"$ref": f"#/{definitions_key}/DockerRegistryCredentials"},
                        {"type": "null"},
                    ],
                    "default": None,
                }
            },
            definitions_key: {
                "DockerRegistryCredentials": {
                    "title": "DockerRegistryCredentials",
                    "block_type_slug": "docker-registry-credentials",
                    "block_schema_references": {},
                    "type": "object",
                    "properties": {
                        "username": {"type": "string"},
                        "password": {"type": "string"},
                        "registry_url": {"type": "string"},
                    },
                    "required": ["username", "password", "registry_url"],
                }
            },
        }

        result = preprocess_schema(schema)
        assert "anyOf" in result[definitions_key]["DockerRegistryCredentials"]

        block_document_id = str(uuid.uuid4())
        for ref in [block_document_id, {"block_document_id": block_document_id}]:
            assert is_valid({"registry_credentials": {"$ref": ref}}, schema)

        assert is_valid(
            {
                "registry_credentials": {
                    "username": "user",
                    "password": "pass",
                    "registry_url": "index.docker.io",
                }
            },
            schema,
        )
        assert not is_valid({"registry_credentials": "not-an-object"}, schema)
        assert not is_valid({"registry_credentials": {"$ref": {}}}, schema)
        assert not is_valid({"registry_credentials": {"username": "user"}}, schema)

    @pytest.mark.parametrize("definitions_key", ["definitions", "$defs"])
    def test_block_type_without_required_fields_accepts_block_references(
        self, definitions_key: str
    ):
        schema = {
            "type": "object",
            "properties": {
                "aws_credentials": {"$ref": f"#/{definitions_key}/AwsCredentials"}
            },
            definitions_key: {
                "AwsCredentials": {
                    "title": "AwsCredentials",
                    "block_type_slug": "aws-credentials",
                    "block_schema_references": {},
                    "type": "object",
                    "properties": {
                        "aws_access_key_id": {"type": "string"},
                        "region_name": {"type": "string"},
                    },
                }
            },
        }

        assert is_valid(
            {"aws_credentials": {"$ref": {"block_document_id": str(uuid.uuid4())}}},
            schema,
        )
        assert is_valid({"aws_credentials": {"region_name": "us-east-1"}}, schema)
        assert not is_valid({"aws_credentials": "not-an-object"}, schema)
        assert not is_valid({"aws_credentials": {"$ref": "not-a-uuid"}}, schema)
        assert not is_valid({"aws_credentials": {"$ref": {}}}, schema)

    def test_boolean_defs_are_left_unchanged(self):
        schema = {
            "type": "object",
            "properties": {"forbidden": {"$ref": "#/$defs/Forbidden"}},
            "$defs": {"Forbidden": False},
        }

        assert preprocess_schema(schema)["$defs"] == {"Forbidden": False}
        assert is_valid({}, schema)
        assert not is_valid({"forbidden": 1}, schema)

    @pytest.mark.parametrize("definitions_key", ["definitions", "$defs"])
    @pytest.mark.parametrize("ignore_required", [False, True])
    def test_ignore_required_for_block_definitions(
        self, definitions_key: str, ignore_required: bool
    ):
        schema = {
            "type": "object",
            "properties": {"credentials": {"$ref": f"#/{definitions_key}/Credentials"}},
            definitions_key: {
                "Credentials": {
                    "type": "object",
                    "title": "Credentials",
                    "block_type_slug": "credentials",
                    "properties": {
                        "username": {"type": "string"},
                        "password": {"type": "string"},
                    },
                    "required": ["username", "password"],
                }
            },
        }
        original_schema = deepcopy(schema)

        for partial in [{}, {"username": "user"}]:
            errors = validate(
                {"credentials": partial}, schema, ignore_required=ignore_required
            )
            assert bool(errors) is not ignore_required

        reference = {"$ref": {"block_document_id": str(uuid.uuid4())}}
        assert not validate(
            {"credentials": reference}, schema, ignore_required=ignore_required
        )
        for invalid in [
            {"username": 123},
            {"username": None},
            {"$ref": {}},
            {"$ref": "not-a-uuid"},
        ]:
            assert validate(
                {"credentials": invalid}, schema, ignore_required=ignore_required
            )
        assert schema == original_schema

    @pytest.mark.parametrize("definitions_key", [None, "definitions", "$defs"])
    @pytest.mark.parametrize("nested", [False, True])
    @pytest.mark.parametrize("property_schema", [False, True])
    def test_boolean_property_schemas(
        self, definitions_key: str | None, nested: bool, property_schema: bool
    ):
        schema = {"type": "object", "properties": {"value": property_schema}}
        values = {"value": 42}
        if nested:
            schema = {
                "type": "object",
                "properties": {"nested": schema},
                "required": ["nested"],
            }
            values = {"nested": values}
        if definitions_key:
            schema = {
                "type": "object",
                "properties": {"model": {"$ref": f"#/{definitions_key}/Model"}},
                definitions_key: {"Model": schema},
            }
            values = {"model": values}
        original_schema = deepcopy(schema)

        assert bool(validate(values, schema)) is not property_schema
        assert schema == original_schema

    def test_defs_properties_are_preprocessed(self):
        schema = {
            "type": "object",
            "properties": {"param": {"$ref": "#/$defs/MyModel"}},
            "required": ["param"],
            "$defs": {
                "MyModel": {
                    "title": "MyModel",
                    "type": "object",
                    "properties": {
                        "optional_int": {"type": "integer"},
                        "tuple_items": {
                            "type": "array",
                            "items": [{"type": "string"}, {"type": "integer"}],
                        },
                    },
                }
            },
        }

        result = preprocess_schema(schema)
        assert result["$defs"]["MyModel"]["properties"] == {
            "optional_int": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "tuple_items": {
                "anyOf": [{"type": "array"}, {"type": "null"}],
                "prefixItems": [{"type": "string"}, {"type": "integer"}],
            },
        }


class TestPreprocessSchemaPydanticV2Tuples:
    # We should always be conforming to PydanticV2 and there should
    # be no unintended changes here.
    def test_pydantic_v2_single_type_tuple(self):
        """
        single_type_tuple: tuple[str]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "single_type_tuple": {
                    "maxItems": 1,
                    "minItems": 1,
                    "position": 0,
                    "prefixItems": [{"type": "string"}],
                    "title": "single_type_tuple",
                    "type": "array",
                }
            },
            "required": ["single_type_tuple"],
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_union_type_tuple(self):
        """
        union_type_tuple: tuple[str | int]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "union_type_tuple": {
                    "maxItems": 1,
                    "minItems": 1,
                    "position": 0,
                    "prefixItems": [
                        {"anyOf": [{"type": "string"}, {"type": "integer"}]}
                    ],
                    "title": "union_type_tuple",
                    "type": "array",
                }
            },
            "required": ["union_type_tuple"],
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_ordered_multi_type_tuple(self):
        """
        ordered_multi_type_tuple: tuple[str, int]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "ordered_multi_type_tuple": {
                    "maxItems": 2,
                    "minItems": 2,
                    "position": 0,
                    "prefixItems": [{"type": "string"}, {"type": "integer"}],
                    "title": "ordered_multi_type_tuple",
                    "type": "array",
                }
            },
            "required": ["ordered_multi_type_tuple"],
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_single_type_tuple(self):
        """
        class MyModel(BaseModel):
            single_type_tuple: tuple[str]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "single_type_tuple": {
                            "maxItems": 1,
                            "minItems": 1,
                            "prefixItems": [{"type": "string"}],
                            "title": "Single Type Tuple",
                            "type": "array",
                        }
                    },
                    "required": ["single_type_tuple"],
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_union_type_tuple(self):
        """
        class MyModel(BaseModel):
            union_type_tuple: tuple[str | int]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "union_type_tuple": {
                            "maxItems": 1,
                            "minItems": 1,
                            "prefixItems": [
                                {"anyOf": [{"type": "string"}, {"type": "integer"}]}
                            ],
                            "title": "Union Type Tuple",
                            "type": "array",
                        }
                    },
                    "required": ["union_type_tuple"],
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema

    def test_pydantic_v2_model_ordered_multi_type_tuple(self):
        """
        class MyModel(BaseModel):
            ordered_multi_type_tuple: tuple[str, int]
        """
        schema = {
            "title": "Parameters",
            "type": "object",
            "properties": {
                "param": {
                    "allOf": [{"$ref": "#/definitions/MyModel"}],
                    "position": 0,
                    "title": "param",
                }
            },
            "required": ["param"],
            "definitions": {
                "MyModel": {
                    "properties": {
                        "ordered_multi_type_tuple": {
                            "maxItems": 2,
                            "minItems": 2,
                            "prefixItems": [{"type": "string"}, {"type": "integer"}],
                            "title": "Ordered Multi Type Tuple",
                            "type": "array",
                        }
                    },
                    "required": ["ordered_multi_type_tuple"],
                    "title": "MyModel",
                    "type": "object",
                }
            },
        }
        # no change
        preprocessed_schema = preprocess_schema(schema)
        assert preprocessed_schema == schema


class TestPreprocessSchemaNestedRequired:
    @staticmethod
    def _schema(
        nested_first: bool, parent_required: list[str], nested_required: list[str]
    ) -> dict[str, Any]:
        nested: dict[str, Any] = {
            "type": "object",
            "properties": {
                "inner": {"type": "string"},
                "plain": {"type": "string"},
            },
            "required": nested_required,
        }
        plain: dict[str, Any] = {"type": "string"}
        props = (
            {"nested": nested, "plain": plain}
            if nested_first
            else {"plain": plain, "nested": nested}
        )
        return {"type": "object", "properties": props, "required": parent_required}

    @pytest.mark.parametrize("nested_first", [True, False])
    def test_optional_sibling_accepts_none_regardless_of_order(
        self, nested_first: bool
    ):
        schema = self._schema(nested_first, ["nested"], ["plain"])
        obj = {"nested": {"plain": "Example"}, "plain": None}
        assert validate(obj, schema) == []

    @pytest.mark.parametrize("nested_first", [True, False])
    def test_required_sibling_rejects_none_regardless_of_order(
        self, nested_first: bool
    ):
        schema = self._schema(nested_first, ["nested", "plain"], ["inner"])
        obj = {"nested": {"inner": "Example"}, "plain": None}
        errors = validate(obj, schema)
        assert [e.message for e in errors] == ["None is not of type 'string'"]

    def test_allow_none_with_default_is_forwarded_to_nested_properties(self):
        schema = {
            "type": "object",
            "properties": {
                "top": {"type": "string", "default": "abc"},
                "nested": {
                    "type": "object",
                    "properties": {"inner": {"type": "string", "default": "abc"}},
                },
            },
        }
        obj = {"top": None, "nested": {"inner": None}}
        assert validate(obj, schema, allow_none_with_default=True) == []
        assert len(validate(obj, schema)) == 2


class TestValidateRaiseOnErrorFormatChecker:
    @pytest.mark.parametrize(
        ("fmt", "invalid_value", "valid_value"),
        [
            ("uuid", "not-a-uuid", "12345678-1234-5678-1234-567812345678"),
            ("date", "not-a-date", "2026-12-27"),
            ("date-time", "not-a-datetime", "2026-12-27T12:00:00Z"),
            ("date-time", "2025-10-24", "2025-10-24T11:05:30.123456"),
            ("date-time", "2025-10-24T11:05:30,123456", "2025-10-24T11:05:30"),
            ("time", "not-a-time", "11:05:30.123456"),
            ("time", "11:05:30,123456", "11:05:30"),
            ("time", "25:00:00", "11:05:30Z"),
        ],
    )
    def test_raise_on_error_enforces_format_checks(
        self, fmt: str, invalid_value: str, valid_value: str
    ):
        schema = {
            "type": "object",
            "properties": {"field": {"type": "string", "format": fmt}},
            "required": ["field"],
        }

        assert len(validate({"field": invalid_value}, schema)) == 1
        with pytest.raises(
            ValidationError, match="Validation failed for field 'field'"
        ):
            validate({"field": invalid_value}, schema, raise_on_error=True)

        assert validate({"field": valid_value}, schema) == []
        assert validate({"field": valid_value}, schema, raise_on_error=True) == []

    def test_nested_naive_datetime_and_time_valid_in_both_modes(self):
        schema = {
            "type": "object",
            "$defs": {
                "Nested": {
                    "type": "object",
                    "properties": {
                        "naive_dt": {"type": "string", "format": "date-time"}
                    },
                    "required": ["naive_dt"],
                }
            },
            "properties": {
                "dt": {"type": "string", "format": "date-time"},
                "t": {"type": "string", "format": "time"},
                "nested": {"$ref": "#/$defs/Nested"},
            },
            "required": ["dt", "t", "nested"],
        }
        obj = {
            "dt": "2025-10-24T11:05:30.123456",
            "t": "11:05:30.123456",
            "nested": {"naive_dt": "2025-10-24T11:05:30.123456"},
        }

        assert validate(obj, schema) == []
        assert validate(obj, schema, raise_on_error=True) == []
