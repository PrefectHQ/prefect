import pytest

from prefect.utilities.names import obfuscate, obfuscate_string


@pytest.mark.parametrize(
    "s, expected",
    [
        ("", "********"),
        ("abcdefghij", "********"),
        ("abcdefghijk", "*******k"),
        ("abcdefghijklmn", "****klmn"),
        ("ABCDEFGHIJKLmNO", "****LmNO"),
        ("              o", "****   o"),
    ],
)
def test_obfuscate_string(s, expected):
    # default is not to reveal any characters
    assert obfuscate_string(s) == obfuscate_string(s, show_tail=False) == "*" * 8
    # show tail
    assert obfuscate_string(s, show_tail=True) == expected


@pytest.mark.parametrize(
    "s, expected",
    [
        (None, "********"),
        ("", "********"),
        ("abcdefghijklm", "*****klm"),
        (1, "********"),
    ],
)
def test_obfuscate(s, expected):
    # default is not to reveal any characters
    assert obfuscate(s) == obfuscate(s, show_tail=False) == "*" * 8
    # show tail
    assert obfuscate(s, show_tail=True) == expected
