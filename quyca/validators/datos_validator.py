"""Turns the query string of the table viewer into a query description. Only what the catalog lists gets through, and
user values never become SQL text: they travel as bound parameters."""

import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping

from quyca.constants.datos_catalog import (
    PERSON_NAME_COLUMNS,
    NULL_CODE,
    TITLE_COLUMN,
    get_aliases,
    get_columns,
    get_row_columns,
    get_selector,
    get_theme,
)
from quyca.exceptions import DatosException

PAGE_SIZES = (10, 20, 50, 100)
MAX_OFFSET = 100_000
MAX_VALUES = 100
MAX_VALUE_LENGTH = 500
MAX_SORT_KEYS = 3
MAX_FACETS = 6
SEARCH_LENGTH = (3, 100)
DATE_RANGE = (date(1900, 1, 1), date(2299, 12, 31))
INTEGER_RE = re.compile(r"^-?\d{1,9}$")
DOI_PREFIX_RE = re.compile(r"^((https?://)?(dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)


@dataclass(frozen=True)
class Condition:
    column: str
    operator: str  # "in", "has_any", "gte", "lte" or "contains"
    column_type: str
    values: tuple[Any, ...]
    # For a column of a child table: (key of the theme, child table, column of the child that points to the key).
    child: tuple[str, str, str] | None = None
    # When that child hangs from a bridge table: (bridge, column of the bridge that points to the key, column of the
    # bridge that the child points to).
    via: tuple[str, str, str] | None = None
    # With dependencies: (table of the relations, column of the relation that holds the dependency, column that holds
    # the chosen affiliation). The filter then accepts the chosen values and every row related to them.
    dependencies: tuple[str, str, str] | None = None
    # `__no`: the rows that meet none of the values (a row without the column passes).
    negate: bool = False
    # The code `__null__` of a column with `valores` was asked for: the rows where the column is empty also meet it.
    with_null: bool = False
    # `origen.condicion` of the column: fixed (column, value) pairs added to the subquery of the child table.
    child_where: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SortKey:
    column: str
    descending: bool


def invalid(message: str) -> DatosException:
    return DatosException(message, "validacion", 400)


def validate_theme(theme_id: str) -> dict[str, Any]:
    theme = get_theme(theme_id)
    if theme is None:
        raise invalid("Ese tema no está disponible.")
    return theme


def validate_value(raw: str, column: str, column_type: str) -> Any:
    error = invalid(f"Valor no válido para '{column}'.")
    if len(raw) > MAX_VALUE_LENGTH or "\x00" in raw:
        raise error
    if column_type == "entero":
        if not INTEGER_RE.match(raw):
            raise error
        return int(raw)
    if column_type == "decimal":
        try:
            number = float(raw)
        except ValueError as exc:
            raise error from exc
        if not math.isfinite(number):
            raise error
        return number
    if column_type == "fecha":
        try:
            parsed = date.fromisoformat(raw)
        except ValueError as exc:
            raise error from exc
        if not DATE_RANGE[0] <= parsed <= DATE_RANGE[1]:
            raise error
        return parsed
    if column_type == "booleano":
        if raw not in ("true", "false"):
            raise error
        return raw == "true"
    return raw


def doi_variants(values: list[str]) -> list[str]:
    """A DOI may be written bare or as a doi.org URL: match both forms."""
    variants: list[str] = []
    for value in values:
        bare = DOI_PREFIX_RE.sub("", value.strip()).lower()
        variants.extend([value, bare, f"https://doi.org/{bare}"])
    return list(dict.fromkeys(variants))


def validate_search(values: list[str], column: str) -> str:
    """Text of a `contiene` filter."""
    if len(values) > 1:
        raise invalid(f"'{column}__contiene' no se puede repetir.")
    text = values[0].strip()
    if not SEARCH_LENGTH[0] <= len(text) <= SEARCH_LENGTH[1] or "\x00" in text:
        raise invalid(f"La búsqueda debe tener entre {SEARCH_LENGTH[0]} y {SEARCH_LENGTH[1]} caracteres.")
    if column in PERSON_NAME_COLUMNS and any(char.isdigit() for char in text):
        raise invalid("La búsqueda por nombre no admite números.")
    return text


def validate_filters(theme: dict[str, Any], args: Mapping[str, list[str]], reserved: set[str]) -> list[Condition]:
    columns = get_columns(theme)
    conditions: list[Condition] = []
    switches = _dependency_switches(columns, args)
    for name in sorted(args):
        if name in reserved or name.endswith("__dependencias"):
            continue
        # The viewer writes a comma inside a value as `\\,` (its lists are separated by commas).
        values = [value.replace("\\,", ",") for value in args[name] if value != ""]
        column_name, _, suffix = name.partition("__")
        column = columns.get(column_name)
        if column is None or column["filtro"] == "ninguno" or suffix not in ("", "gte", "lte", "contiene", "no"):
            raise invalid(f"Parámetro no permitido: '{name[:60]}'.")
        if suffix in ("gte", "lte") and column["filtro"] != "rango":
            raise invalid(f"'{column_name}' no admite rangos.")
        if suffix == "no" and column["filtro"] != "lista":
            raise invalid(f"'{column_name}' no admite '__no'.")
        if (suffix == "contiene") != (column["filtro"] == "contiene"):
            raise invalid(f"Parámetro no permitido: '{name[:60]}'.")
        if not values:
            continue
        column_type = column["tipo"]
        origin = column.get("origen")
        child = (theme["clave"], origin["tabla"], origin["por"]) if origin else None
        bridge = origin.get("via") if origin else None
        via = (bridge["tabla"], bridge["por"], bridge["col"]) if bridge else None
        child_where = tuple(sorted(origin.get("condicion", {}).items())) if origin else ()
        spec = column.get("incluir_dependencias")
        dependencies = (
            (spec["tabla"], spec["por"], spec["col"])
            if spec and switches.get(column_name, spec["por_defecto"])
            else None
        )
        if suffix == "contiene":
            text = validate_search(values, column_name)
            conditions.append(
                Condition(column_name, "contains", column_type, (text,), child, via, child_where=child_where)
            )
            continue
        if len(values) > (1 if suffix in ("gte", "lte") else MAX_VALUES):
            raise invalid(f"Demasiados valores para '{name}'.")
        # `__null__` also works on the range columns (the records without a value, e.g. without year).
        with_null = (
            ("valores" in column or column["filtro"] == "rango") and NULL_CODE in values and suffix in ("", "no")
        )
        if with_null:
            values = [value for value in values if value != NULL_CODE]
        parsed = [validate_value(value, column_name, column_type) for value in values]
        if column_name == "doi":
            parsed = doi_variants(parsed)
        operator = suffix if suffix in ("gte", "lte") else ("has_any" if column_type == "lista" else "in")
        values_sorted = tuple(sorted(set(parsed)))
        conditions.append(
            Condition(
                column_name,
                operator,
                column_type,
                values_sorted,
                child,
                via,
                dependencies,
                suffix == "no",
                with_null,
                child_where,
            )
        )
    return conditions


def _dependency_switches(columns: Mapping[str, Any], args: Mapping[str, list[str]]) -> dict[str, bool]:
    """`<col>__dependencias=true|false` for the columns whose catalog entry has `incluir_dependencias`."""
    switches: dict[str, bool] = {}
    for name, values in args.items():
        column_name, _, suffix = name.partition("__")
        if suffix != "dependencias":
            continue
        column = columns.get(column_name)
        if column is None or "incluir_dependencias" not in column:
            raise invalid(f"Parámetro no permitido: '{name[:60]}'.")
        raw = [value for value in values if value != ""]
        if len(raw) > 1 or (raw and raw[0] not in ("true", "false")):
            raise invalid(f"'{name}' debe ser 'true' o 'false'.")
        if raw:
            switches[column_name] = raw[0] == "true"
    return switches


def validate_sort(theme: dict[str, Any], sort: str | None) -> list[SortKey]:
    """`sort` is a comma separated list of columns, `-` for descending. The key closes it, so pages are stable.

    The visitor may ask for a few columns, only those the catalog marks `ordenable` (measured: sorting by them is not
    slower than the default order); the default order of a theme can have more."""
    columns = get_row_columns(theme)
    keys: list[SortKey] = []
    for item in (sort or theme["orden_defecto"]).split(","):
        item = item.strip()
        name = item.removeprefix("-")
        column = columns.get(name)
        if column is None or column["tipo"] == "lista" or (sort and not column.get("ordenable")):
            raise invalid(f"Orden no permitido: '{item[:60]}'.")
        if name not in [key.column for key in keys]:
            keys.append(SortKey(name, item.startswith("-")))
    if sort and len([key for key in keys if key.column != theme["clave"]]) > MAX_SORT_KEYS:
        raise invalid(f"Se admiten como máximo {MAX_SORT_KEYS} columnas de orden.")
    if theme["clave"] not in [key.column for key in keys]:
        keys.append(SortKey(theme["clave"], False))
    return keys


def validate_fields(theme: dict[str, Any], fields: str | None) -> list[str]:
    """Columns of each row, without `title`. The key always goes first."""
    columns = get_row_columns(theme)
    aliases = get_aliases(theme)
    if fields:
        requested = [field.strip() for field in fields.split(",") if field.strip()]
        unknown = [
            field for field in requested if field not in columns and field not in aliases and field != TITLE_COLUMN
        ]
        if unknown:
            raise invalid(f"Columna no permitida: '{unknown[0][:60]}'.")
    else:
        requested = [name for name, column in columns.items() if column["visible"]]
    return list(dict.fromkeys([theme["clave"], *(field for field in requested if field != TITLE_COLUMN)]))


def validate_paging(page: str | None, size: str | None) -> tuple[int, int]:
    try:
        page_number = int(page or 1)
        page_size = int(size or PAGE_SIZES[0])
    except ValueError as exc:
        raise invalid("'page' y 'max' deben ser números enteros.") from exc
    if page_size not in PAGE_SIZES:
        raise invalid(f"'max' debe ser uno de: {', '.join(map(str, PAGE_SIZES))}.")
    if page_number < 1:
        raise invalid("'page' empieza en 1.")
    if (page_number - 1) * page_size > MAX_OFFSET:
        raise invalid(f"Solo se pueden recorrer {MAX_OFFSET} filas. Afina los filtros para ver las demás.")
    return page_number, page_size


def validate_facets(theme: dict[str, Any], by: str | None) -> list[dict[str, Any]]:
    """`by` is a column with counts, or a comma separated list of them."""
    columns = get_columns(theme)
    names = list(dict.fromkeys(name.strip() for name in (by or "").split(",") if name.strip()))
    if not names or len(names) > MAX_FACETS:
        raise invalid(f"'by' admite entre 1 y {MAX_FACETS} columnas con conteos.")
    if any(name not in columns or not columns[name]["facetas"] for name in names):
        raise invalid("'by' debe ser una columna con conteos.")
    return [columns[name] for name in names]


SEPARATORS = {"coma": ",", "punto_y_coma": ";"}


def validate_separator(raw: str | None) -> str:
    """`sep` of a CSV: comma (default) or semicolon, which Excel with Spanish regional settings splits into columns."""
    if raw is None or raw == "":
        return SEPARATORS["coma"]
    if raw not in SEPARATORS:
        raise invalid("'sep' debe ser 'coma' o 'punto_y_coma'.")
    return SEPARATORS[raw]


def validate_related_table(theme: dict[str, Any], table: str | None) -> dict[str, Any] | None:
    """The section of the detail that the visitor asks to download as a file of its own; None for the theme itself."""
    if table is None or table == "":
        return None
    section = next((item for item in theme["detalle"] if item["tabla"] == table and item.get("descargable")), None)
    if section is None:
        raise invalid("Esa tabla no se puede descargar.")
    return section


def validate_download_tables(theme: dict[str, Any], raw: str | None) -> list[str] | None:
    """The files of the page of downloads the visitor wants (`tablas=a,b`): the table of the theme or a downloadable table
    of its detail. None (not given or empty) is every file."""
    if raw is None or raw.strip() == "":
        return None
    names = [name.strip() for name in raw.split(",") if name.strip()]
    available = [theme["tabla"], *(item["tabla"] for item in theme["detalle"] if item.get("descargable"))]
    if len(names) > len(available):
        raise invalid("Hay demasiadas tablas en 'tablas'.")
    unknown = [name for name in names if name not in available]
    if unknown:
        raise invalid(f"Tabla no disponible para descargar: '{unknown[0][:60]}'.")
    return [name for name in available if name in names]  # in the order of the catalog, without repeats


def validate_id(record_id: str | None) -> str:
    if not record_id or len(record_id) > MAX_VALUE_LENGTH or "\x00" in record_id:
        raise invalid("Falta el parámetro 'id' o no es válido.")
    return record_id


MAX_SUGGESTED_IDS = 100


def validate_suggestion(theme_id: str, args: Mapping[str, list[str]]) -> tuple[dict[str, Any], dict[str, Any], dict]:
    """Query of `sugerir`: the theme and the selector that points at it, and what to look for: `ids` (up to 100), or `q`
    with the filters of the variant `variante` of the selector (and any other filter of the theme)."""
    theme = validate_theme(theme_id)
    selector = get_selector(theme_id)
    if selector is None:
        raise invalid("Ese tema no ofrece sugerencias.")
    single: dict[str, str | None] = {}
    for name in ("q", "variante", "ids"):
        values = args.get(name) or []
        if len(values) > 1:
            raise invalid(f"'{name}' no se puede repetir.")
        single[name] = values[0] if values else None
    if single["ids"]:
        ids = list(dict.fromkeys(item.strip() for item in single["ids"].split(",") if item.strip()))
        if (
            not ids
            or len(ids) > MAX_SUGGESTED_IDS
            or any(len(item) > MAX_VALUE_LENGTH or "\x00" in item for item in ids)
        ):
            raise invalid(f"'ids' admite entre 1 y {MAX_SUGGESTED_IDS} IDs.")
        return theme, selector, {"ids": ids, "conditions": []}
    if single["q"] is None:
        raise invalid("Falta el parámetro 'q' (o 'ids').")
    text = validate_search([single["q"]], selector["texto"])
    variants = selector.get("variantes", [])
    filters: dict[str, list[str]] = {name: list(values) for name, values in args.items()}
    raw_variant = single["variante"]
    if raw_variant:
        if not INTEGER_RE.match(raw_variant) or not 0 <= int(raw_variant) < len(variants):
            raise invalid("'variante' no es válida.")
        variant = variants[int(raw_variant)]
        for column, values in variant.get("filtros", {}).items():
            filters.setdefault(column, []).extend(values)
        for column, values in variant.get("filtros_no", {}).items():
            filters.setdefault(f"{column}__no", []).extend(values)
    filters[selector["texto"] + "__contiene"] = [text]
    conditions = validate_filters(theme, filters, {"q", "variante", "ids"})
    return theme, selector, {"ids": None, "conditions": conditions}
