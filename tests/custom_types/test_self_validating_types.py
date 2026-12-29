from functools import partial
from typing import Annotated, Set

import pytest
from pydantic import BaseModel, BeforeValidator, TypeAdapter, ValidationError

from prefect.types import (
    NonNegativeInteger,
    PositiveInteger,
    validate_set_T_from_delim_string,
)


class TestConstrainedIntegers:
    @pytest.mark.parametrize(
        "integer_type,valid_value",
        [
            (PositiveInteger, 1),
            (NonNegativeInteger, 0),
        ],
    )
    def test_valid_integer(self, integer_type, valid_value):
        class Model(BaseModel):
            value: integer_type

        m = Model(value=valid_value)
        assert m.value == valid_value

    @pytest.mark.parametrize(
        "integer_type,invalid_value",
        [
            (PositiveInteger, 0),
            (NonNegativeInteger, -1),
        ],
    )
    def test_invalid_integer(self, integer_type, invalid_value):
        class Model(BaseModel):
            value: integer_type

        with pytest.raises(ValidationError):
            Model(value=invalid_value)


class TestCustomValidationLogic:
    @pytest.mark.parametrize(
        "value,delim,expected",
        [
            (None, None, set()),
            ("", None, set()),
            ("429", None, {429}),
            ("404,429,503", None, {404, 429, 503}),
            ("401|403|409", "|", {401, 403, 409}),
            ("404,429,", None, {404, 429}),
            ("404,,429", None, {404, 429}),
            (" 404 , ", None, {404}),
            (419, None, {419}),
            ({307, 404, 429, 503}, None, {307, 404, 429, 503}),
        ],
        ids=[
            "None",
            "empty string",
            "single int as string",
            "comma separated ints as string",
            "pipe separated ints as string",
            "trailing comma",
            "empty item between commas",
            "whitespace-only item",
            "single int",
            "multiple ints in set",
        ],
    )
    def test_valid_set_of_ints(self, value, delim, expected):
        """e.g. scooping PREFECT_CLIENT_RETRY_EXTRA_CODES"""
        scoop_set_int_from_string = BeforeValidator(
            partial(validate_set_T_from_delim_string, type_=int, delim=delim)
        )
        _type = Annotated[Set[int], scoop_set_int_from_string]
        assert TypeAdapter(_type).validate_python(value) == expected

    def test_empty_items_are_not_kept_as_empty_strings(self):
        # An empty string would make e.g. `PREFECT_LOGGING_EXTRA_LOGGERS=foo,`
        # attach Prefect's handlers to the root logger (`logging.getLogger("")`)
        scoop_set_str_from_string = BeforeValidator(
            partial(validate_set_T_from_delim_string, type_=str)
        )
        _type = Annotated[Set[str], scoop_set_str_from_string]
        assert TypeAdapter(_type).validate_python("foo,") == {"foo"}
        assert TypeAdapter(_type).validate_python("foo,,bar") == {"foo", "bar"}

    def test_only_separators_is_not_treated_as_unset(self):
        # An explicitly supplied list with no valid names, e.g.
        # `PREFECT_PLUGINS_ALLOW=,`, must keep filtering everything rather than turn
        # into an empty set, which means "no filter"
        scoop_set_str_from_string = BeforeValidator(
            partial(validate_set_T_from_delim_string, type_=str)
        )
        _type = Annotated[Set[str], scoop_set_str_from_string]
        allow = TypeAdapter(_type).validate_python(",")
        assert allow
        assert "some-plugin" not in allow

    def test_invalid_list_of_ints(self):
        scoop_set_int_from_string = BeforeValidator(
            partial(validate_set_T_from_delim_string, type_=int)
        )
        _type = Annotated[Set[int], scoop_set_int_from_string]
        with pytest.raises(ValidationError, match="should be a valid int"):
            TypeAdapter(_type).validate_python("just,trust,me")
