"""Unit tests for mgba_mcp.utils.parse_int (C1 regression suite)."""
import pytest

from mgba_mcp.utils import parse_int


@pytest.mark.parametrize("value,expected", [
    (60, 60),
    (0, 0),
    (-5, -5),
])
def test_int_passthrough(value: int, expected: int) -> None:
    assert parse_int(value, "param") == expected


@pytest.mark.parametrize("value,expected", [
    ("60", 60),
    ("-5", -5),
    (" 42 ", 42),
])
def test_decimal_strings(value: str, expected: int) -> None:
    assert parse_int(value, "param") == expected


@pytest.mark.parametrize("value,expected", [
    ("0x3C", 60),
    ("0X3C", 60),
    ("0x0", 0),
])
def test_hex_strings(value: str, expected: int) -> None:
    assert parse_int(value, "param") == expected


def test_integral_float() -> None:
    assert parse_int(60.0, "param") == 60


@pytest.mark.parametrize("value", [
    True,
    False,
    "",
    "   ",
    "junk",
    "0xZZ",
    60.5,
    None,
])
def test_rejections(value) -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_int(value, "my_param")
    assert "my_param" in str(exc_info.value), f"parameter name missing from error: {exc_info.value}"


def test_rejection_message_content() -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_int("not-a-number", "entity_base")
    assert "cannot parse" in str(exc_info.value)
