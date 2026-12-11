"""Table viewer: composes the answers and caches them by load, so a new load invalidates everything by itself."""

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from itertools import chain
from typing import Any, Callable, Generator, Hashable, Iterable, Mapping, TypeVar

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
    get_labels,
    get_row_columns,
)
from quyca.exceptions import DatosException
from quyca.files import tabular_writer_exporter
from quyca.parsers import datos_parser
from quyca.repositories import datos_download_repository, datos_repository
from quyca.security import datos_rate_limiter
from quyca.services import datos_download_service
from quyca.validators import datos_validator

VERSION_TTL_S = 300
CACHE_ENTRIES = 512
MAX_GROUPS = 1_000
CSV_CHUNK_ROWS = 1_000
ESTIMATE_SAMPLE_ROWS = 200
# max_result_rows of the ClickHouse user of the viewer: a longer file is cut halfway (the download fails after seconds).
# Only the user of the large downloads, if the deployment has one, may have more.
QUYCA_USER_MAX_ROWS = 1_000_000
CSV_RESERVED = {"sort", "fields", "sep", "tabla"}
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

    def __init__(self, visitor: str) -> None:
        self.visitor = visitor
        self.done = False

    def __call__(self) -> None:
        if self.done:
            return
        self.done = True
        try:
            retry_after = datos_rate_limiter.get_retry_after(self.visitor)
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
    charge = Charge(visitor)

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


def _build_rows(
    theme: dict, fields: list[str], ids: list[str], visitor: str, parallel: bool = True
) -> list[dict[str, Any]]:
    aliases = get_aliases(theme)
    columns = list(dict.fromkeys([*(name for name in fields if name not in aliases), *_title_columns(theme)]))
    # The enrichments go in parallel with the rows (each query is a round trip to ClickHouse). The threads of `_pool`
    # keep their client; a worker of the pool must not wait for another one (`parallel=False`: it could deadlock).
    wanted = [name for name in fields if name in aliases]
    load = {
        name: partial(datos_repository.get_roots, theme["tabla"], theme["clave"], aliases[name], ids, visitor)
        for name in wanted
    }
    pending = {name: _pool.submit(call) for name, call in load.items()} if parallel else {}
    rows = datos_repository.get_rows_by_ids(theme["tabla"], theme["clave"], columns, ids, visitor)
    titles = _get_titles(theme, ids, visitor)
    enriched = {name: pending[name].result() if parallel else load[name]() for name in wanted}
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


def _label(labels: Mapping[str, Mapping[str, str]], column: str, value: Any) -> Any:
    """The CSV shows the label of a code (`valores` of the catalog); a code without label comes out as it is."""
    names = labels.get(column)
    if names is None:
        return value
    code = NULL_CODE if value is None else str(value).lower() if isinstance(value, bool) else str(value)
    return names.get(code, "" if value is None else value)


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
) -> tuple[Iterable[str] | datos_download_service.Download, str]:
    """CSV by parts and its file name. Everything that can fail with a status happens before the first part.

    Above DATOS_CSV_GRANDE_DESDE rows ClickHouse writes the file and the parts are bytes, gzip unless the visitor does
    not accept it. Every file starts with the BOM and uses `sep` (comma or semicolon). With `tabla`, the file is the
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
    if total > settings.DATOS_CSV_GRANDE_DESDE:
        size = _theme_size(theme, fields, conditions, total, load_id, visitor, charge)
        if size > settings.DATOS_CSV_MAX_BYTES:
            raise _too_heavy(total, max_rows, size)
        charge()  # the file itself is never cached
        download = datos_download_service.start(
            theme, fields, conditions, sort, args, total, visitor, compressed, delimiter
        )
        return download, filename
    charge()
    limit = min(max_rows, settings.DATOS_CSV_GRANDE_DESDE)
    ids = datos_repository.get_ids(theme["tabla"], theme["clave"], conditions, sort, limit, 0, visitor)
    columns = [fields[0], TITLE_COLUMN, *fields[1:]]
    labels = get_labels(theme)
    first_chunk = _build_rows(theme, fields, ids[:CSV_CHUNK_ROWS], visitor)

    def rows() -> Generator[dict[str, Any], None, None]:
        rest = [ids[start : start + CSV_CHUNK_ROWS] for start in range(CSV_CHUNK_ROWS, len(ids), CSV_CHUNK_ROWS)]
        for chunk in chain(
            [first_chunk], _pool.map(partial(_build_rows, theme, fields, visitor=visitor, parallel=False), rest)
        ):
            for row in chunk:
                yield {name: datos_parser.parse_csv_value(_label(labels, name, row.get(name))) for name in columns}

    return tabular_writer_exporter.write_csv(rows(), columns, delimiter, bom=True), filename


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


def _get_section(section: dict[str, Any], record_id: str, visitor: str) -> list[dict[str, Any]]:
    names = [column["col"] for column in section["columnas"]]
    selected = [ABSTRACT_SOURCE_COLUMN if name == ABSTRACT_COLUMN else name for name in names]
    rows = datos_repository.get_section(
        section["tabla"],
        section["por"],
        selected,
        record_id,
        _section_order(section),
        visitor,
        sources=section.get("fuentes_permitidas"),
        limit=section.get("max_filas", datos_repository.MAX_DETAIL_ROWS),
        excluded=section.get("fuentes_excluidas"),
        patterns=section.get("patrones_permitidos"),
    )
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
    return parsed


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
        sections = _pool.map(partial(_get_section, record_id=record_id, visitor=visitor), theme["detalle"])
        return {
            "data": rows[0],
            "detalle": {section["tabla"]: found for section, found in zip(theme["detalle"], sections)},
            "meta": {"load_id": load_id},
        }

    return _cached(("detail", load_id, theme_id, record_id), build, Charge(visitor))
