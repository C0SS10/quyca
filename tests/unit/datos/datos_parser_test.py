"""Abstract reconstruction and output values of the table viewer."""

import json
from datetime import date, datetime, timezone

import pytest

from quyca.parsers import datos_parser

INDEX = {"world": [1, 3], "Hello": [0], "again,": [2]}


@pytest.mark.parametrize("index", [INDEX, {"IndexLength": 4, "InvertedIndex": INDEX}])
def test_abstract_is_rebuilt_in_order(index: dict) -> None:
    assert datos_parser.parse_abstract(json.dumps(index)) == "Hello world again, world"


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "{}", "[]", '"text"', "{not json", "null", '{"a": "0"}', '{"a": [-1, 1.5, true, "2"]}', 7],
)
def test_empty_or_broken_index(value: object) -> None:
    assert datos_parser.parse_abstract(value) is None


def test_gaps_and_huge_positions_do_not_use_memory() -> None:
    assert datos_parser.parse_abstract('{"far": [999999999999], "near": [0]}') == "near far"


def test_values() -> None:
    row = {"d": date(2020, 1, 2), "m": datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc), "f": float("nan"), "b": True}

    assert datos_parser.parse_row(row) == {"d": "2020-01-02", "m": "2020-01-02T03:04:05Z", "f": None, "b": True}


def test_csv_values_do_not_run_as_formulas() -> None:
    assert datos_parser.parse_csv_value('=HYPERLINK("x")') == '\'=HYPERLINK("x")'
    assert datos_parser.parse_csv_value(-3) == -3
    assert datos_parser.parse_csv_value(["a", "b"]) == "a | b"
    assert datos_parser.parse_csv_value(False) == "false"
    assert datos_parser.parse_csv_value(None) == ""


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Ana Prueba", "Ana Prueba"),
        ("Ana Prueba 12345678", "Ana Prueba"),
        ("1234567890 Ana Prueba", "Ana Prueba"),
        ("Ana Prueba (1.234.567)", "Ana Prueba"),
        ("Ana CC123456789 Prueba", "Ana CC Prueba"),
        ("Grupo 2020 de prueba 12345", "Grupo 2020 de prueba 12345"),
        (None, None),
    ],
)
def test_strip_long_numbers(name: str | None, expected: str | None) -> None:
    assert datos_parser.strip_long_numbers(name) == expected


def test_line_breaks_inside_a_cell_become_one_space() -> None:
    assert datos_parser.parse_csv_value("uno\r\ndos\n\ntres") == "uno dos tres"
    assert datos_parser.parse_csv_value(["a\nb", "c"]) == "a b | c"
    assert datos_parser.parse_csv_value("\n=1+1") == " =1+1"  # a leading break leaves a space, not a formula
