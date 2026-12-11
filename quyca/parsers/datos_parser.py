"""Formats the rows of the table viewer: JSON values, CSV and the abstract."""

import json
import math
import re
from datetime import date, datetime, timezone
from typing import Any

from quyca.constants.datos_catalog import PERSON_NAME_COLUMNS

# Real abstracts have a few thousand words; the cap keeps a broken index from using memory without bound.
MAX_ABSTRACT_WORDS = 20_000
CSV_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")
CSV_LIST_SEPARATOR = " | "
# Six or more digits, also written with thousands separators: nothing a name needs.
LONG_NUMBER_RE = re.compile(r"(?<!\d)(?:\d{1,3}(?:[.,]\d{3}){2,3}|\d{6,})(?!\d)")
EMPTY_BRACKETS_RE = re.compile(r"\(\s*\)|\[\s*\]")
# A line break inside a cell splits the row in the classic import of a spreadsheet: it becomes one space.
LINE_BREAKS_RE = re.compile(r"[\r\n]+")


def parse_value(value: Any) -> Any:
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (list, tuple)):
        return [parse_value(item) for item in value]
    return value


def strip_long_numbers(name: Any) -> Any:
    """A person's name without long numbers (D-037: they can be identity documents)."""
    if not isinstance(name, str) or not LONG_NUMBER_RE.search(name):
        return name
    return " ".join(EMPTY_BRACKETS_RE.sub("", LONG_NUMBER_RE.sub("", name)).split())


def parse_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        name: strip_long_numbers(value) if name in PERSON_NAME_COLUMNS else parse_value(value)
        for name, value in row.items()
    }


def parse_csv_value(value: Any) -> Any:
    """Text that a spreadsheet would run as a formula gets a leading apostrophe."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        value = CSV_LIST_SEPARATOR.join(str(item) for item in value)
    if isinstance(value, str):
        value = LINE_BREAKS_RE.sub(" ", value)
    if isinstance(value, str) and value.startswith(CSV_FORMULA_STARTS):
        return "'" + value
    return value


def parse_abstract(inverted_index: Any) -> str | None:
    """Text from an inverted index {word: [positions]} (also wrapped as {"InvertedIndex": {...}}).

    Anything that does not have that shape is ignored; None means there is no text to show."""
    if not isinstance(inverted_index, str) or not inverted_index.strip():
        return None
    try:
        index = json.loads(inverted_index)
    except (ValueError, RecursionError):
        return None
    if isinstance(index, dict) and isinstance(index.get("InvertedIndex"), dict):
        index = index["InvertedIndex"]
    if not isinstance(index, dict):
        return None
    words: dict[int, str] = {}
    for word, positions in index.items():
        if not isinstance(positions, list):
            continue
        for position in positions:
            if type(position) is int and position >= 0:
                words[position] = word
            if len(words) > MAX_ABSTRACT_WORDS:
                break
        if len(words) > MAX_ABSTRACT_WORDS:
            break
    text = " ".join(words[position] for position in sorted(words)[:MAX_ABSTRACT_WORDS])
    return text.strip() or None
