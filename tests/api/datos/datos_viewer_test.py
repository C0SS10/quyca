"""Table viewer against the real relational mirror (read only). Needs KAHI_CH_* and, in development, the SSH tunnel."""

import json
import re

import pytest
from flask.testing import FlaskClient

from quyca.clients import kahi_clickhouse
from quyca.config import settings
from quyca.constants.datos_catalog import get_catalog
from quyca.parsers import datos_parser
from quyca.security import datos_rate_limiter

pytestmark = pytest.mark.skipif(not settings.KAHI_CH_HOST, reason="KAHI_CH_* is not configured")

PRODUCTS = "/datos/productos"


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(datos_rate_limiter, "MAX_REQUESTS", 10_000)


def test_version(client: FlaskClient) -> None:
    body = client.get("/datos/version").get_json()

    assert set(body) == {"load_id", "fecha_corte", "fecha_publicacion"}
    assert body["fecha_publicacion"].endswith("Z")


def test_page_is_sorted_by_citations_and_has_titles(client: FlaskClient) -> None:
    body = client.get(f"{PRODUCTS}?max=20").get_json()

    citations = [row["citations_count_openalex"] for row in body["data"]]
    assert citations == sorted(citations, reverse=True)
    assert all(row["title"] for row in body["data"])
    assert body["meta"]["count"] > 1_000_000
    second = client.get(f"{PRODUCTS}?max=20&page=2").get_json()
    assert not {row["work_id"] for row in body["data"]} & {row["work_id"] for row in second["data"]}


def test_every_kind_of_filter(client: FlaskClient) -> None:
    url = (
        f"{PRODUCTS}?year_published__gte=2020&year_published__lte=2020"
        "&oa_status=gold&oa_status=diamond&data_sources=openalex&fields=year_published,oa_status,data_sources"
    )
    body = client.get(url).get_json()

    assert body["data"]
    for row in body["data"]:
        assert row["year_published"] == 2020
        assert row["oa_status"] in ("gold", "diamond") and "openalex" in row["data_sources"]


def test_injection_text_is_only_a_value(client: FlaskClient) -> None:
    body = client.get(PRODUCTS, query_string={"oa_status": "x') OR 1=1 --"}).get_json()

    assert body == {"data": [], "meta": {**body["meta"], "count": 0}}


def test_counts_add_up(client: FlaskClient) -> None:
    total = client.get(PRODUCTS).get_json()["meta"]["count"]
    groups = client.get(f"{PRODUCTS}/conteos?by=oa_status").get_json()["groups"]  # includes «Sin información» (None)

    assert sum(group["count"] for group in groups) == total


def test_detail_by_doi_like_id(client: FlaskClient) -> None:
    work_id = client.get(PRODUCTS).get_json()["data"][0]["work_id"]

    body = client.get(f"{PRODUCTS}/detalle", query_string={"id": work_id}).get_json()

    assert body["data"]["work_id"] == work_id
    assert body["detalle"]["work_authors"] and body["detalle"]["work_titles"]


def test_real_abstracts_keep_every_word(client: FlaskClient) -> None:
    rows = kahi_clickhouse.get_client().query("SELECT abstract_inverted_index FROM work_abstracts LIMIT 2000")
    checked = 0
    for (raw,) in rows.result_rows:
        index = json.loads(raw)
        positions = {position for values in index.values() for position in values}
        text = datos_parser.parse_abstract(raw)
        if text and not any(" " in word or not word for word in index):
            assert len(text.split()) == len(positions)
            checked += 1
    assert checked > 1_000


CATALOG_THEMES = {theme["id"]: theme for theme in get_catalog()["temas"]}


@pytest.mark.parametrize("theme_id", list(CATALOG_THEMES))
def test_theme_page_filters_counts_and_detail(client: FlaskClient, theme_id: str) -> None:
    theme = CATALOG_THEMES[theme_id]
    key = theme["clave"]

    response = client.get(f"/datos/{theme_id}?max=20")

    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["meta"]["count"] > 0 and len(body["data"]) == 20
    assert all(row[key] and row["title"] for row in body["data"])
    first = body["data"][0]
    facets = [column["col"] for column in theme["columnas"] if column["facetas"]]
    counts = client.get(f"/datos/{theme_id}/conteos?by={','.join(facets[:6])},{facets[0]}").get_json()
    assert all(counts["facetas"][name]["groups"] for name in facets[:6])
    detail = client.get(f"/datos/{theme_id}/detalle", query_string={"id": first[key]})
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["data"][key] == first[key]
    assert set(detail.get_json()["detalle"]) == {section["tabla"] for section in theme["detalle"]}


@pytest.mark.parametrize(
    "theme_id,column,text",
    [("personas", "full_name", "mar"), ("afiliaciones", "name", "Antioquia"), ("fuentes", "name", "REVISTA")]
    + [("topicos", "name", "learn")],
)
def test_search_ignores_case(client: FlaskClient, theme_id: str, column: str, text: str) -> None:
    body = client.get(f"/datos/{theme_id}?{column}__contiene={text}&max=20").get_json()

    assert body["data"] and all(text.lower() in row["title"].lower() for row in body["data"])


@pytest.mark.parametrize("column", ["type", "country_code"])
def test_child_table_counts_match_the_filter(client: FlaskClient, column: str) -> None:
    group = client.get(f"/datos/afiliaciones/conteos?by={column}").get_json()["groups"][0]

    body = client.get("/datos/afiliaciones", query_string={column: group["value"]}).get_json()

    assert body["meta"]["count"] == group["count"]


def test_people_by_affiliation(client: FlaskClient) -> None:
    query = kahi_clickhouse.get_client().query
    affiliation_id = query(
        "SELECT affiliation_id FROM person_affiliations GROUP BY affiliation_id HAVING count() > 5 LIMIT 1"
    ).result_rows[0][0]
    expected = query(
        "SELECT uniqExact(person_id) FROM person_affiliations WHERE affiliation_id = {a:String}",
        parameters={"a": affiliation_id},
    ).result_rows[0][0]

    url = f"/datos/personas?affiliation_id={affiliation_id}&affiliation_id__dependencias=false"

    assert client.get(url).get_json()["meta"]["count"] == expected


@pytest.mark.parametrize("theme_id,table", [("personas", "person"), ("patentes", "patent")])
def test_only_allowed_sources_in_external_ids(client: FlaskClient, theme_id: str, table: str) -> None:
    section = f"{table}_external_ids"
    allowed = next(item for item in CATALOG_THEMES[theme_id]["detalle"] if item["tabla"] == section)
    # records that do have identifiers of other sources
    sql = f"SELECT {table}_id FROM {section} WHERE source NOT IN {{sources:Array(String)}} LIMIT 5"
    others = kahi_clickhouse.get_client().query(sql, parameters={"sources": allowed["fuentes_permitidas"]})
    assert others.result_rows

    for (record_id,) in others.result_rows:
        detail = client.get(f"/datos/{theme_id}/detalle", query_string={"id": record_id}).get_json()["detalle"]
        assert {row["source"] for row in detail[section]} <= set(allowed["fuentes_permitidas"])
        assert all(set(row) == {"source", "id"} for row in detail[section])


def test_names_leave_without_long_numbers(client: FlaskClient) -> None:
    sql = "SELECT person_id FROM person WHERE match(full_name, '(^|[^0-9])[0-9]{6,}') LIMIT 20"
    ids = [row[0] for row in kahi_clickhouse.get_client().query(sql).result_rows]
    if not ids:
        pytest.skip(
            "the current load has no names with a long number: nothing to check (the unit tests cover the rule)"
        )

    rows = [client.get("/datos/personas/detalle", query_string={"id": item}).get_json()["data"] for item in ids]

    # compare without ever showing a value
    names = [row[name] or "" for row in rows for name in ("title", "full_name")]
    assert len(rows) == len(ids)
    assert not any(datos_parser.LONG_NUMBER_RE.search(name) for name in names), "a name still carries a long number"


def test_topics_follow_their_hierarchy(client: FlaskClient) -> None:
    rows = client.get("/datos/topicos?max=100").get_json()["data"]

    domains = [row["domain_name"] for row in rows]
    assert domains == sorted(domains)


def test_patent_abstracts_are_text(client: FlaskClient) -> None:
    rows = kahi_clickhouse.get_client().query("SELECT patent_id FROM patent_abstracts LIMIT 1").result_rows

    detail = client.get("/datos/patentes/detalle", query_string={"id": rows[0][0]}).get_json()["detalle"]

    assert detail["patent_abstracts"][0]["abstract"] and "{" not in detail["patent_abstracts"][0]["abstract"][:2]


NIT_SECTION = next(
    section for section in CATALOG_THEMES["afiliaciones"]["detalle"] if section["tabla"] == "affiliation_external_ids"
)


@pytest.mark.parametrize("matches", [True, False])
def test_only_the_nit_of_an_organization_leaves(client: FlaskClient, matches: bool) -> None:
    sql = (
        "SELECT affiliation_id FROM affiliation_external_ids WHERE source = 'nit' "
        "AND match(id, {pattern:String}) = {matches:Bool} LIMIT 5"
    )
    parameters = {"pattern": NIT_SECTION["patrones_permitidos"]["nit"], "matches": matches}
    ids = [row[0] for row in kahi_clickhouse.get_client().query(sql, parameters=parameters).result_rows]
    if not ids:
        pytest.skip("the current load has no NIT of that kind: nothing to check (the unit tests cover the rule)")

    for affiliation_id in ids:
        detail = client.get("/datos/afiliaciones/detalle", query_string={"id": affiliation_id}).get_json()["detalle"]
        shown = [row["id"] for row in detail["affiliation_external_ids"] if row["source"] == "nit"]
        # booleans only, so a failure never prints a value
        valid = [bool(re.fullmatch(NIT_SECTION["patrones_permitidos"]["nit"], value)) for value in shown]
        assert all(valid)
        if matches:
            assert len(shown) > 0
        assert {row["source"] for row in detail["affiliation_external_ids"]} - {"nit"}, "other sources stay"


@pytest.mark.parametrize(
    "value,leaves",
    [("890000000", True), ("890000000-1", True), ("9000000001", True)]
    + [("70000000", False), ("1000000000", False), ("890.000.000", False), ("8900000000-12", False)],
)
def test_nit_pattern_on_clickhouse_with_made_up_values(value: str, leaves: bool) -> None:
    sql = "SELECT match({value:String}, {pattern:String})"
    parameters = {"value": value, "pattern": NIT_SECTION["patrones_permitidos"]["nit"]}

    assert bool(kahi_clickhouse.get_client().query(sql, parameters=parameters).result_rows[0][0]) is leaves


def test_siiu_codes_of_a_project_are_shown(client: FlaskClient) -> None:
    sql = "SELECT project_id FROM project_external_ids WHERE source = 'codigo' LIMIT 1"
    project_id = kahi_clickhouse.get_client().query(sql).result_rows[0][0]

    detail = client.get("/datos/proyectos/detalle", query_string={"id": project_id}).get_json()["detalle"]

    assert "codigo" in {row["source"] for row in detail["project_external_ids"]}


def test_year_facet_keeps_every_year_while_the_others_follow_it(client: FlaskClient) -> None:
    url = f"{PRODUCTS}/conteos?by=year_published,oa_status"
    free = client.get(url).get_json()["facetas"]

    filtered = client.get(url + "&year_published=2020").get_json()["facetas"]

    assert filtered["year_published"] == free["year_published"]
    total = client.get(f"{PRODUCTS}?year_published=2020").get_json()["meta"]["count"]
    assert sum(group["count"] for group in filtered["oa_status"]["groups"]) == total


@pytest.mark.parametrize(
    "column,table",
    [("type", "event_types"), ("affiliation_id", "event_author_affiliations"), ("group_id", "event_groups")],
)
def test_events_filtered_by_a_child_table(client: FlaskClient, column: str, table: str) -> None:
    query = kahi_clickhouse.get_client().query
    value, expected = query(
        f"SELECT {column}, uniqExact(event_id) AS n FROM {table} WHERE {column} != '' GROUP BY {column} "
        "ORDER BY n DESC LIMIT 1"
    ).result_rows[0]

    body = client.get("/datos/eventos", query_string={column: value}).get_json()

    assert body["meta"]["count"] == expected and body["data"]


def test_events_are_listed_by_id(client: FlaskClient) -> None:
    first = client.get("/datos/eventos?max=100").get_json()
    deep = client.get("/datos/eventos?max=100&page=501").get_json()

    ids = [row["event_id"] for row in first["data"]]
    assert ids == sorted(ids)
    deep_ids = [row["event_id"] for row in deep["data"]]
    assert deep_ids == sorted(deep_ids) and deep_ids[0] > ids[-1]
    for url in ("/datos/eventos?sort=author_count", "/datos/eventos?author_count=1"):
        assert client.get(url).status_code == 400


@pytest.mark.parametrize(
    "theme_id,table,key,bridge",
    [
        ("productos", "works", "work_id", "work_author_affiliations"),
        ("personas", "person", "person_id", "person_affiliations"),
    ],
)
@pytest.mark.parametrize("column,value", [("city", "Medellín"), ("state", "Antioquia")])
def test_location_matches_the_direct_query(
    client: FlaskClient, theme_id: str, table: str, key: str, bridge: str, column: str, value: str
) -> None:
    sql = (
        f"SELECT uniqExact(b.{key}) FROM {bridge} AS b "
        "INNER JOIN (SELECT DISTINCT affiliation_id FROM affiliation_addresses "
        f"WHERE {column} = {{value:String}}) AS a ON a.affiliation_id = b.affiliation_id "
        f"INNER JOIN {table} AS t ON t.{key} = b.{key}"
    )
    expected = kahi_clickhouse.get_client().query(sql, parameters={"value": value}).result_rows[0][0]

    body = client.get(f"/datos/{theme_id}", query_string={column: value}).get_json()

    assert body["meta"]["count"] == expected and body["data"]


def test_products_of_an_affiliation(client: FlaskClient) -> None:
    query = kahi_clickhouse.get_client().query
    affiliation_id = query(
        "SELECT affiliation_id FROM work_author_affiliations WHERE affiliation_id != '' "
        "GROUP BY affiliation_id HAVING uniqExact(work_id) BETWEEN 5 AND 5000 LIMIT 1"
    ).result_rows[0][0]
    expected = query(
        "SELECT uniqExact(work_id) FROM work_author_affiliations WHERE affiliation_id = {a:String}",
        parameters={"a": affiliation_id},
    ).result_rows[0][0]

    body = client.get(
        "/datos/productos", query_string={"affiliation_id": affiliation_id, "affiliation_id__dependencias": "false"}
    ).get_json()

    assert body["meta"]["count"] == expected
