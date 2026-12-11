"""Large downloads against the real mirror: ClickHouse must write the same cells as quyca."""

import csv
import gzip
import io
from pathlib import Path
from typing import Any

import pytest
from flask.testing import FlaskClient

from quyca.clients import kahi_clickhouse
from quyca.config import settings
from quyca.constants.datos_catalog import get_catalog, get_row_columns, get_theme
from quyca.parsers import datos_parser
from quyca.repositories import datos_download_repository
from quyca.security import datos_download_slots, datos_rate_limiter

pytestmark = pytest.mark.skipif(not settings.KAHI_CH_HOST, reason="KAHI_CH_* is not configured")

# Made up values with the shapes the SQL must treat as Python does.
NAMES = [
    "Ana Prueba",
    "Ana 123456 Prueba",
    "Ana (12345678) Prueba",
    "Ana [1.234.567] Prueba",
    "123456 654321",
    "123456,654321 Ana",
    "Ana 12345 B",
    "Ana 12.345.678",
    "Ana 1234.567.890",
    "Ana 12.345.6789",
    "Ana1234567B   (  )  C",
    "  Ana  999999\t\n Prueba ",
    "Ana \u00a0 7654321 \u2003 Ñandú",
    "(1.234.567.890)",
    "1.234.567.890.123",
    "=1234567",
    "+Ana",
    "-Ana",
    "@Ana",
    "\tAna",
    "",
]


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(datos_rate_limiter, "MAX_REQUESTS", 10_000)
    monkeypatch.setattr(datos_download_slots, "FOLDER", tmp_path)


def test_names_and_formulas_are_treated_as_in_python() -> None:
    cell = datos_download_repository.cell_sql("name", "texto", True)
    sql = f"SELECT name, {cell} FROM (SELECT arrayJoin({{names:Array(String)}}) AS name)"
    parameters = {"names": NAMES, **datos_download_repository.NUMBER_PATTERNS}

    rows = kahi_clickhouse.get_client().query(sql, parameters=parameters).result_rows

    assert len(rows) == len(NAMES)
    for name, value in rows:
        assert value == datos_parser.parse_csv_value(datos_parser.strip_long_numbers(name)), repr(name)


def _small_filter(client: FlaskClient, theme_id: str) -> dict:
    """One value of a count column with a few thousand rows at most; nothing if the whole theme is that small."""
    theme = get_theme(theme_id)
    assert theme
    if client.get(f"/datos/{theme_id}").get_json()["meta"]["count"] <= 3000:
        return {}
    for column in [item for item in theme["columnas"] if item["facetas"]]:
        groups = client.get(f"/datos/{theme_id}/conteos?by={column['col']}").get_json()["groups"]
        usable = [group for group in groups if group["value"] not in (None, "") and 300 <= group["count"] <= 3000]
        if usable:
            return {
                column["col"]: str(usable[0]["value"]).lower() if column["tipo"] == "booleano" else usable[0]["value"]
            }
    for column in [item for item in theme["columnas"] if item["filtro"] == "rango" and item["tipo"] == "entero"]:
        for minimum in (30, 60, 100, 200, 500, 1000):
            query = {f"{column['col']}__gte": minimum}
            if 300 <= client.get(f"/datos/{theme_id}", query_string=query).get_json()["meta"]["count"] <= 3000:
                return query
    pytest.skip("No filter with few rows")


@pytest.mark.parametrize("theme_id", [theme["id"] for theme in get_catalog()["temas"]])
def test_both_routes_give_the_same_cells(client: FlaskClient, monkeypatch: pytest.MonkeyPatch, theme_id: str) -> None:
    theme = get_theme(theme_id)
    assert theme
    query = {**_small_filter(client, theme_id), "fields": ",".join(get_row_columns(theme))}
    url = f"/datos/{theme_id}/csv"
    normal = client.get(url, query_string=query)

    monkeypatch.setattr(settings, "DATOS_CSV_GRANDE_DESDE", 0)
    large = client.get(url, query_string=query, headers={"Accept-Encoding": "gzip"})

    assert normal.status_code == 200 and large.headers["Content-Encoding"] == "gzip"
    # Both start with the BOM; read without it (ClickHouse quotes the header, so a parser needs it gone first).
    assert normal.data.startswith(b"\xef\xbb\xbf") and gzip.decompress(large.data).startswith(b"\xef\xbb\xbf")
    expected = list(csv.reader(io.StringIO(normal.data.decode("utf-8-sig"), newline="")))
    result = list(csv.reader(io.StringIO(gzip.decompress(large.data).decode("utf-8-sig"), newline="")))
    assert len(expected) > 1 and result == expected


def _read_csv(response: Any) -> list[list[str]]:
    data = gzip.decompress(response.data) if response.headers.get("Content-Encoding") == "gzip" else response.data
    assert data.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")))


def _narrow(client: FlaskClient, theme: dict) -> tuple[dict, list[str]]:
    """Filters (the key is not a filter anymore) that leave a few records of the theme, and the keys of those records."""
    key = theme["clave"]
    row = client.get(f"/datos/{theme['id']}?max=10").get_json()["data"][0]
    filters: dict[str, str] = {}
    candidates = [c for c in theme["columnas"] if "origen" not in c and row.get(c["col"]) not in (None, "", [])]
    for column in sorted(candidates, key=lambda c: c["filtro"] != "contiene"):
        name, value = column["col"], row[column["col"]]
        if column["filtro"] == "contiene" and isinstance(value, str) and len(value) >= 3:
            filters[f"{name}__contiene"] = value[:100]
        elif column["filtro"] == "rango" and isinstance(value, (int, float, str)) and not isinstance(value, bool):
            filters[f"{name}__gte"] = filters[f"{name}__lte"] = str(value)
        elif column["filtro"] in ("lista", "igual") and isinstance(value, (str, int)) and not isinstance(value, bool):
            filters[name] = str(value)
        else:
            continue
        body = client.get(f"/datos/{theme['id']}", query_string={**filters, "max": 20}).get_json()
        if 1 <= body["meta"]["count"] <= 20:
            return filters, [item[key] for item in body["data"]]
    if theme["id"] == "eventos":  # themes whose columns do not narrow: use a group of the child table
        table = f"{key[: -len('_id')]}_groups"
        sql = f"SELECT group_id FROM {table} GROUP BY group_id HAVING uniqExact({key}) BETWEEN 3 AND 20 LIMIT 1"
        group = kahi_clickhouse.get_client().query(sql).result_rows[0][0]
        filters = {"group_id": group}
        body = client.get(f"/datos/{theme['id']}", query_string={**filters, "max": 20}).get_json()
        return filters, [item[key] for item in body["data"]]
    if any(column["col"] == "primary_topic_id" for column in theme["columnas"]):  # a topic with a few records
        sql = f"SELECT primary_topic_id FROM {theme['tabla']} WHERE primary_topic_id != '' GROUP BY primary_topic_id HAVING count() BETWEEN 3 AND 20 LIMIT 1"
        filters = {"primary_topic_id": kahi_clickhouse.get_client().query(sql).result_rows[0][0]}
        body = client.get(f"/datos/{theme['id']}", query_string={**filters, "max": 20}).get_json()
        return filters, [item[key] for item in body["data"]]
    pytest.skip("no filter leaves a few records of this theme")


@pytest.mark.parametrize("theme_id", [theme["id"] for theme in get_catalog()["temas"] if get_theme(theme["id"])["detalle"]])  # type: ignore[index]
def test_related_tables_have_the_rows_of_the_detail(client: FlaskClient, theme_id: str) -> None:
    """For a few records, the file of each downloadable table has as many rows per record as the detail shows."""
    theme = get_theme(theme_id)
    assert theme
    theme["clave"]
    filters, ids = _narrow(client, theme)
    details = {
        item: client.get(f"/datos/{theme_id}/detalle", query_string={"id": item}).get_json()["detalle"] for item in ids
    }
    for section in theme["detalle"]:
        response = client.get(
            f"/datos/{theme_id}/csv", query_string={**filters, "tabla": section["tabla"], "sep": "punto_y_coma"}
        )
        if not section.get("descargable"):
            assert response.status_code == 400
            continue
        assert response.status_code == 200, section["tabla"]
        data = gzip.decompress(response.data) if response.headers.get("Content-Encoding") == "gzip" else response.data
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), delimiter=";"))
        header, rows = rows[0], rows[1:]
        assert header[0] == section["por"] and header[1 : 1 + len(section["columnas"])] == [
            c["col"] for c in section["columnas"]
        ]
        assert "id_parts" not in header
        if "max_filas" in section:
            continue  # the detail cuts those; the file does not
        for item in ids:
            assert len([row for row in rows if row[0] == item]) == len(details[item][section["tabla"]]), (
                section["tabla"],
                item,
            )
