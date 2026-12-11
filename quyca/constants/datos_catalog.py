"""The viewer catalog (owned by architecture, copied unmodified): the allow list of themes, columns and filters."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

CATALOG_PATH = Path(__file__).resolve().parents[1] / "datos" / "catalogo_visor_v1.json"

# Every row carries it; `titulo` of each theme says where it comes from.
TITLE_COLUMN = "title"
# Columns that hold names of people. Some records have a long number typed in them (it can be an identity document):
# no open API shows those (D-037), so quyca drops the number and does not let anyone search these columns by digits.
PERSON_NAME_COLUMNS = frozenset({"full_name", "first_names", "last_names"})
PERSON_NAME_SECTION_COLUMNS = frozenset({("patent_applicants", "name")})
# Reconstructed by quyca from this column of work_abstracts (D-028).
ABSTRACT_COLUMN = "abstract"
ABSTRACT_SOURCE_COLUMN = "abstract_inverted_index"


@lru_cache(maxsize=1)
def get_catalog() -> dict[str, Any]:
    catalog: dict[str, Any] = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    return catalog


def get_theme(theme_id: str) -> dict[str, Any] | None:
    return next((theme for theme in get_catalog()["temas"] if theme["id"] == theme_id), None)


def get_columns(theme: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {column["col"]: column for column in theme["columnas"]}


def get_row_columns(theme: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Columns of the table of the theme: those with `origen` live in a child table and only filter and count."""
    return {name: column for name, column in get_columns(theme).items() if "origen" not in column}


def get_aliases(theme: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Fields of the answer that come from another table (`enriquecer` with `alias`), by name."""
    return {item["alias"]: item for item in theme.get("enriquecer", []) if "alias" in item}


# The rule `institucion_raiz` skips the related affiliations of these types: what is left is the institution.
ROOT_EXCLUDED_TYPES = ("group", "faculty", "department")


# In `valores` and in the filters, the code of an empty value (NULL).
NULL_CODE = "__null__"


def get_labels(theme: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Columns with `valores` ({code: label}): their CSV comes out with the label."""
    return {name: column["valores"] for name, column in get_row_columns(theme).items() if "valores" in column}


def get_selector(theme_id: str) -> dict[str, Any] | None:
    """The selector that points at a theme (the first one, which carries the `variantes` if any): its theme can be
    asked for suggestions."""
    selectors = [
        column["selector"]
        for theme in get_catalog()["temas"]
        for column in theme["columnas"]
        if column.get("selector", {}).get("tema") == theme_id
    ]
    return next((item for item in selectors if "variantes" in item), selectors[0] if selectors else None)
