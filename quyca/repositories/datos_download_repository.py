"""One query that writes the whole CSV of a large download in ClickHouse. The cells come out as the CSV built by quyca
writes them (title, long numbers in names, lists, formulas). Names come from the catalog; values are bound parameters.
"""

from typing import Any, Mapping, Sequence

from urllib3 import HTTPResponse

from quyca.clients import kahi_clickhouse
from quyca.constants.datos_catalog import (
    NULL_CODE,
    PERSON_NAME_COLUMNS,
    PERSON_NAME_SECTION_COLUMNS,
    ROOT_EXCLUDED_TYPES,
)
from quyca.parsers.datos_parser import CSV_FORMULA_STARTS, CSV_LIST_SEPARATOR
from quyca.repositories.datos_repository import build_root_sql, build_source_filter, build_where
from quyca.validators.datos_validator import Condition, SortKey

# The patterns of datos_parser, for RE2: it has no lookarounds, so the neighbours of a number are captured and kept.
# They travel as parameters because their braces would look like parameters in the text of the query.
NUMBER_PATTERNS = {
    "long_number": r"(^|\P{Nd})(?:\p{Nd}{1,3}(?:[.,]\p{Nd}{3}){2,3}|\p{Nd}{6,})($|\P{Nd})",
    "keep_sides": r"\1\2",
    "empty_brackets": r"\([\s\p{Z}]*\)|\[[\s\p{Z}]*\]",
    "spaces": r"[\s\p{Z}\x0B\x1C-\x1F\x{85}]+",
    # A line break inside a cell splits the row in the classic import of a spreadsheet: it becomes one space.
    "line_breaks": r"[\r\n]+",
}
STREAM_SETTINGS = {
    "enable_http_compression": 1,
    # Without progress headers, an error before the first part still has its own HTTP status.
    "send_progress_in_http_headers": 0,
    "format_csv_null_representation": "",
    "output_format_csv_crlf_end_of_line": 1,
}


def _text(expression: str) -> str:
    return "'" + expression.replace("\\", "\\\\").replace("'", "\\'").replace("\t", "\\t").replace("\r", "\\r") + "'"


def strip_long_numbers_sql(column: str) -> str:
    # Twice: two numbers may share the character between them.
    once = f"replaceRegexpAll({column}, {{long_number:String}}, {{keep_sides:String}})"
    twice = f"replaceRegexpAll({once}, {{long_number:String}}, {{keep_sides:String}})"
    tidy = f"replaceRegexpAll(replaceRegexpAll({twice}, {{empty_brackets:String}}, ''), {{spaces:String}}, ' ')"
    return f"if(match({column}, {{long_number:String}}), trimBoth({tidy}), {column})"


def protect_formula_sql(column: str) -> str:
    starts = ", ".join(_text(item) for item in CSV_FORMULA_STARTS)
    return f"if(substring({column}, 1, 1) IN ({starts}), concat('\\'', {column}), {column})"


def line_breaks_sql(expression: str) -> str:
    return f"replaceRegexpAll({expression}, {{line_breaks:String}}, ' ')"


def cell_sql(column: str, kind: str, is_person_name: bool) -> str:
    if kind == "lista":
        joined = f"arrayStringConcat(arrayMap(x -> toString(x), {column}), {_text(CSV_LIST_SEPARATOR)})"
        return protect_formula_sql(line_breaks_sql(joined))
    if kind == "decimal":
        whole = f"if({column} = trunc({column}), concat(toString({column}), '.0'), toString({column}))"
        return f"if(isFinite({column}), {whole}, NULL)"
    if kind in ("entero", "fecha", "booleano"):
        return column
    return protect_formula_sql(line_breaks_sql(strip_long_numbers_sql(column) if is_person_name else column))


def label_sql(column: str, names: Mapping[str, str]) -> str:
    """The label of each code of `valores`; an empty value takes the label of `__null__` and a code without label stays."""
    codes = ", ".join(_text(code) for code in names)
    texts = ", ".join(_text(text) for text in names.values())
    return (
        f"transform(ifNull(toString({column}), {_text(NULL_CODE)}), [{codes}], [{texts}], "
        f"ifNull(toString({column}), ''))"
    )


def build_sql(
    table: str,
    key: str,
    fields: Sequence[tuple[str, str, bool]],
    title: tuple[str, str, str] | tuple[str, bool],
    conditions: Sequence[Condition],
    sort: Sequence[SortKey],
    enrichments: Mapping[str, Mapping[str, Any]] | None = None,
    labels: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """`fields` are (column, type, is a person name). `title` is (column, is a person name) when it is a column of the
    table, or (child table, column of the child that points to the key, column) when it comes from a child.
    `enrichments` are the fields that come from another table (rule `institucion_raiz`), by name."""
    enrichments = enrichments or {}
    labels = labels or {}
    where, parameters = build_where(conditions)
    inner = [
        (
            f"e{index}.value AS c{index}"
            if name in enrichments
            else (
                f"{label_sql(f't.`{name}`', labels[name])} AS c{index}" if name in labels else f"t.`{name}` AS c{index}"
            )
        )
        for index, (name, _, _) in enumerate(fields)
    ]
    inner += [f"t.`{item.column}` AS s{index}" for index, item in enumerate(sort)]
    read = dict.fromkeys(
        [key, *(name for name, _, _ in fields if name not in enrichments), *(item.column for item in sort)]
    )
    join = ""
    for index, (name, _, _) in enumerate(fields):
        if name in enrichments:
            restriction = f" AND r.`{enrichments[name]['por']}` IN (SELECT `{key}` FROM `{table}`{where})"
            join += f" LEFT JOIN ({build_root_sql(table, key, enrichments[name], restriction)}) AS e{index} ON e{index}.id = t.`{key}`"
    parameters["root_excluded"] = list(ROOT_EXCLUDED_TYPES)
    if len(title) == 2:
        column, title_is_name = title  # type: ignore[misc]
        read[column] = None
        inner.append(f"t.`{column}` AS title_value")
    else:
        child, by, column = title  # type: ignore[misc]
        title_is_name = False
        inner.append("h.value AS title_value")
        join += (
            f" LEFT JOIN (SELECT `{by}` AS id, "
            f"argMin(`{column}`, (multiIf(lang = 'es', 0, lang = 'en', 1, 2), source, `{column}`)) AS value "
            f"FROM `{child}` WHERE `{by}` IN (SELECT `{key}` FROM `{table}`{where}) AND `{column}` != '' "
            f"GROUP BY id) AS h ON h.id = t.`{key}`"
        )
    cells = [f"{cell_sql(f'c{index}', kind, name_)} AS `{name}`" for index, (name, kind, name_) in enumerate(fields)]
    cells.insert(1, f"{cell_sql('title_value', 'texto', bool(title_is_name))} AS `title`")
    order = ", ".join(f"s{index} {'DESC' if item.descending else 'ASC'} NULLS LAST" for index, item in enumerate(sort))
    columns = ", ".join(f"`{name}`" for name in read)
    sql = (
        f"SELECT {', '.join(cells)} FROM (SELECT {', '.join(inner)} "
        f"FROM (SELECT {columns} FROM `{table}`{where}) AS t{join}) ORDER BY {order}"
    )
    return sql, {**parameters, **NUMBER_PATTERNS}


def related_columns(section: Mapping[str, Any]) -> list[tuple[str, str, str, bool, bool]]:
    """Columns of the file of a related table, in order: (name, type, table it comes from, is a person name, is linked).

    The key of the parent comes first; then the columns of the section; then those of the linked table (`enlazar`)."""
    columns: list[tuple[str, str, str, bool, bool]] = [(section["por"], "id", section["tabla"], False, False)]
    for column in section["columnas"]:
        columns.append(
            (column["col"], column["tipo"], section["tabla"], _is_person_name(section["tabla"], column["col"]), False)
        )
    for column in (section.get("enlazar") or {}).get("columnas", []):
        columns.append((column["col"], column["tipo"], section["enlazar"]["tabla"], False, True))
    unique: dict[str, tuple[str, str, str, bool, bool]] = {}
    for item in columns:
        unique.setdefault(item[0], item)
    return list(unique.values())


def _is_person_name(table: str, column: str) -> bool:
    return column in PERSON_NAME_COLUMNS or (table, column) in PERSON_NAME_SECTION_COLUMNS


def build_related_sql(
    section: Mapping[str, Any],
    table: str,
    key: str,
    conditions: Sequence[Condition],
    sample: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """The rows of a child table whose parents meet the filters of the theme, written as CSV cells.

    Same rules as the rest of the viewer: only the sources the catalog allows, no long numbers in names, nothing a
    spreadsheet would run as a formula. With `sample`, that many rows spread over the whole selection."""
    where, parameters = build_where(conditions)
    allowed, source_parameters = build_source_filter(
        section.get("fuentes_permitidas"), section.get("fuentes_excluidas"), section.get("patrones_permitidos"), "c."
    )
    columns = related_columns(section)
    link = section.get("enlazar")
    inner, cells = [], []
    for index, (name, kind, source_table, is_name, linked) in enumerate(columns):
        if linked:
            inner.append(f"l.`{name}` AS c{index}")
        else:
            inner.append(f"c.`{name}` AS c{index}")
        cells.append(f"{cell_sql(f'c{index}', kind, is_name)} AS `{name}`")
    join = ""
    if link:
        join = f" LEFT JOIN `{link['tabla']}` AS l ON l.`{link.get('por_destino', link['por'])}` = c.`{link['por']}`"
    names = [name for name, *_ in columns]
    order = "c0"
    if "position" in names:
        order += f", c{names.index('position')}"
    if sample:
        order = "cityHash64(c0, " + ", ".join(f"c{index}" for index in range(1, min(len(columns), 3))) + ")"
    sql = (
        f"SELECT {', '.join(cells)} FROM (SELECT {', '.join(inner)} FROM `{section['tabla']}` AS c{join} "
        f"WHERE c.`{section['por']}` IN (SELECT `{key}` FROM `{table}`{where}){allowed}) ORDER BY {order}"
    )
    if sample:
        sql += " LIMIT {sample_rows:UInt32}"
        parameters["sample_rows"] = sample
    return sql, {**parameters, **source_parameters, **NUMBER_PATTERNS}


def open_stream(sql: str, parameters: dict[str, Any], visitor: str, delimiter: str = ",") -> HTTPResponse:
    """The CSV as ClickHouse sends it, always gzip: the service decides what the visitor gets (it adds the BOM)."""
    return kahi_clickhouse.get_download_client().raw_stream(  # type: ignore[return-value]
        sql,
        parameters=parameters,
        settings={**STREAM_SETTINGS, "format_csv_delimiter": delimiter},
        fmt="CSVWithNames",
        transport_settings={"X-ClickHouse-Quota": visitor, "Accept-Encoding": "gzip"},
    )
