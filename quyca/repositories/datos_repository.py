"""Read-only queries on the relational mirror. Table and column names come from the catalog; values are always bound
parameters. Every query carries the visitor in X-ClickHouse-Quota."""

import time
from typing import Any, Mapping, Sequence

from clickhouse_connect.driver.exceptions import DatabaseError

from quyca.clients import kahi_clickhouse
from quyca.config import settings
from quyca.constants.datos_catalog import ROOT_EXCLUDED_TYPES
from quyca.validators.datos_validator import Condition, SortKey

CLICKHOUSE_TYPES = {"entero": "Int64", "decimal": "Float64", "fecha": "Date32", "booleano": "Bool"}
MAX_DETAIL_ROWS = 10_000
# The user of the viewer runs a few queries at a time (8 for all the visitors): a short wait usually frees a slot.
TOO_MANY_QUERIES = "TOO_MANY_SIMULTANEOUS_QUERIES"
RETRY_WAITS_S = (0.2, 0.5, 1.0)  # then 1 s each time, until DATOS_COLA_ESPERA_S runs out


def is_busy(error: BaseException) -> bool:
    return TOO_MANY_QUERIES in str(error)


def wait_turn(attempt: int, deadline: float) -> bool:
    """Sleeps before the next try of a query ClickHouse refused for being busy. False if the queue time is over."""
    if time.monotonic() >= deadline:
        return False
    time.sleep(min(RETRY_WAITS_S[min(attempt, len(RETRY_WAITS_S) - 1)], max(0.0, deadline - time.monotonic())))
    return True


def _quote(identifier: str) -> str:
    return f"`{identifier}`"


def _query(sql: str, parameters: dict[str, Any], visitor: str) -> list[dict[str, Any]]:
    deadline = time.monotonic() + settings.DATOS_COLA_ESPERA_S
    attempt = 0
    while True:
        try:
            result = kahi_clickhouse.get_client().query(
                sql, parameters=parameters, transport_settings={"X-ClickHouse-Quota": visitor}
            )
        except DatabaseError as error:
            if not is_busy(error) or not wait_turn(attempt, deadline):
                raise
            attempt += 1
            continue
        return [dict(zip(result.column_names, row)) for row in result.result_rows]


def get_rows_raw(sql: str, parameters: dict[str, Any], visitor: str) -> list[dict[str, Any]]:
    """For queries that another repository builds (the rows of a related table, for the size estimate)."""
    return _query(sql, parameters, visitor)


def build_where(conditions: Sequence[Condition]) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    parameters: dict[str, Any] = {}
    for index, condition in enumerate(conditions):
        name = f"p{index}"
        column = _quote(condition.column)
        scalar = CLICKHOUSE_TYPES.get(condition.column_type, "String")
        child_null = bool(condition.child and not condition.via and condition.with_null)  # "no row in the child"
        if condition.with_null and not condition.values and not child_null:
            clause = f"empty({column})" if condition.operator == "has_any" else f"{column} IS NULL"
        elif child_null and not condition.values:
            clause = "1 = 1"
        elif condition.operator == "has_any":
            clause = f"hasAny({column}, {{{name}:Array(String)}})"
            parameters[name] = list(condition.values)
        elif condition.operator == "in":
            clause = f"{column} IN {{{name}:Array({scalar})}}"
            parameters[name] = list(condition.values)
        elif condition.operator == "contains":
            clause = f"positionCaseInsensitiveUTF8({column}, {{{name}:String}}) > 0"
            parameters[name] = condition.values[0]
        else:
            comparison = ">=" if condition.operator == "gte" else "<="
            clause = f"{column} {comparison} {{{name}:{scalar}}}"
            parameters[name] = condition.values[0]
        if condition.with_null and condition.values and not child_null:
            clause = (
                f"({clause} OR {'empty(' + column + ')' if condition.operator == 'has_any' else column + ' IS NULL'})"
            )
        if condition.dependencies and condition.operator == "in":
            relations, dependent, chosen = condition.dependencies
            clause = (
                f"({clause} OR {column} IN (SELECT {_quote(dependent)} FROM {_quote(relations)} "
                f"WHERE {_quote(chosen)} IN {{{name}:Array({scalar})}}))"
            )
        if condition.child:
            key, table, by = condition.child
            target = condition.via[2] if condition.via else key
            for number, (fixed, value) in enumerate(condition.child_where):
                clause += f" AND {_quote(fixed)} = {{c{index}_{number}:String}}"
                parameters[f"c{index}_{number}"] = value
            fixed_sql = "".join(
                f" AND {_quote(fixed)} = {{c{index}_{number}:String}}"
                for number, (fixed, _) in enumerate(condition.child_where)
            )
            if child_null:
                # "Sin información": the rows that have no row in the child table (with its fixed condition)
                absent = f"{_quote(target)} NOT IN (SELECT {_quote(by)} FROM {_quote(table)} WHERE {_quote(by)} IS NOT NULL{fixed_sql})"
                if condition.values:
                    present = f"{_quote(target)} IN (SELECT {_quote(by)} FROM {_quote(table)} WHERE {clause})"
                    clause = f"({present} OR {absent})"
                else:
                    clause = absent
            else:
                clause = f"{_quote(target)} IN (SELECT {_quote(by)} FROM {_quote(table)} WHERE {clause})"
            if condition.via:
                bridge, bridge_by, _ = condition.via
                clause = f"{_quote(key)} IN (SELECT {_quote(bridge_by)} FROM {_quote(bridge)} WHERE {clause})"
        if condition.negate:
            clause = f"NOT ifNull(({clause}), 0)"
        clauses.append(clause)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), parameters


def get_load_info(visitor: str) -> dict[str, Any] | None:
    """load_info is a log of publications: the last record names the load being served."""
    sql = "SELECT load_id, data_cutoff, published_at FROM load_info ORDER BY recorded_at DESC LIMIT 1"
    rows = _query(sql, {}, visitor)
    return rows[0] if rows else None


def get_count(table: str, conditions: Sequence[Condition], visitor: str) -> int:
    where, parameters = build_where(conditions)
    return int(_query(f"SELECT count() AS total FROM {_quote(table)}{where}", parameters, visitor)[0]["total"])


def get_ids(
    table: str,
    key: str,
    conditions: Sequence[Condition],
    sort: Sequence[SortKey],
    limit: int,
    offset: int,
    visitor: str,
) -> list[str]:
    """First step of a page: only the filter and sort columns are read, so deep pages stay within the memory limit."""
    where, parameters = build_where(conditions)
    order = ", ".join(f"{_quote(item.column)} {'DESC' if item.descending else 'ASC'} NULLS LAST" for item in sort)
    sql = (
        f"SELECT {_quote(key)} AS id FROM {_quote(table)}{where} ORDER BY {order} "
        "LIMIT {row_limit:UInt32} OFFSET {row_offset:UInt32}"
    )
    parameters.update(row_limit=limit, row_offset=offset)
    return [row["id"] for row in _query(sql, parameters, visitor)]


def get_sample_ids(table: str, key: str, conditions: Sequence[Condition], limit: int, visitor: str) -> list[str]:
    """Rows spread over the whole selection (the same ones each time)."""
    where, parameters = build_where(conditions)
    sql = f"SELECT {_quote(key)} AS id FROM {_quote(table)}{where} ORDER BY cityHash64(id) LIMIT {{row_limit:UInt32}}"
    parameters["row_limit"] = limit
    return [row["id"] for row in _query(sql, parameters, visitor)]


def get_rows_by_ids(table: str, key: str, columns: Sequence[str], ids: list[str], visitor: str) -> list[dict]:
    """Rows in the order of `ids`."""
    if not ids:
        return []
    selected = ", ".join(_quote(column) for column in dict.fromkeys([key, *columns]))
    sql = f"SELECT {selected} FROM {_quote(table)} WHERE {_quote(key)} IN {{ids:Array(String)}}"
    rows = {row[key]: row for row in _query(sql, {"ids": ids}, visitor)}
    return [rows[item] for item in ids if item in rows]


def build_root_sql(table: str, key: str, source: Mapping[str, Any], restriction: str) -> str:
    """Rule `institucion_raiz`: of the relations of each row, the name of the related one that is not a group, faculty
    or department; with several, the one with most products (then by name). `restriction` is a condition on the
    column of the relation that points to the row, to start with ` AND `."""
    return (
        f"SELECT r.{_quote(source['por'])} AS id, "
        f"argMax(r.{_quote(source['col'])}, (ifNull(a.`products_count`, 0), r.{_quote(source['col'])})) AS value "
        f"FROM {_quote(source['tabla'])} AS r INNER JOIN {_quote(table)} AS a ON a.{_quote(key)} = r.`related_id` "
        f"WHERE ifNull(r.{_quote(source['col'])}, '') != ''{restriction} AND r.`related_id` NOT IN "
        f"(SELECT {_quote(key)} FROM `affiliation_types` WHERE `type` IN {{root_excluded:Array(String)}}) GROUP BY id"
    )


def get_roots(table: str, key: str, source: Mapping[str, Any], ids: list[str], visitor: str) -> dict[str, str]:
    """The `institucion_raiz` of each id that has one."""
    if not ids:
        return {}
    restriction = f" AND r.{_quote(source['por'])} IN {{ids:Array(String)}}"
    parameters = {"ids": ids, "root_excluded": list(ROOT_EXCLUDED_TYPES)}
    return {
        row["id"]: row["value"] for row in _query(build_root_sql(table, key, source, restriction), parameters, visitor)
    }


def build_suggest_sql(
    table: str,
    key: str,
    columns: Sequence[str],
    sort: Sequence[SortKey],
    conditions: Sequence[Condition],
    ids: Sequence[str] | None,
    enrichments: Mapping[str, Mapping[str, Any]],
    limit: int,
    memberships: Mapping[str, tuple[str, str, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """One query for the suggestions of a selector: the first `limit` rows that meet the filters, in order, with the
    columns to show; each enrichment (`pertenece_a`) is a join in the same query, restricted to the same rows.
    `memberships` (only with `ids`) bring the values that each row has in a child table, as `__var_<column>`."""
    memberships = memberships or {}
    if ids is not None:
        where, parameters = f" WHERE {_quote(key)} IN {{ids:Array(String)}}", {"ids": list(ids)}
    else:
        where, parameters = build_where(conditions)
    plain = list(
        dict.fromkeys([key, *(name for name in columns if name not in enrichments), *(i.column for i in sort)])
    )
    order = ", ".join(f"{_quote(i.column)} {'DESC' if i.descending else 'ASC'} NULLS LAST" for i in sort)
    first = (
        f"SELECT {', '.join(_quote(name) for name in plain)} FROM {_quote(table)}{where} ORDER BY {order} LIMIT {limit}"
    )
    if not enrichments and not memberships:
        return first, parameters
    joins = ""
    selected = [f"t.{_quote(name)}" for name in plain]
    for index, (name, source) in enumerate(enrichments.items()):
        restriction = f" AND r.{_quote(source['por'])} IN (SELECT {_quote(key)} FROM {_quote(table)}{where})"
        joins += f" LEFT JOIN ({build_root_sql(table, key, source, restriction)}) AS e{index} ON e{index}.id = t.{_quote(key)}"
        selected.append(f"e{index}.value AS {_quote(name)}")
    if enrichments:
        parameters["root_excluded"] = list(ROOT_EXCLUDED_TYPES)
    for index, (name, (child, by, column)) in enumerate(memberships.items()):
        joins += (
            f" LEFT JOIN (SELECT {_quote(by)} AS id, groupUniqArray({_quote(column)}) AS values FROM {_quote(child)} "
            f"WHERE {_quote(by)} IN {{ids:Array(String)}} GROUP BY id) AS m{index} ON m{index}.id = t.{_quote(key)}"
        )
        selected.append(f"m{index}.values AS {_quote('__var_' + name)}")
    outer_order = ", ".join(f"t.{_quote(i.column)} {'DESC' if i.descending else 'ASC'} NULLS LAST" for i in sort)
    return f"SELECT {', '.join(selected)} FROM ({first}) AS t{joins} ORDER BY {outer_order}", parameters


def get_suggestions(
    table: str,
    key: str,
    columns: Sequence[str],
    sort: Sequence[SortKey],
    conditions: Sequence[Condition],
    ids: Sequence[str] | None,
    enrichments: Mapping[str, Mapping[str, Any]],
    limit: int,
    visitor: str,
    memberships: Mapping[str, tuple[str, str, str]] | None = None,
) -> list[dict[str, Any]]:
    sql, parameters = build_suggest_sql(table, key, columns, sort, conditions, ids, enrichments, limit, memberships)
    return _query(sql, parameters, visitor)


def get_titles(table: str, key: str, column: str, ids: list[str], visitor: str) -> dict[str, str]:
    """One title per id, preferring Spanish, then English."""
    if not ids:
        return {}
    sql = (
        f"SELECT {_quote(key)} AS id, "
        f"argMin({_quote(column)}, (multiIf(lang = 'es', 0, lang = 'en', 1, 2), source, {_quote(column)})) AS value "
        f"FROM {_quote(table)} WHERE {_quote(key)} IN {{ids:Array(String)}} AND {_quote(column)} != '' GROUP BY id"
    )
    return {row["id"]: row["value"] for row in _query(sql, {"ids": ids}, visitor)}


def get_groups(
    table: str, column: str, is_list: bool, conditions: Sequence[Condition], limit: int, visitor: str
) -> list[dict]:
    where, parameters = build_where(conditions)
    # A row with an empty list counts in the group of the empty ones (value null), so the groups add up to the total.
    value = (
        f"arrayJoin(if(empty({_quote(column)}), [CAST(NULL, 'Nullable(String)')], "
        f"arrayMap(x -> CAST(x, 'Nullable(String)'), {_quote(column)})))"
        if is_list
        else _quote(column)
    )
    sql = (
        f"SELECT {value} AS value, count() AS count FROM {_quote(table)}{where} "
        "GROUP BY value ORDER BY count DESC, value LIMIT {row_limit:UInt32}"
    )
    parameters["row_limit"] = limit
    return _query(sql, parameters, visitor)


def get_related_groups(
    section: Mapping[str, Any],
    table: str,
    key: str,
    column: str,
    conditions: Sequence[Condition],
    limit: int,
    visitor: str,
) -> list[dict]:
    """Rows of a child table per value of a column of its parent (e.g. the year), for the parents that meet the filters."""
    where, parameters = build_where(conditions)
    allowed, source_parameters = build_source_filter(
        section.get("fuentes_permitidas"), section.get("fuentes_excluidas"), section.get("patrones_permitidos"), "c."
    )
    sql = (
        f"SELECT p.value AS value, count() AS count FROM {_quote(section['tabla'])} AS c "
        f"INNER JOIN (SELECT {_quote(key)} AS k, {_quote(column)} AS value FROM {_quote(table)}{where}) AS p "
        f"ON p.k = c.{_quote(section['por'])} WHERE 1 = 1{allowed} "
        "GROUP BY value ORDER BY value LIMIT {row_limit:UInt32}"
    )
    return _query(sql, {**parameters, **source_parameters, "row_limit": limit}, visitor)


def get_child_groups(
    table: str,
    key: str,
    child: str,
    by: str,
    column: str,
    conditions: Sequence[Condition],
    limit: int,
    visitor: str,
    fixed: Mapping[str, str] | None = None,
) -> list[dict]:
    """Counts of a column of a child table: records of the theme (not child rows) per value. `fixed` is the
    `origen.condicion` of the column: only the child rows with those values count."""
    where, parameters = build_where(conditions)
    fixed_sql = ""
    for number, (name, value) in enumerate((fixed or {}).items()):
        fixed_sql += f" AND {_quote(name)} = {{f{number}:String}}"
        parameters[f"f{number}"] = value
    sql = (
        f"SELECT {_quote(column)} AS value, uniqExact({_quote(by)}) AS count FROM {_quote(child)} "
        f"WHERE {_quote(by)} IN (SELECT {_quote(key)} FROM {_quote(table)}{where}){fixed_sql} "
        "GROUP BY value ORDER BY count DESC, value LIMIT {row_limit:UInt32}"
    )
    parameters["row_limit"] = limit
    groups = _query(sql, {**parameters}, visitor)
    # Records of the theme without any row in the child table: the group of the empty ones.
    missing_sql = (
        f"SELECT count() AS total FROM {_quote(table)}{where}"
        f"{' AND' if where else ' WHERE'} {_quote(key)} NOT IN "
        f"(SELECT {_quote(by)} FROM {_quote(child)} WHERE 1 = 1{fixed_sql})"
    )
    missing = int(_query(missing_sql, {k: v for k, v in parameters.items() if k != "row_limit"}, visitor)[0]["total"])
    if missing:
        groups = sorted([*groups, {"value": None, "count": missing}], key=lambda item: -item["count"])[:limit]
    return groups


def build_source_filter(
    sources: Sequence[str] | None,
    excluded: Sequence[str] | None,
    patterns: Mapping[str, str] | None,
    prefix: str = "",
) -> tuple[str, dict[str, Any]]:
    """Condition on `source` and `id` of a child table, with a leading AND; `prefix` is a table alias with its dot."""
    allowed = ""
    parameters: dict[str, Any] = {}
    if sources is not None:
        allowed = f" AND {prefix}`source` IN {{sources:Array(String)}}"
        parameters["sources"] = list(sources)
    if excluded:
        allowed += f" AND {prefix}`source` NOT IN {{excluded:Array(String)}}"
        parameters["excluded"] = list(excluded)
    for index, (source, pattern) in enumerate((patterns or {}).items()):
        allowed += (
            f" AND ({prefix}`source` != {{source{index}:String}} OR match({prefix}`id`, {{pattern{index}:String}}))"
        )
        parameters[f"source{index}"] = source
        parameters[f"pattern{index}"] = pattern
    return allowed, parameters


def get_related_count(
    section: Mapping[str, Any], table: str, key: str, conditions: Sequence[Condition], visitor: str
) -> int:
    """Rows of a child table whose parents meet the filters of the theme (and the source rules of the section)."""
    where, parameters = build_where(conditions)
    allowed, source_parameters = build_source_filter(
        section.get("fuentes_permitidas"), section.get("fuentes_excluidas"), section.get("patrones_permitidos")
    )
    sql = (
        f"SELECT count() AS total FROM {_quote(section['tabla'])} "
        f"WHERE {_quote(section['por'])} IN (SELECT {_quote(key)} FROM {_quote(table)}{where}){allowed}"
    )
    return int(_query(sql, {**parameters, **source_parameters}, visitor)[0]["total"])


def get_section(
    table: str,
    key: str,
    columns: Sequence[str],
    value: str,
    order: str,
    visitor: str,
    sources: Sequence[str] | None = None,
    limit: int = MAX_DETAIL_ROWS,
    excluded: Sequence[str] | None = None,
    patterns: Mapping[str, str] | None = None,
) -> list[dict]:
    """Rows of one detail section; `order` is built by the service from the catalog. With `sources`, only the rows of
    those sources; the rows of the `excluded` sources never come; of a source in `patterns`, only the ids that match."""
    selected = ", ".join(_quote(column) for column in columns)
    allowed, parameters = build_source_filter(sources, excluded, patterns)
    parameters["id"] = value
    sql = (
        f"SELECT {selected} FROM {_quote(table)} WHERE {_quote(key)} = {{id:String}}{allowed} "
        f"ORDER BY {order} LIMIT {int(min(limit, MAX_DETAIL_ROWS))}"
    )
    return _query(sql, parameters, visitor)


def get_section_count(
    table: str,
    key: str,
    value: str,
    visitor: str,
    sources: Sequence[str] | None = None,
    excluded: Sequence[str] | None = None,
    patterns: Mapping[str, str] | None = None,
) -> int:
    """Rows of one detail section with the same filters as `get_section` (only asked for when the section is cut)."""
    allowed, parameters = build_source_filter(sources, excluded, patterns)
    parameters["id"] = value
    sql = f"SELECT count() AS total FROM {_quote(table)} WHERE {_quote(key)} = {{id:String}}{allowed}"
    return int(_query(sql, parameters, visitor)[0]["total"])
