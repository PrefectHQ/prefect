from collections.abc import Callable

import pytest

from prefect.types.names import (
    raise_on_name_alphanumeric_dashes_only,
    raise_on_name_alphanumeric_dashes_underscores_only,
    raise_on_name_alphanumeric_underscores_only,
)


@pytest.mark.parametrize(
    "validator",
    [
        raise_on_name_alphanumeric_dashes_only,
        raise_on_name_alphanumeric_underscores_only,
        raise_on_name_alphanumeric_dashes_underscores_only,
    ],
)
@pytest.mark.parametrize("value", ["", "abc\n", "\n"])
def test_name_validators_reject_empty_and_trailing_newline(
    validator: Callable[[str], str], value: str
):
    with pytest.raises(ValueError, match="must only contain lowercase letters"):
        validator(value)


def test_dashes_validator_accepts_valid_and_none():
    assert raise_on_name_alphanumeric_dashes_only("my-block-1") == "my-block-1"
    assert raise_on_name_alphanumeric_dashes_only(None) is None


def test_underscores_validator_accepts_valid_and_none():
    assert raise_on_name_alphanumeric_underscores_only("my_var_1") == "my_var_1"
    assert raise_on_name_alphanumeric_underscores_only(None) is None


def test_dashes_underscores_validator_accepts_valid():
    assert raise_on_name_alphanumeric_dashes_underscores_only("my-var_1") == "my-var_1"


@pytest.mark.parametrize(
    "validator,value",
    [
        (raise_on_name_alphanumeric_dashes_only, "My-Block"),
        (raise_on_name_alphanumeric_dashes_only, "my_block"),
        (raise_on_name_alphanumeric_underscores_only, "my-var"),
        (raise_on_name_alphanumeric_dashes_underscores_only, "my var"),
    ],
)
def test_name_validators_still_reject_disallowed_characters(
    validator: Callable[[str], str], value: str
):
    with pytest.raises(ValueError, match="must only contain lowercase letters"):
        validator(value)
