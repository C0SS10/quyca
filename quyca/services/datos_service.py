"""Table viewer: composes the answers and caches them by load, so a new load invalidates everything by itself."""

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, Callable, Hashable, Mapping, TypeVar

from urllib.parse import quote, urlencode

from sentry_sdk import capture_exception

from quyca.config import settings
from quyca.constants.datos_catalog import (
    ABSTRACT_COLUMN,
    ABSTRACT_SOURCE_COLUMN,
    PERSON_NAME_SECTION_COLUMNS,
    TITLE_COLUMN,
    NULL_CODE,
    get_aliases,
    get_catalog,
    get_columns,
    get_row_columns,
)
from quyca.exceptions import DatosException
from quyca.files import datos_scripts, tabular_writer_exporter
from quyca.parsers import datos_parser
from quyca.repositories import datos_download_repository, datos_repository
from quyca.security import datos_rate_limiter
from quyca.services import datos_download_service
from quyca.validators import datos_validator

VERSION_TTL_S = 300
CACHE_ENTRIES = 512
MAX_GROUPS = 1_000
ESTIMATE_SAMPLE_ROWS = 200
# max_result_rows of the ClickHouse user of the viewer: a longer file is cut halfway (the download fails after seconds).
# Only the user of the large downloads, if the deployment has one, may have more.
QUYCA_USER_MAX_ROWS = 1_000_000
CSV_RESERVED = {"sort", "fields", "sep", "tabla"}
# Column that splits the files of a theme into parts by year (the period of the record). The other themes have none.
YEAR_COLUMNS = {"productos": "year_published", "proyectos": "year_init", "patentes": "year_filed"}
DOWNLOADS_RESERVED = {"sort", "fields"}
# Columns that point at another theme, to tell how the files relate.
KEY_TARGETS = {
    "person_id": ("personas", "person_id"),
    "affiliation_id": ("afiliaciones", "affiliation_id"),
    "group_id": ("afiliaciones", "affiliation_id"),
    "topic_id": ("topicos", "topic_id"),
    "primary_topic_id": ("topicos", "topic_id"),
    "source_id": ("fuentes", "source_id"),
}
LIMIT_MESSAGE = "Hiciste demasiadas consultas. Espera un momento."

# Independent queries of one answer (detail sections, counts, CSV parts) run together. Few at a time: the user of the
# viewer has a small number of simultaneous queries for all the visitors.
PARALLEL_QUERIES = 4

T = TypeVar("T")

_pool = ThreadPoolExecutor(max_workers=PARALLEL_QUERIES, thread_name_prefix="datos")

_lock = threading.Lock()
_cache: "OrderedDict[Hashable, Any]" = OrderedDict()
_version: tuple[float, dict[str, Any]] | None = None


def clear_cache() -> None:
    global _version
    with _lock:
        _cache.clear()
        _version = None


class Charge:
    """Counts one request against the limit of the visitor, the first time it needs ClickHouse."""

    def __init__(self, visitor: str, suggest: bool = False) -> None:
        self.visitor = visitor
        self.suggest = suggest
        self.done = False

    def __call__(self) -> None:
        if self.done:
            return
        self.done = True
        try:
            retry_after = datos_rate_limiter.get_retry_after(self.visitor, suggest=self.suggest)
        except Exception as error:  # the limiter must not take the viewer down
            capture_exception(error)
            return
        if retry_after:
            raise DatosException(LIMIT_MESSAGE, "limite", 429, retry_after=retry_after)


def _is_cached(key: Hashable) -> bool:
    with _lock:
        return key in _cache


def _cached(key: Hashable, build: Callable[[], T], charge: Charge) -> T:
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    charge()
    value = build()
    with _lock:
        _cache[key] = value
        while len(_cache) > CACHE_ENTRIES:
            _cache.popitem(last=False)
    return value


def parse_version(row: dict[str, Any] | None) -> dict[str, Any]:
    """The field names of the contract. `data_cutoff` may be missing in a load."""
    if not row:
        raise DatosException("Todavía no hay datos cargados.", "servidor", 503)
    cutoff = datos_parser.parse_value(row["data_cutoff"])
    return {
        "load_id": row["load_id"],
        "fecha_corte": cutoff[:10] if cutoff else None,
        "fecha_publicacion": datos_parser.parse_value(row["published_at"]),
    }


def get_version(visitor: str) -> dict[str, Any]:
    global _version
    with _lock:
        if _version and time.monotonic() - _version[0] < VERSION_TTL_S:
            return _version[1]
    version = parse_version(datos_repository.get_load_info(visitor))
    with _lock:
        _version = (time.monotonic(), version)
    return version


SUGGESTIONS = 20
DETAIL_ROWS = 500  # rows of each table of the detail when the catalog does not say `max_filas`


def get_suggestions(theme_id: str, args: Mapping[str, list[str]], visitor: str) -> dict[str, Any]:
    """The options of a selector as the visitor types (or the names of IDs already chosen): one query, no count."""
    theme, selector, query = datos_validator.validate_suggestion(theme_id, args)
    aliases = get_aliases(theme)
    shown = list(dict.fromkeys([selector["texto"], *selector["mostrar"]]))
    sort = datos_validator.validate_sort(theme, selector["orden"])
    ids, conditions = query["ids"], query["conditions"]
    variants = selector.get("variantes", [])
    columns = get_columns(theme)
    # With ids, each row says which variant it belongs to, from the values it has in the child tables of the filters.
    used = {name for variant in variants for part in ("filtros", "filtros_no") for name in variant.get(part, {})}
    memberships = (
        {
            name: (columns[name]["origen"]["tabla"], columns[name]["origen"]["por"], name)
            for name in used
            if "origen" in columns.get(name, {})
        }
        if ids is not None
        else {}
    )
    load_id = get_version(visitor)["load_id"]
    charge = Charge(visitor, suggest=True)

    def build() -> dict[str, Any]:
        rows = datos_repository.get_suggestions(
            theme["tabla"],
            theme["clave"],
            shown,
            sort,
            conditions,
            ids,
            {name: aliases[name] for name in shown if name in aliases},
            len(ids) if ids is not None else SUGGESTIONS,
            visitor,
            memberships,
        )
        data = []
        for row in rows:
            parsed = datos_parser.parse_row(row)
            item = {
                "id": parsed[theme["clave"]],
                "etiqueta": parsed.get(selector["texto"]),
                **{c: parsed.get(c) for c in shown},
            }
            if ids is not None and variants:
                item["variante"] = _variant_of(variants, {n: row.get("__var_" + n) or [] for n in memberships})
            data.append(item)
        return {"data": data}

    key = ("suggest", load_id, theme_id, tuple(ids) if ids is not None else None, tuple(conditions))
    return _cached(key, build, charge)


def _variant_of(variants: list[dict[str, Any]], values: Mapping[str, list[Any]]) -> int | None:
    """Index of the first variant of a selector that the row belongs to (`filtros` all met, `filtros_no` none)."""
    for index, variant in enumerate(variants):
        has = all(set(values.get(n, [])) & set(wanted) for n, wanted in variant.get("filtros", {}).items())
        hasnt = all(not set(values.get(n, [])) & set(banned) for n, banned in variant.get("filtros_no", {}).items())
        if has and hasnt:
            return index
    return None


def get_viewer_catalog() -> dict[str, Any]:
    return get_catalog()


def _single(args: Mapping[str, list[str]], name: str) -> str | None:
    values = args.get(name) or []
    if len(values) > 1:
        raise datos_validator.invalid(f"'{name}' no se puede repetir.")
    return values[0] if values else None


def _get_count(theme: dict, conditions: list, load_id: str, visitor: str, charge: Charge) -> int:
    key = ("count", load_id, theme["id"], tuple(conditions))
    return _cached(key, lambda: datos_repository.get_count(theme["tabla"], conditions, visitor), charge)


def _get_titles(theme: dict, ids: list[str], visitor: str) -> dict[str, str] | None:
    """Titles that come from a child table; None when the title is a column of the theme."""
    if theme["titulo"]["de"] != "enriquecer":
        return None
    source = next(item for item in theme["enriquecer"] if item["col"] == theme["titulo"]["col"])
    return datos_repository.get_titles(source["tabla"], source["por"], source["col"], ids, visitor)


def _title_columns(theme: dict) -> list[str]:
    """Column of the theme to read for the title, if it has it."""
    return [theme["titulo"]["col"]] if theme["titulo"]["de"] == "raiz" else []


def _build_rows(theme: dict, fields: list[str], ids: list[str], visitor: str) -> list[dict[str, Any]]:
    aliases = get_aliases(theme)
    columns = list(dict.fromkeys([*(name for name in fields if name not in aliases), *_title_columns(theme)]))
    # The enrichments go in parallel with the rows (each query is a round trip to ClickHouse). The threads of `_pool`
    # keep their client.
    wanted = [name for name in fields if name in aliases]
    load = {
        name: partial(datos_repository.get_roots, theme["tabla"], theme["clave"], aliases[name], ids, visitor)
        for name in wanted
    }
    pending = {name: _pool.submit(call) for name, call in load.items()}
    rows = datos_repository.get_rows_by_ids(theme["tabla"], theme["clave"], columns, ids, visitor)
    titles = _get_titles(theme, ids, visitor)
    enriched = {name: pending[name].result() for name in wanted}
    result = []
    for row in rows:
        parsed = datos_parser.parse_row(row)
        title = parsed.get(theme["titulo"]["col"]) if titles is None else titles.get(row[theme["clave"]])
        extra = {name: values.get(row[theme["clave"]]) for name, values in enriched.items()}
        result.append({TITLE_COLUMN: title, **{name: parsed[name] for name in fields if name in parsed}, **extra})
    return result


def get_rows(theme_id: str, args: Mapping[str, list[str]], visitor: str) -> dict[str, Any]:
    theme = datos_validator.validate_theme(theme_id)
    page, size = datos_validator.validate_paging(_single(args, "page"), _single(args, "max"))
    sort = datos_validator.validate_sort(theme, _single(args, "sort"))
    fields = datos_validator.validate_fields(theme, _single(args, "fields"))
    conditions = datos_validator.validate_filters(theme, args, {"page", "max", "sort", "fields"})
    load_id = get_version(visitor)["load_id"]
    charge = Charge(visitor)

    def build() -> dict[str, Any]:
        total = _get_count(theme, conditions, load_id, visitor, charge)
        ids = datos_repository.get_ids(
            theme["tabla"], theme["clave"], conditions, sort, size, (page - 1) * size, visitor
        )
        return {
            "data": _build_rows(theme, fields, ids, visitor),
            "meta": {"count": total, "page": page, "max": size, "load_id": load_id},
        }

    key = ("rows", load_id, theme_id, page, size, tuple(sort), tuple(fields), tuple(conditions))
    return _cached(key, build, charge)


def _get_facet(theme: dict, column: dict, conditions: list, visitor: str) -> dict[str, Any]:
    origin = column.get("origen")
    if origin:
        groups = datos_repository.get_child_groups(
            theme["tabla"],
            theme["clave"],
            origin["tabla"],
            origin["por"],
            column["col"],
            conditions,
            MAX_GROUPS + 1,
            visitor,
            origin.get("condicion"),
        )
    else:
        groups = datos_repository.get_groups(
            theme["tabla"], column["col"], column["tipo"] == "lista", conditions, MAX_GROUPS + 1, visitor
        )
    return {
        "groups": [datos_parser.parse_row(group) for group in groups[:MAX_GROUPS]],
        "truncado": len(groups) > MAX_GROUPS,
    }


def get_counts(theme_id: str, args: Mapping[str, list[str]], visitor: str) -> dict[str, Any]:
    """One column answers {by, groups, truncado}; several answer {facetas: {column: {groups, truncado}}}.

    The counts of a column apply every filter but its own, so the other values stay available to choose."""
    theme = datos_validator.validate_theme(theme_id)
    columns = datos_validator.validate_facets(theme, _single(args, "by"))
    conditions = datos_validator.validate_filters(theme, args, {"by"})
    load_id = get_version(visitor)["load_id"]
    charge = Charge(visitor)
    others = [[item for item in conditions if item.column != column["col"]] for column in columns]
    keys = [("counts", load_id, theme_id, column["col"], tuple(applied)) for column, applied in zip(columns, others)]
    if not all(_is_cached(key) for key in keys):
        charge()  # here, so the threads below find it done
    results = _pool.map(
        lambda key, column, applied: _cached(key, partial(_get_facet, theme, column, applied, visitor), charge),
        keys,
        columns,
        others,
    )
    facets = {column["col"]: facet for column, facet in zip(columns, results)}
    if "," in (_single(args, "by") or ""):
        return {"facetas": facets}
    return {"by": columns[0]["col"], **facets[columns[0]["col"]]}


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.0f}".replace(".", ",")


def _theme_size(
    theme: dict, fields: list[str], conditions: list, total: int, load_id: str, visitor: str, charge: Charge
) -> int:
    """Bytes of the CSV of the theme without compression, from the average of a sample of its rows."""

    def build() -> int:
        ids = datos_repository.get_sample_ids(theme["tabla"], theme["clave"], conditions, ESTIMATE_SAMPLE_ROWS, visitor)
        columns = [fields[0], TITLE_COLUMN, *fields[1:]]
        rows = [
            {name: datos_parser.parse_csv_value(row.get(name)) for name in columns}
            for row in _build_rows(theme, fields, ids, visitor)
        ]
        header, *lines = [len(part.encode()) for part in tabular_writer_exporter.write_csv(rows, columns)]
        return header + (round(sum(lines) / len(lines) * total) if lines else 0)

    return _cached(("estimate", load_id, theme["id"], tuple(fields), tuple(conditions)), build, charge)


def _related_total(theme: dict, section: dict, conditions: list, load_id: str, visitor: str, charge: Charge) -> int:
    key = ("count_related", load_id, theme["id"], section["tabla"], tuple(conditions))
    return _cached(
        key,
        lambda: datos_repository.get_related_count(section, theme["tabla"], theme["clave"], conditions, visitor),
        charge,
    )


def _related_size(
    theme: dict, section: dict, conditions: list, total: int, load_id: str, visitor: str, charge: Charge
) -> int:
    """Bytes of the CSV of a related table without compression, from a sample of rows spread over the selection."""

    def build() -> int:
        sql, parameters = datos_download_repository.build_related_sql(
            section, theme["tabla"], theme["clave"], conditions, sample=ESTIMATE_SAMPLE_ROWS
        )
        names = [name for name, *_ in datos_download_repository.related_columns(section)]
        rows = [
            {name: datos_parser.parse_csv_value(row.get(name)) for name in names}
            for row in datos_repository.get_rows_raw(sql, parameters, visitor)
        ]
        header, *lines = [len(part.encode()) for part in tabular_writer_exporter.write_csv(rows, names)]
        return header + (round(sum(lines) / len(lines) * total) if lines else 0)

    return _cached(("estimate_related", load_id, theme["id"], section["tabla"], tuple(conditions)), build, charge)


def _thousands(number: int) -> str:
    return f"{number:,}".replace(",", ".")


def _too_many_rows(total: int, max_rows: int) -> DatosException:
    return DatosException(
        f"El resultado tiene {_thousands(total)} filas y el máximo por descarga es {_thousands(max_rows)}. "
        f"Usa filtros, por ejemplo por año, y descarga varios archivos (cada uno de hasta {_thousands(max_rows)} filas).",
        "validacion",
        400,
        extra={"total": total, "max": max_rows, "max_bytes": settings.DATOS_CSV_MAX_BYTES},
    )


def _too_heavy(total: int, max_rows: int, size: int) -> DatosException:
    return DatosException(
        f"La descarga pesaría unos {_megabytes(size)} MB y el máximo es {_megabytes(settings.DATOS_CSV_MAX_BYTES)} MB. "
        "Usa filtros, por ejemplo por año, pide menos columnas y descarga varios archivos.",
        "validacion",
        400,
        extra={"total": total, "max": max_rows, "bytes_estimados": size, "max_bytes": settings.DATOS_CSV_MAX_BYTES},
    )


def get_csv(
    theme_id: str, args: Mapping[str, list[str]], visitor: str, compressed: bool = True
) -> tuple[datos_download_service.Download, str]:
    """CSV by parts and its file name. Everything that can fail with a status happens before the first part.

    ClickHouse writes the file, whatever its size, and the parts are bytes, gzip unless the visitor does not accept it.
    Only the downloads above DATOS_CSV_GRANDE_DESDE rows take a slot. Every file starts with the BOM and uses `sep` (comma or semicolon). With `tabla`, the file is the
    related table (a section of the detail marked `descargable`) of the rows that meet the filters of the theme."""
    theme = datos_validator.validate_theme(theme_id)
    section = datos_validator.validate_related_table(theme, _single(args, "tabla"))
    delimiter = datos_validator.validate_separator(_single(args, "sep"))
    sort = datos_validator.validate_sort(theme, _single(args, "sort"))
    fields = datos_validator.validate_fields(theme, _single(args, "fields"))
    conditions = datos_validator.validate_filters(theme, args, CSV_RESERVED)
    version = get_version(visitor)
    load_id = version["load_id"]
    charge = Charge(visitor)
    filename = build_csv_filename(theme_id, args, version)
    if section:
        total = _related_total(theme, section, conditions, load_id, visitor, charge)
        max_rows = _max_rows(related=True)
        if total > max_rows:
            raise _too_many_rows(total, max_rows)
        large = total > settings.DATOS_CSV_GRANDE_DESDE
        if large:
            size = _related_size(theme, section, conditions, total, load_id, visitor, charge)
            if size > settings.DATOS_CSV_MAX_BYTES:
                raise _too_heavy(total, max_rows, size)
        charge()  # the file itself is never cached
        download = datos_download_service.start_related(
            theme, section, conditions, args, total, visitor, compressed, delimiter, use_slot=large
        )
        return download, build_csv_filename(theme_id, args, version, section["tabla"])
    total = _get_count(theme, conditions, load_id, visitor, charge)
    max_rows = _max_rows(related=False)
    if total > max_rows:
        raise _too_many_rows(total, max_rows)
    large = total > settings.DATOS_CSV_GRANDE_DESDE
    if large:
        size = _theme_size(theme, fields, conditions, total, load_id, visitor, charge)
        if size > settings.DATOS_CSV_MAX_BYTES:
            raise _too_heavy(total, max_rows, size)
    charge()  # the file itself is never cached
    download = datos_download_service.start(
        theme, fields, conditions, sort, args, total, visitor, compressed, delimiter, use_slot=large
    )
    return download, filename


def get_csv_estimate(theme_id: str, args: Mapping[str, list[str]], visitor: str) -> dict[str, Any]:
    """Rows of a download and its size without compression, from the average of a sample of its rows."""
    theme = datos_validator.validate_theme(theme_id)
    section = datos_validator.validate_related_table(theme, _single(args, "tabla"))
    datos_validator.validate_separator(_single(args, "sep"))
    fields = datos_validator.validate_fields(theme, _single(args, "fields"))
    conditions = datos_validator.validate_filters(theme, args, CSV_RESERVED)
    load_id = get_version(visitor)["load_id"]
    charge = Charge(visitor)
    if section:
        total = _related_total(theme, section, conditions, load_id, visitor, charge)
        size = _related_size(theme, section, conditions, total, load_id, visitor, charge)
        max_rows = _max_rows(related=True)
    else:
        total = _get_count(theme, conditions, load_id, visitor, charge)
        size = _theme_size(theme, fields, conditions, total, load_id, visitor, charge)
        max_rows = _max_rows(related=False)
    return {
        "total": total,
        "max": max_rows,
        "grande": total > settings.DATOS_CSV_GRANDE_DESDE,
        "bytes_estimados": size,
        "max_bytes": settings.DATOS_CSV_MAX_BYTES,
    }


def _max_rows(related: bool) -> int:
    """Rows of a download: the configured limit, never above what the ClickHouse user can return."""
    configured = settings.DATOS_CSV_MAX_ROWS_HIJAS if related else settings.DATOS_CSV_MAX_ROWS
    return configured if settings.KAHI_CH_DESCARGAS_USER else min(configured, QUYCA_USER_MAX_ROWS)


def build_csv_filename(theme_id: str, args: Mapping[str, list[str]], version: dict[str, Any], table: str = "") -> str:
    filters = "_".join(
        f"{name}-{'-'.join(values)}" for name, values in sorted(args.items()) if name not in CSV_RESERVED
    )
    safe = "".join(char if char.isascii() and (char.isalnum() or char in "_-") else "-" for char in filters)
    name = f"{theme_id}_{table}" if table else theme_id
    return f"impactu_{name}_{safe[:80] or 'todos'}_{version['fecha_corte'] or version['load_id']}.csv"


def _section_order(section: dict[str, Any]) -> str:
    names = [column["col"] for column in section["columnas"]]
    if "orden" in section:
        direction = "DESC NULLS LAST" if section["orden"].startswith("-") else "ASC NULLS LAST"
        return f"`{section['orden'].removeprefix('-')}` {direction}"
    if "is_primary" in names:
        return "`is_primary` DESC, `score` DESC NULLS LAST, `topic_id`"
    return ", ".join(f"`{name}`" for name in names if name != ABSTRACT_COLUMN)


def _link_rows(link: dict[str, Any], rows: list[dict[str, Any]], visitor: str) -> None:
    """Adds to each row the columns of the linked table, whose key may have another name (`por_destino`)."""
    target = link.get("por_destino", link["por"])
    names = [column["col"] for column in link["columnas"]]
    ids = sorted({row[link["por"]] for row in rows if row[link["por"]]})
    linked = datos_repository.get_rows_by_ids(link["tabla"], target, names, ids, visitor)
    by_key = {row[target]: row for row in linked}
    for row in rows:
        match = by_key.get(row[link["por"]], {})
        row.update({name: match.get(name) for name in names})


def _get_section(section: dict[str, Any], record_id: str, visitor: str) -> tuple[list[dict[str, Any]], int | None]:
    """Rows of one detail section (at most `max_filas`, or DETAIL_ROWS by default) and, when the section is cut, the
    total of rows it has."""
    names = [column["col"] for column in section["columnas"]]
    selected = [ABSTRACT_SOURCE_COLUMN if name == ABSTRACT_COLUMN else name for name in names]
    limit = min(section.get("max_filas", DETAIL_ROWS), datos_repository.MAX_DETAIL_ROWS - 1)
    filters = {
        "sources": section.get("fuentes_permitidas"),
        "excluded": section.get("fuentes_excluidas"),
        "patterns": section.get("patrones_permitidos"),
    }
    rows = datos_repository.get_section(
        section["tabla"],
        section["por"],
        selected,
        record_id,
        _section_order(section),
        visitor,
        limit=limit + 1,
        **filters,
    )
    total = None
    if len(rows) > limit:  # one more than the limit came: the section is cut
        rows = rows[:limit]
        total = datos_repository.get_section_count(section["tabla"], section["por"], record_id, visitor, **filters)
    parsed = [datos_parser.parse_row(row) for row in rows]
    for name in names:
        if (section["tabla"], name) in PERSON_NAME_SECTION_COLUMNS:
            for row in parsed:
                row[name] = datos_parser.strip_long_numbers(row[name])
    if ABSTRACT_COLUMN in names:
        for row in parsed:
            row[ABSTRACT_COLUMN] = datos_parser.parse_abstract(row.pop(ABSTRACT_SOURCE_COLUMN, None))
        parsed = [row for row in parsed if row[ABSTRACT_COLUMN]]
    if "enlazar" in section and parsed:
        _link_rows(section["enlazar"], parsed, visitor)
    return parsed, total


def get_detail(theme_id: str, args: Mapping[str, list[str]], visitor: str) -> dict[str, Any]:
    theme = datos_validator.validate_theme(theme_id)
    if unknown := set(args) - {"id"}:
        raise datos_validator.invalid(f"Parámetro no permitido: '{sorted(unknown)[0][:60]}'.")
    record_id = datos_validator.validate_id(_single(args, "id"))
    load_id = get_version(visitor)["load_id"]

    def build() -> dict[str, Any]:
        rows = _build_rows(theme, list(get_row_columns(theme)), [record_id], visitor)
        if not rows:
            raise DatosException("No hay un registro con ese id.", "validacion", 404)
        sections = list(_pool.map(partial(_get_section, record_id=record_id, visitor=visitor), theme["detalle"]))
        cut = {
            section["tabla"]: {"total": total, "mostradas": len(found)}
            for section, (found, total) in zip(theme["detalle"], sections)
            if total is not None
        }
        body: dict[str, Any] = {
            "data": rows[0],
            "detalle": {section["tabla"]: found for section, (found, _) in zip(theme["detalle"], sections)},
            "meta": {"load_id": load_id},
        }
        if cut:
            body["truncado"] = cut  # sections with more rows than shown: total and rows shown
        return body

    # The detail is not kept in the cache (a record can carry thousands of rows): every call counts for the visitor.
    Charge(visitor)()
    return build()


def split_parts(
    years: Mapping[int, int], missing: int, total_rows: int, size: int, max_rows: int, max_bytes: int
) -> list[dict[str, Any]]:
    """Consecutive ranges of years (rows, estimated bytes) that stay under the limits, plus one for the rows without year.

    The size of a range is the average size of a row of the file times its rows. A single year over the limit goes alone
    and is marked `excede`: the visitor needs another filter for it."""
    per_row = size / total_rows if total_rows else 0
    parts: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for year in sorted(years):
        rows = years[year]
        if current and (current["filas"] + rows > max_rows or (current["filas"] + rows) * per_row > max_bytes):
            parts.append(current)
            current = None
        if current is None:
            current = {"desde": year, "hasta": year, "filas": 0}
        current["hasta"] = year
        current["filas"] += rows
    if current:
        parts.append(current)
    if missing:
        parts.append({"desde": None, "hasta": None, "filas": missing, "sin_anio": True})
    for part in parts:
        part["bytes_estimados"] = round(part["filas"] * per_row)
        if part["filas"] > max_rows or part["bytes_estimados"] > max_bytes:
            part["excede"] = True
    return parts


def _csv_url(base: str, theme_id: str, params: list[tuple[str, str]]) -> str:
    return f"{base}/{theme_id}/csv?{urlencode(params, quote_via=quote)}"


def _part_params(filters: list[tuple[str, str]], year: str | None, part: dict[str, Any]) -> list[tuple[str, str]]:
    """Filters of the visitor with the range of the part (the visitor's own range of that column goes away)."""
    if year is None or (part["desde"] is None and not part.get("sin_anio")):
        return list(filters)
    kept = [(name, value) for name, value in filters if name not in (f"{year}__gte", f"{year}__lte")]
    if part.get("sin_anio"):
        return [*(item for item in kept if item[0] != year), (year, NULL_CODE)]
    return [*kept, (f"{year}__gte", str(part["desde"])), (f"{year}__lte", str(part["hasta"]))]


def _file_columns(theme: dict, section: dict | None, fields: list[str]) -> list[dict[str, str]]:
    if section is None:
        catalog = get_columns(theme)
        names = [fields[0], TITLE_COLUMN, *fields[1:]]
        return [
            {
                "col": name,
                "etiqueta": "Título" if name == TITLE_COLUMN else catalog[name]["etiqueta"],
                "tipo": "texto" if name == TITLE_COLUMN or name in get_aliases(theme) else catalog[name]["tipo"],
            }
            for name in names
        ]
    labels = {column["col"]: column for column in section["columnas"]}
    labels.update({column["col"]: column for column in (section.get("enlazar") or {}).get("columnas", [])})
    key = get_columns(theme)[theme["clave"]]
    return [
        {"col": name, "etiqueta": (key if name == section["por"] else labels[name])["etiqueta"], "tipo": kind}
        for name, kind, *_ in datos_download_repository.related_columns(section)
    ]


def _relations(theme: dict, files: list[dict[str, Any]]) -> list[dict[str, str]]:
    relations = []
    for item in files:
        parent = item["clave_padre"]
        if parent:
            relations.append(
                {
                    "desde": f"{item['tabla']}.{parent}",
                    "hacia": f"{theme['id']}.{parent}",
                    "cardinalidad": "muchos-a-uno",
                }
            )
        for column in item["columnas"]:
            target = KEY_TARGETS.get(column["col"])
            if target and column["col"] not in (parent, theme["clave"]):
                relations.append(
                    {
                        "desde": f"{item['tabla']}.{column['col']}",
                        "hacia": f"{target[0]}.{target[1]}",
                        "cardinalidad": "muchos-a-uno",
                    }
                )
    return relations


def _file_parts(
    theme: dict,
    section: dict | None,
    fields: list[str],
    conditions: list,
    load_id: str,
    visitor: str,
    charge: Charge,
) -> tuple[int, int, dict[int, int], int]:
    """(rows, estimated bytes, rows per year, rows without year) of a file; the last two only if the theme has a year."""
    year = YEAR_COLUMNS.get(theme["id"])
    if section:
        total = _related_total(theme, section, conditions, load_id, visitor, charge)
        size = _related_size(theme, section, conditions, total, load_id, visitor, charge) if total else 0
    else:
        total = _get_count(theme, conditions, load_id, visitor, charge)
        size = _theme_size(theme, fields, conditions, total, load_id, visitor, charge) if total else 0
    if year is None or total == 0 or not _needs_split(total, size, section is not None):
        return total, size, {}, 0
    key = ("groups_by_year", load_id, theme["id"], section["tabla"] if section else "", tuple(conditions))

    def build() -> list[dict]:
        if section:
            return datos_repository.get_related_groups(
                section, theme["tabla"], theme["clave"], year, conditions, MAX_GROUPS, visitor
            )
        return datos_repository.get_groups(theme["tabla"], year, False, conditions, MAX_GROUPS, visitor)

    groups = _cached(key, build, charge)
    years = {int(group["value"]): int(group["count"]) for group in groups if group["value"] is not None}
    missing = sum(int(group["count"]) for group in groups if group["value"] is None)
    return total, size, years, missing


def _needs_split(total: int, size: int, related: bool) -> bool:
    return total > _max_rows(related) or size > settings.DATOS_CSV_MAX_BYTES


def get_downloads(theme_id: str, args: Mapping[str, list[str]], visitor: str, base_url: str) -> dict[str, Any]:
    """Every file of a query (the theme and its downloadable tables) with its parts, URLs and loading scripts.

    A file over the limits is split by the year column of the theme into consecutive ranges that fit, plus a part for
    the records without year. `base_url` is the public address of the API, up to `/datos`."""
    theme = datos_validator.validate_theme(theme_id)
    tables = datos_validator.validate_download_tables(theme, _single(args, "tablas"))  # only these files; None is all
    args = {name: values for name, values in args.items() if name != "tablas"}
    fields = datos_validator.validate_fields(theme, _single(args, "fields"))
    datos_validator.validate_sort(theme, _single(args, "sort"))
    conditions = datos_validator.validate_filters(theme, args, DOWNLOADS_RESERVED)
    version = get_version(visitor)
    load_id = version["load_id"]
    charge = Charge(visitor)
    filters = [(name, value) for name in sorted(args) if name not in DOWNLOADS_RESERVED for value in args[name]]
    visitor_params = [(name, value) for name in sorted(args) if name in DOWNLOADS_RESERVED for value in args[name]]
    year = YEAR_COLUMNS.get(theme_id)
    sections = [None, *(section for section in theme.get("detalle", []) if section.get("descargable"))]
    if tables is not None:
        sections = [item for item in sections if (theme["tabla"] if item is None else item["tabla"]) in tables]

    def build() -> dict[str, Any]:
        license_ = get_catalog()["licencia"]
        files = []
        for section in sections:
            related = section is not None
            total, size, years, missing = _file_parts(theme, section, fields, conditions, load_id, visitor, charge)
            max_rows = _max_rows(related)
            columns = _file_columns(theme, section, fields)
            own = [] if related else visitor_params
            extra = [("tabla", section["tabla"])] if section else []
            if total == 0 or not _needs_split(total, size, related):
                ranges: list[dict[str, Any]] = [{"desde": None, "hasta": None, "filas": total, "bytes_estimados": size}]
            elif year is None:
                ranges = []
            else:
                ranges = split_parts(years, missing, total, size, max_rows, settings.DATOS_CSV_MAX_BYTES)
            parts = []
            for part in ranges:
                params = [*_part_params(filters, year, part), *own, *extra]
                parts.append(
                    {
                        **part,
                        "url_csv": _csv_url(base_url, theme_id, params),
                        "url_csv_excel": _csv_url(base_url, theme_id, [*params, ("sep", "punto_y_coma")]),
                    }
                )
            item: dict[str, Any] = {
                "tabla": section["tabla"] if section else theme["tabla"],
                "etiqueta": section["etiqueta"] if section else theme["etiqueta"],
                "clave_padre": section["por"] if section else None,
                "columnas": columns,
                "filas": total,
                "bytes_estimados": size,
                "partes": parts,
            }
            if not parts:
                item["sugerencia"] = (
                    f"El archivo tiene {_thousands(total)} filas y el máximo por descarga es {_thousands(max_rows)}. "
                    "Este tema no tiene año para partirlo: agrega filtros hasta que quepa."
                )
            files.append(item)
        for item in files:
            item["script_power_query"] = datos_scripts.build_power_query_by_file(item) if item["partes"] else None
        return {
            "tema": theme_id,
            "filtros": {name: args[name] for name in sorted(args)},
            "load_id": load_id,
            "fecha_corte": version["fecha_corte"],
            "licencia": {
                **license_,
                "atribucion": license_["atribucion"].replace("{fecha_corte}", str(version["fecha_corte"])),
            },
            "diccionario_url": next(
                item["url"] for item in get_catalog()["documentacion"] if "Diccionario" in item["titulo"]
            ),
            "archivos": files,
            "relaciones": _relations(theme, files),
            "power_query": datos_scripts.build_power_query(files),
            "python": datos_scripts.build_python(files),
        }

    key = (
        "downloads",
        load_id,
        theme_id,
        base_url,
        tuple(tables) if tables is not None else None,
        tuple(sorted((name, tuple(values)) for name, values in args.items())),
    )
    return _cached(key, build, charge)
