"""Rutas /datos con la aplicación real y un repositorio falso (sin ClickHouse)."""

import gzip
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError
from flask.testing import FlaskClient

from quyca.config import settings
from quyca.constants.datos_catalog import get_catalog
from quyca.repositories import datos_download_repository, datos_repository
from quyca.security import datos_download_slots, datos_rate_limiter
from quyca.services import datos_service

IDS = ["https://doi.org/10.1/a", "w2"]


class FakeKahi:
    """Reemplaza las funciones del repositorio y anota las llamadas."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.sections: dict[str, dict] = {}
        self.facet_filters: dict[str, list[str]] = {}
        self.cut = False
        self.visitors: set[str] = set()
        self.total = 2
        self.load_id = "load-1"
        self.error: Exception | None = None

    def _call(self, name: str, visitor: str) -> None:
        self.calls.append(name)
        self.visitors.add(visitor)
        if self.error:
            raise self.error

    def get_load_info(self, visitor: str) -> dict:
        self._call("load_info", visitor)
        cutoff = datetime(2026, 11, 20, 17, 2, tzinfo=timezone.utc)
        published = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
        return {"load_id": self.load_id, "data_cutoff": cutoff, "published_at": published}

    def get_count(self, table: str, conditions: Any, visitor: str) -> int:
        self._call("count", visitor)
        return self.total

    def get_ids(self, table: str, key: str, conditions: Any, sort: Any, limit: int, offset: int, visitor: str) -> list:
        self._call("ids", visitor)
        return IDS

    def get_rows_by_ids(self, table: str, key: str, columns: list, ids: list, visitor: str) -> list[dict]:
        self._call(f"rows:{table}", visitor)
        if ids == ["T1"]:
            return [{"topic_id": "T1", "name": "Tema", "field_name": "Campo", "domain_name": "Dominio"}]
        if ids == ["G1"]:
            assert (table, key) == ("affiliations", "affiliation_id")
            return [{"affiliation_id": "G1", "name": "Grupo"}]
        if table == "person":
            values = {"full_name": "Ana Prueba (12345678)", "first_names": "Ana", "last_names": "Prueba"}
            return [{**{column: values.get(column) for column in columns}, key: item} for item in ids if item in IDS]
        return [{**{column: None for column in columns}, key: item} for item in ids if item in IDS]

    def get_section_count(self, table: str, key: str, value: str, visitor: str, **filters: Any) -> int:
        self._call(f"section_count:{table}", visitor)
        return 12_345

    def get_titles(self, table: str, key: str, column: str, ids: list, visitor: str) -> dict:
        self._call("titles", visitor)
        return {IDS[0]: "=Título"}

    def get_groups(self, table: str, column: str, is_list: bool, conditions: Any, limit: int, visitor: str) -> list:
        self._call("groups", visitor)
        self.facet_filters[column] = [f"{item.column}:{item.operator}" for item in conditions]
        return [{"value": True, "count": 2}] * (limit if column == "data_sources" else 1)

    def get_child_groups(
        self,
        table: str,
        key: str,
        child: str,
        by: str,
        column: str,
        conditions: Any,
        limit: int,
        visitor: str,
        fixed: Any = None,
    ) -> list:
        self._call(f"child_groups:{child}", visitor)
        self.facet_filters[column] = [f"{item.column}:{item.operator}" for item in conditions]
        return [{"value": "group", "count": 2}]

    def get_section(
        self,
        table: str,
        key: str,
        columns: list,
        value: str,
        order: str,
        visitor: str,
        sources: list | None = None,
        limit: int = 10_000,
        excluded: list | None = None,
        patterns: dict | None = None,
    ) -> list[dict]:
        self._call(f"section:{table}", visitor)
        if table == "work_authors" and self.cut:
            return [{"position": number, "full_name": "Ana", "person_id": "p", "role": None} for number in range(limit)]
        self.sections[table] = {
            "columns": columns,
            "order": order,
            "sources": sources,
            "limit": limit,
            "excluded": excluded,
            "patterns": patterns,
        }
        if table in ("work_abstracts", "patent_abstracts"):
            return [
                {"abstract_inverted_index": '{"Hola": [0]}', "lang": "es"},
                {"abstract_inverted_index": "", "lang": ""},
            ]
        if table.endswith("_topics"):
            return [{"topic_id": "T1", "score": 0.5, "is_primary": True}]
        if table.endswith("_groups"):
            return [{"group_id": "G1"}]
        if table == "event_authors":
            return [{"position": 1, "full_name": "Ana Prueba 12345678", "person_id": "p1", "role": None}]
        if table == "patent_applicants":
            return [{"position": 1, "name": "Ana Prueba 1.234.567", "applicant_id": None}]
        return []


@pytest.fixture()
def kahi(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeKahi:
    fake = FakeKahi()
    for name in (
        "get_load_info",
        "get_count",
        "get_ids",
        "get_rows_by_ids",
        "get_titles",
        "get_groups",
        "get_child_groups",
        "get_section",
        "get_section_count",
    ):
        monkeypatch.setattr(datos_repository, name, getattr(fake, name))
    monkeypatch.setattr(settings, "KAHI_CH_HOST", "kahi.invalid")
    # The defaults, whatever the environment of the container says.
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_ROWS", 10_000)
    monkeypatch.setattr(settings, "DATOS_CSV_GRANDE_DESDE", 10_000)
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_ROWS_HIJAS", 1_000_000)
    monkeypatch.setattr(settings, "KAHI_CH_DESCARGAS_USER", "")
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_BYTES", 300_000_000)
    monkeypatch.setattr(settings, "DATOS_COLA_ESPERA_S", 0)  # no queue unless the test asks for it
    monkeypatch.setattr(settings, "DATOS_COLA_MAX_POR_IP", 6)
    monkeypatch.setattr(settings, "DATOS_COLA_MAX_TOTAL", 16)
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "")
    monkeypatch.setattr(datos_rate_limiter, "DATABASE", tmp_path / "hits.sqlite3")
    datos_service.clear_cache()
    return fake


def test_not_configured(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "KAHI_CH_HOST", "")

    response = client.get("/datos/version")

    assert response.status_code == 503 and response.get_json()["tipo"] == "servidor"


def test_version_and_catalog(client: FlaskClient, kahi: FakeKahi) -> None:
    assert client.get("/datos/version").get_json() == {
        "load_id": "load-1",
        "fecha_corte": "2026-11-20",
        "fecha_publicacion": "2026-12-07T10:00:00Z",
    }
    assert client.get("/datos/catalogo").get_json()["temas"][0]["id"] == "productos"


def test_page_and_cache_by_load(client: FlaskClient, kahi: FakeKahi) -> None:
    first = client.get("/datos/productos?page=1&max=20").get_json()

    assert first["meta"] == {"count": 2, "page": 1, "max": 20, "load_id": "load-1"}
    assert [row["work_id"] for row in first["data"]] == IDS
    assert first["data"][0]["title"] == "=Título" and first["data"][1]["title"] is None
    calls = len(kahi.calls)
    client.get("/datos/productos?max=20&page=1")
    assert len(kahi.calls) == calls

    kahi.load_id = "load-2"
    datos_service._version = None
    assert client.get("/datos/productos?page=1&max=20").get_json()["meta"]["load_id"] == "load-2"
    assert len(kahi.calls) > calls


@pytest.mark.parametrize(
    "url",
    [
        "/datos/events",
        "/datos/eventos?year_held=2020",
        "/datos/personas?full_name=Ana",
        "/datos/personas?full_name__contiene=an",
        "/datos/personas?full_name__contiene=123456",
        "/datos/personas?fields=affiliation_id",
        "/datos/personas?sort=affiliation_id",
        "/datos/afiliaciones/conteos?by=type,country_code,status,data_sources,type,name",
        "/datos/topicos/conteos?by=",
        "/datos/productos?updated_at=1",
        "/datos/productos?max=7",
        "/datos/productos?page=1&page=2",
        "/datos/productos/conteos?by=doi",
        "/datos/productos/detalle",
        "/datos/productos/detalle?id=w2&extra=1",
    ],
)
def test_validation_errors(client: FlaskClient, kahi: FakeKahi, url: str) -> None:
    response = client.get(url)

    assert response.status_code == 400
    assert response.get_json()["tipo"] == "validacion" and response.get_json()["error"]


def test_counts_and_truncation(client: FlaskClient, kahi: FakeKahi) -> None:
    assert client.get("/datos/productos/conteos?by=year_published").get_json() == {
        "by": "year_published",
        "groups": [{"value": True, "count": 2}],
        "truncado": False,
    }
    body = client.get("/datos/productos/conteos?by=data_sources").get_json()
    assert body["truncado"] is True and len(body["groups"]) == datos_service.MAX_GROUPS


def test_csv(client: FlaskClient, small: dict) -> None:
    response = client.get(
        "/datos/productos/csv?year_published__gte=2020&fields=doi", headers={"Accept-Encoding": "identity"}
    )

    assert response.status_code == 200 and response.data.startswith(b"\xef\xbb\xbfwork_id,title")  # the BOM goes first
    assert "`doi`" in small["sql"] and small["delimiter"] == ","
    assert response.headers["Content-Disposition"] == (
        "attachment; filename=impactu_productos_year_published__gte-2020_2026-11-20.csv"
    )
    assert response.headers["X-Accel-Buffering"] == "no" and small["stream"].closed_by == "release"


def test_csv_too_large(client: FlaskClient, kahi: FakeKahi) -> None:
    kahi.total = 10_001

    response = client.get("/datos/productos/csv")

    assert response.status_code == 400 and response.get_json()["total"] == 10_001
    assert response.get_json()["max"] == 10_000
    assert "ids" not in kahi.calls


class FakeStream:
    def __init__(self, parts: list, error: Exception | None = None) -> None:
        self.parts = list(parts)
        self.error = error
        self.closed_by = ""

    def read(self, amount: int, decode_content: bool) -> bytes:
        assert decode_content is False
        if self.parts:
            return self.parts.pop(0)
        if self.error:
            raise self.error
        return b""

    def release_conn(self) -> None:
        self.closed_by = "release"

    def close(self) -> None:
        self.closed_by = "close"


def gzip_parts(*parts: bytes) -> list[bytes]:
    """What ClickHouse sends: one gzip file, in parts of any size."""
    data = gzip.compress(b"".join(parts))
    return [data[: len(data) // 2], data[len(data) // 2 :]]


@pytest.fixture
def small(kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    """A download of up to 10.000 rows: also written by a fake ClickHouse stream, without a slot."""
    monkeypatch.setattr(datos_download_slots, "FOLDER", tmp_path)
    state: dict = {}

    def open_stream(sql: str, parameters: dict, visitor: str, delimiter: str = ",") -> FakeStream:
        state.update(sql=sql, parameters=parameters, delimiter=delimiter)
        state["stream"] = FakeStream(gzip_parts(b"work_id,title\r\nw1,Uno\r\n"))
        return state["stream"]

    monkeypatch.setattr(datos_download_repository, "open_stream", open_stream)
    return state


@pytest.fixture
def large(kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    """Downloads above 10.000 rows allowed, with a fake ClickHouse stream."""
    kahi.total = 20_000
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_ROWS", 500_000)
    monkeypatch.setattr(datos_download_slots, "FOLDER", tmp_path)
    state: dict = {"stream": FakeStream(gzip_parts(b"abc", b"def"))}

    def open_stream(sql: str, parameters: dict, visitor: str, delimiter: str = ",") -> FakeStream:
        state.update(sql=sql, parameters=parameters, delimiter=delimiter)
        return state["stream"]

    monkeypatch.setattr(datos_download_repository, "open_stream", open_stream)
    monkeypatch.setattr(datos_repository, "get_sample_ids", lambda *args: IDS)
    return state


@pytest.mark.parametrize("accept,encoding", [("gzip, br", "gzip"), ("identity", None)])
def test_large_download_passes_the_bytes(
    client: FlaskClient, kahi: FakeKahi, large: dict, accept: str, encoding: str | None
) -> None:
    response = client.get("/datos/productos/csv?year_published=2020", headers={"Accept-Encoding": accept})

    body = gzip.decompress(response.data) if encoding == "gzip" else response.data
    assert response.status_code == 200 and body == b"\xef\xbb\xbfabcdef"  # the BOM goes first
    assert response.headers.get("Content-Encoding") == encoding
    assert response.headers["X-Accel-Buffering"] == "no"
    assert large["stream"].closed_by == "release" and "ids" not in kahi.calls
    assert datos_download_slots.acquire("127.0.0.1")


def test_large_download_without_a_slot(client: FlaskClient, large: dict) -> None:
    held = datos_download_slots.acquire("127.0.0.1")

    response = client.get("/datos/productos/csv")

    assert held
    assert response.status_code == 429 and response.get_json()["tipo"] == "limite"
    assert response.headers["Retry-After"] == "60"
    held.close()


def test_large_download_queues_for_a_slot(client: FlaskClient, large: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Power BI opens several files at once from one IP: the one that finds no slot waits for it instead of failing."""
    monkeypatch.setattr(settings, "DATOS_COLA_ESPERA_S", 5)
    monkeypatch.setattr(datos_download_slots, "POLL_S", 0.01)
    held = datos_download_slots.acquire("127.0.0.1")
    assert held
    threading.Timer(0.3, held.close).start()

    response = client.get("/datos/productos/csv?year_published=2020", headers={"Accept-Encoding": "identity"})

    assert response.status_code == 200 and response.get_data() == b"\xef\xbb\xbfabcdef"


def test_large_download_gives_up_after_the_queue(
    client: FlaskClient, large: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATOS_COLA_ESPERA_S", 1)
    monkeypatch.setattr(datos_download_slots, "POLL_S", 0.01)
    held = datos_download_slots.acquire("127.0.0.1")

    response = client.get("/datos/productos/csv")

    assert held and response.status_code == 429 and response.headers["Retry-After"] == "60"
    held.close()


def test_large_download_waits_when_clickhouse_is_busy(
    client: FlaskClient, large: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def open_stream(sql: str, parameters: dict, visitor: str, delimiter: str = ",") -> FakeStream:
        calls.append(1)
        if len(calls) <= 2:
            raise DatabaseError("Code: 202. TOO_MANY_SIMULTANEOUS_QUERIES")
        return large["stream"]

    monkeypatch.setattr(settings, "DATOS_COLA_ESPERA_S", 30)
    monkeypatch.setattr(datos_download_repository, "open_stream", open_stream)
    monkeypatch.setattr(datos_repository.time, "sleep", lambda seconds: None)

    response = client.get("/datos/productos/csv", headers={"Accept-Encoding": "identity"})

    assert response.status_code == 200 and response.get_data() == b"\xef\xbb\xbfabcdef" and len(calls) == 3
    assert datos_download_slots.acquire("127.0.0.1")  # the slot is free again


def test_large_download_refused_at_once_when_the_queue_is_full(
    client: FlaskClient, large: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATOS_COLA_ESPERA_S", 120)
    monkeypatch.setattr(settings, "DATOS_COLA_MAX_POR_IP", 1)  # the running one of the IP fills it
    held = datos_download_slots.acquire("127.0.0.1")

    started = time.monotonic()
    response = client.get("/datos/productos/csv")

    assert held and response.status_code == 429 and response.headers["Retry-After"] == "60"
    assert time.monotonic() - started < 2
    held.close()


@pytest.mark.parametrize("parts,status", [([], 503), (gzip_parts(b"abc")[:1], 200)])
def test_failed_large_download_frees_its_slot(client: FlaskClient, large: dict, parts: list, status: int) -> None:
    large["stream"] = FakeStream(parts, error=DatabaseError("Code: 159. TIMEOUT_EXCEEDED"))

    try:
        response = client.get("/datos/productos/csv")
        response.get_data()
        assert response.status_code == status
    except DatabaseError:
        assert parts  # cut in the middle: the answer cannot end well

    assert large["stream"].closed_by == "close"
    assert datos_download_slots.acquire("127.0.0.1")


def test_csv_estimate(client: FlaskClient, kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch) -> None:
    kahi.total = 20_000
    monkeypatch.setattr(datos_repository, "get_sample_ids", lambda *args: IDS)

    body = client.get("/datos/productos/csv/estimar?fields=doi").get_json()

    assert body["total"] == 20_000 and body["max"] == 10_000 and body["grande"] is True
    assert body["bytes_estimados"] > 20_000 and body["max_bytes"] == 300_000_000


def test_detail_with_slashes_in_the_id(client: FlaskClient, kahi: FakeKahi) -> None:
    body = client.get("/datos/productos/detalle", query_string={"id": IDS[0]}).get_json()

    assert body["data"]["work_id"] == IDS[0] and body["meta"] == {"load_id": "load-1"}
    assert body["detalle"]["work_abstracts"] == [{"abstract": "Hola", "lang": "es"}]
    assert body["detalle"]["work_topics"][0]["field_name"] == "Campo"
    assert set(body["detalle"]) == {
        "work_titles",
        "work_abstracts",
        "work_authors",
        "work_author_affiliations",
        "work_types",
        "work_topics",
        "work_external_ids",
    }


def test_detail_not_found(client: FlaskClient, kahi: FakeKahi) -> None:
    response = client.get("/datos/productos/detalle?id=none")

    assert response.status_code == 404 and response.get_json()["tipo"] == "validacion"


@pytest.mark.parametrize(
    "error,status,tipo",
    [
        (DatabaseError("Received ClickHouse exception, Code: 241. MEMORY_LIMIT_EXCEEDED"), 503, "pesada"),
        (OperationalError("Code: 159. TIMEOUT_EXCEEDED"), 503, "pesada"),
        (DatabaseError("Code: 201. QUOTA_EXCEEDED"), 429, "limite"),
        (OperationalError("connection refused"), 503, "servidor"),
        (DatabaseError("Code: 60. UNKNOWN_TABLE secret-detail"), 500, "servidor"),
        (RuntimeError("secret-detail"), 500, "servidor"),
    ],
)
def test_clickhouse_errors(client: FlaskClient, kahi: FakeKahi, error: Exception, status: int, tipo: str) -> None:
    kahi.error = error

    response = client.get("/datos/productos")

    assert response.status_code == status and response.get_json()["tipo"] == tipo
    assert "secret-detail" not in response.get_data(as_text=True)


def test_limit_per_visitor_counts_only_what_misses_the_cache(
    client: FlaskClient, kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(datos_rate_limiter, "MAX_REQUESTS", 2)
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", "127.0.0.1")
    visitor = {"X-Forwarded-For": "203.0.113.7"}
    for url in ("/datos/version", "/datos/catalogo", "/datos/productos", "/datos/productos", "/datos/productos"):
        assert client.get(url, headers=visitor).status_code == 200
    # several counts in one call are one request
    url = "/datos/productos/conteos?by=year_published,oa_status,data_sources"
    assert client.get(url, headers=visitor).status_code == 200

    limited = client.get("/datos/productos?page=2", headers=visitor)

    assert limited.status_code == 429 and limited.get_json()["tipo"] == "limite"
    assert int(limited.headers["Retry-After"]) > 0
    assert client.get("/datos/productos", headers=visitor).status_code == 200  # cached
    assert client.get(url, headers=visitor).status_code == 200
    assert client.get("/datos/productos?page=2", headers={"X-Forwarded-For": "203.0.113.8"}).status_code == 200
    assert kahi.visitors <= {"203.0.113.7", "203.0.113.8"}


THEMES = [theme["id"] for theme in get_catalog()["temas"]]


@pytest.mark.parametrize("theme_id", THEMES)
def test_every_theme_of_the_catalog(client: FlaskClient, kahi: FakeKahi, small: dict, theme_id: str) -> None:
    theme = next(theme for theme in get_catalog()["temas"] if theme["id"] == theme_id)

    body = client.get(f"/datos/{theme_id}").get_json()

    assert all({"title", theme["clave"]} <= set(row) for row in body["data"])
    assert not any("origen" in column and column["col"] in body["data"][0] for column in theme["columnas"])
    assert client.get(f"/datos/{theme_id}/csv?fields=title").status_code == 200
    assert f"`{theme['clave']}`" in small["sql"]
    facets = [column["col"] for column in theme["columnas"] if column["facetas"]]
    if len(facets) > 1:
        counts = client.get(f"/datos/{theme_id}/conteos?by={','.join(facets[:6])}").get_json()
        assert set(counts["facetas"]) == set(facets[:6])
    detail = client.get(f"/datos/{theme_id}/detalle", query_string={"id": IDS[1]}).get_json()
    assert set(detail["detalle"]) == {section["tabla"] for section in theme["detalle"]}
    assert "title" in detail["data"]
    for section in theme["detalle"]:
        called = kahi.sections[section["tabla"]]
        assert called["sources"] == section.get("fuentes_permitidas")
        assert called["excluded"] == section.get("fuentes_excluidas")
        assert called["patterns"] == section.get("patrones_permitidos")
        assert called["limit"] == section.get("max_filas", datos_service.DETAIL_ROWS) + 1  # one more, to know it is cut
        assert "id_parts" not in called["columns"]


def test_counts_of_a_child_table_column(client: FlaskClient, kahi: FakeKahi) -> None:
    body = client.get("/datos/afiliaciones/conteos?by=type").get_json()

    assert body == {"by": "type", "groups": [{"value": "group", "count": 2}], "truncado": False}
    assert "child_groups:affiliation_types" in kahi.calls


def test_detail_links_by_the_name_of_the_target_key(client: FlaskClient, kahi: FakeKahi) -> None:
    detail = client.get("/datos/proyectos/detalle", query_string={"id": IDS[1]}).get_json()["detalle"]

    assert detail["project_groups"] == [{"group_id": "G1", "name": "Grupo"}]
    assert kahi.sections["project_external_ids"]["sources"] == ["codigo", "scienti", "minciencias"]


def test_long_numbers_in_names_never_leave(client: FlaskClient, kahi: FakeKahi) -> None:
    rows = client.get("/datos/personas?fields=full_name").get_json()["data"]
    csv_text = client.get("/datos/personas/csv").get_data(as_text=True)
    detail = client.get("/datos/personas/detalle", query_string={"id": IDS[1]}).get_data(as_text=True)
    applicants = client.get("/datos/patentes/detalle", query_string={"id": IDS[1]}).get_json()["detalle"]

    assert rows[0] == {"title": "Ana Prueba", "person_id": IDS[0], "full_name": "Ana Prueba"}
    assert "12345678" not in csv_text and "12345678" not in detail
    assert applicants["patent_applicants"][0]["name"] == "Ana Prueba"
    event = client.get("/datos/eventos/detalle", query_string={"id": IDS[1]}).get_json()["detalle"]
    assert event["event_authors"][0]["full_name"] == "Ana Prueba"


def test_each_facet_ignores_only_its_own_filter(client: FlaskClient, kahi: FakeKahi) -> None:
    url = "/datos/productos/conteos?by=year_published,oa_status&year_published__gte=2000&year_published__lte=2001"

    assert client.get(url + "&oa_status=gold").status_code == 200

    assert kahi.facet_filters == {
        "year_published": ["oa_status:in"],
        "oa_status": ["year_published:gte", "year_published:lte"],
    }


def test_facet_of_a_child_table_ignores_its_own_filter(client: FlaskClient, kahi: FakeKahi) -> None:
    client.get("/datos/afiliaciones/conteos?by=type,status&type=group")

    assert kahi.facet_filters == {"type": [], "status": ["type:in"]}


def test_single_column_ignores_its_own_filter(client: FlaskClient, kahi: FakeKahi) -> None:
    client.get("/datos/productos/conteos?by=oa_status&oa_status=gold&year_published__gte=2000")

    assert kahi.facet_filters == {"oa_status": ["year_published:gte"]}


@pytest.mark.parametrize("theme_id", ["productos", "personas"])
def test_location_filters_but_has_no_facet(client: FlaskClient, kahi: FakeKahi, theme_id: str) -> None:
    assert client.get(f"/datos/{theme_id}?city=Cali&state=Antioquia").status_code == 200
    assert client.get(f"/datos/{theme_id}/conteos?by=city").status_code == 400


def test_csv_separator_and_file_name(client: FlaskClient, small: dict) -> None:
    client.get("/datos/productos/csv?fields=doi&sep=punto_y_coma", headers={"Accept-Encoding": "identity"}).get_data()

    assert small["delimiter"] == ";"
    assert client.get("/datos/productos/csv?sep=tab").status_code == 400
    response = client.get(
        "/datos/productos/csv?sep=punto_y_coma&year_published=2020", headers={"Accept-Encoding": "identity"}
    )
    name = response.headers["Content-Disposition"]
    response.get_data()
    assert name == "attachment; filename=impactu_productos_year_published-2020_2026-11-20.csv"


@pytest.fixture
def related(kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    """A related table of Productos with a fake ClickHouse: its rows, its sample and its stream."""
    state: dict = {"total": 40, "stream": FakeStream(gzip_parts(b"work_id,position\r\n1,0\r\n")), "slots": 0}
    monkeypatch.setattr(datos_download_slots, "FOLDER", tmp_path)
    monkeypatch.setattr(datos_repository, "get_related_count", lambda *args: state["total"])
    monkeypatch.setattr(
        datos_repository,
        "get_rows_raw",
        lambda sql, parameters, visitor: [
            {"work_id": "w1", "position": 0, "person_id": "p", "full_name": "Ana", "role": None}
        ]
        * 3,
    )

    def open_stream(sql: str, parameters: dict, visitor: str, delimiter: str = ",") -> FakeStream:
        state.update(sql=sql, delimiter=delimiter, held=datos_download_slots.acquire("203.0.113.9"))
        return state["stream"]

    monkeypatch.setattr(datos_download_repository, "open_stream", open_stream)
    return state


def test_related_table_download(client: FlaskClient, related: dict) -> None:
    response = client.get("/datos/productos/csv?tabla=work_authors&year_published=2020&sep=punto_y_coma")

    assert response.status_code == 200
    assert response.data == b"\xef\xbb\xbfwork_id,position\r\n1,0\r\n"  # no Accept-Encoding: not compressed
    assert response.headers["Content-Disposition"] == (
        "attachment; filename=impactu_productos_work_authors_year_published-2020_2026-11-20.csv"
    )
    assert related["delimiter"] == ";" and "FROM `work_authors` AS c" in related["sql"]
    assert related["held"]  # a small file takes no slot of the large ones: the visitor could take a slot meanwhile
    related["held"].close()


def test_large_related_table_takes_a_slot(client: FlaskClient, related: dict) -> None:
    related["total"] = 50_000
    held = datos_download_slots.acquire("127.0.0.1")

    response = client.get("/datos/productos/csv?tabla=work_authors")

    assert held and response.status_code == 429 and response.get_json()["tipo"] == "limite"
    held.close()


@pytest.mark.parametrize("table", ["work_abstracts", "nada"])
def test_related_table_not_downloadable(client: FlaskClient, related: dict, table: str) -> None:
    for path in ("csv", "csv/estimar"):
        response = client.get(f"/datos/productos/{path}?tabla={table}")
        assert response.status_code == 400 and response.get_json()["tipo"] == "validacion"


def test_related_table_over_the_row_limit(client: FlaskClient, related: dict) -> None:
    related["total"] = 3_000_001

    response = client.get("/datos/productos/csv?tabla=work_authors")

    assert response.status_code == 400
    assert response.get_json()["total"] == 3_000_001 and response.get_json()["max"] == 1_000_000
    assert "sql" not in related


def test_download_over_the_size_limit(client: FlaskClient, related: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    related["total"] = 900_000  # the fake sample rows are about 15 bytes each: 13 MB
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_BYTES", 10_000_000)

    response = client.get("/datos/productos/csv?tabla=work_authors")

    body = response.get_json()
    assert response.status_code == 400 and body["total"] == 900_000 and body["max"] == 1_000_000
    assert body["bytes_estimados"] > 10_000_000 and body["max_bytes"] == 10_000_000
    assert "sql" not in related


def test_theme_download_over_the_size_limit(
    client: FlaskClient, kahi: FakeKahi, large: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_BYTES", 1_000)

    response = client.get("/datos/productos/csv")

    assert response.status_code == 400 and response.get_json()["bytes_estimados"] > 1_000
    assert "sql" not in large


def test_related_table_estimate(client: FlaskClient, related: dict) -> None:
    related["total"] = 20_000

    body = client.get("/datos/productos/csv/estimar?tabla=work_authors&sep=punto_y_coma").get_json()

    assert body["total"] == 20_000 and body["max"] == 1_000_000 and body["grande"] is True
    assert body["bytes_estimados"] > 20_000 * 10 and body["max_bytes"] == 300_000_000


def test_limits_never_go_above_what_the_viewer_user_can_read(
    client: FlaskClient, related: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_ROWS_HIJAS", 5_000_000)
    related["total"] = 3_249_281

    response = client.get("/datos/productos/csv?tabla=work_authors")

    assert response.status_code == 400
    assert response.get_json()["total"] == 3_249_281 and response.get_json()["max"] == 1_000_000
    assert "sql" not in related
    estimate = client.get("/datos/productos/csv/estimar?tabla=work_authors").get_json()
    assert estimate["max"] == 1_000_000


def test_a_downloads_user_uses_the_configured_limits(
    client: FlaskClient, related: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "KAHI_CH_DESCARGAS_USER", "descargas")
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_ROWS_HIJAS", 5_000_000)
    related["total"] = 3_249_281

    estimate = client.get("/datos/productos/csv/estimar?tabla=work_authors").get_json()

    assert estimate["max"] == 5_000_000 and estimate["total"] == 3_249_281


def test_detail_is_cut_and_not_cached(client: FlaskClient, kahi: FakeKahi) -> None:
    kahi.cut = True
    url = "/datos/productos/detalle"

    first = client.get(url, query_string={"id": IDS[1]}).get_json()
    client.get(url, query_string={"id": IDS[1]})

    assert len(first["detalle"]["work_authors"]) == datos_service.DETAIL_ROWS
    assert first["truncado"] == {"work_authors": {"total": 12_345, "mostradas": datos_service.DETAIL_ROWS}}
    assert kahi.calls.count("section:work_authors") == 2  # the second call did not come from the cache


def test_busy_clickhouse_is_a_503_with_a_short_wait(
    client: FlaskClient, kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(*args: Any, **kwargs: Any) -> int:
        raise DatabaseError("Code: 202. DB::Exception: Too many simultaneous queries (TOO_MANY_SIMULTANEOUS_QUERIES)")

    monkeypatch.setattr(datos_repository, "get_count", busy)

    response = client.get("/datos/productos?year_published=2020")

    assert response.status_code == 503 and response.get_json()["tipo"] == "servidor"
    assert response.headers["Retry-After"] == "5"


@pytest.fixture
def parts(kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch) -> dict:
    """/descargas: totals and rows per year of each file, from a fake ClickHouse."""
    state: dict = {"theme_total": 300, "related_total": 3_000}
    kahi.total = 300
    monkeypatch.setattr(datos_repository, "get_sample_ids", lambda *args: IDS)
    monkeypatch.setattr(datos_repository, "get_related_count", lambda *args: state["related_total"])
    monkeypatch.setattr(
        datos_repository,
        "get_rows_raw",
        lambda sql, parameters, visitor: [
            {"work_id": "w1", "position": 0, "person_id": "p", "full_name": "Ana", "role": None}
        ]
        * 3,
    )
    state["groups"] = [
        {"value": 2020, "count": 1_000},
        {"value": 2021, "count": 1_000},
        {"value": 2022, "count": 900},
        {"value": None, "count": 100},
    ]
    monkeypatch.setattr(datos_repository, "get_related_groups", lambda *args: state["groups"])
    return state


def test_downloads_one_part_per_file(client: FlaskClient, kahi: FakeKahi, parts: dict) -> None:
    parts["related_total"] = 3_000  # DATOS_CSV_MAX_ROWS_HIJAS is 1.000.000 here
    body = client.get(
        "/datos/productos/descargas?city=Medell%C3%ADn&year_published__gte=2016", headers={"Host": "api.test"}
    ).get_json()

    names = [item["tabla"] for item in body["archivos"]]
    assert names[0] == "works" and "work_authors" in names and "work_abstracts" not in names  # only downloadable files
    works = body["archivos"][0]
    assert works["clave_padre"] is None and works["etiqueta"] == "Productos" and works["filas"] == 300
    assert len(works["partes"]) == 1
    assert (
        works["partes"][0]["url_csv"]
        == "http://api.test/datos/productos/csv?city=Medell%C3%ADn&year_published__gte=2016"
    )
    assert works["partes"][0]["url_csv_excel"].endswith("&sep=punto_y_coma")
    authors = next(item for item in body["archivos"] if item["tabla"] == "work_authors")
    assert authors["clave_padre"] == "work_id" and authors["partes"][0]["url_csv"].endswith("&tabla=work_authors")
    assert {"desde": "work_authors.work_id", "hacia": "productos.work_id", "cardinalidad": "muchos-a-uno"} in body[
        "relaciones"
    ]
    assert {"desde": "work_authors.person_id", "hacia": "personas.person_id", "cardinalidad": "muchos-a-uno"} in body[
        "relaciones"
    ]
    assert body["fecha_corte"] == "2026-11-20" and body["licencia"]["nombre"] == "CC BY 4.0"
    assert "Table.Combine" in body["power_query"] and "pd.concat" in body["python"]
    assert "2026-11-20" in body["licencia"]["atribucion"]


def test_downloads_split_by_year(
    client: FlaskClient, kahi: FakeKahi, parts: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_ROWS_HIJAS", 1_500)
    parts["related_total"] = 3_000
    body = client.get("/datos/productos/descargas?city=Cali&year_published__gte=2010&sort=-year_published").get_json()

    authors = next(item for item in body["archivos"] if item["tabla"] == "work_authors")
    assert [(p["desde"], p["hasta"], p["filas"]) for p in authors["partes"]] == [
        (2020, 2020, 1_000),
        (2021, 2021, 1_000),
        (2022, 2022, 900),
        (None, None, 100),
    ]
    assert sum(p["filas"] for p in authors["partes"]) == 3_000
    assert "year_published__gte=2020&year_published__lte=2020&tabla=work_authors" in authors["partes"][0]["url_csv"]
    assert "year_published=__null__&tabla=work_authors" in authors["partes"][-1]["url_csv"]
    assert "sort=" not in authors["partes"][0]["url_csv"]  # sort and fields are for the file of the theme only
    works = body["archivos"][0]
    assert "sort=-year_published" in works["partes"][0]["url_csv"]


def test_downloads_theme_without_year_gives_a_suggestion(
    client: FlaskClient, kahi: FakeKahi, parts: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATOS_CSV_MAX_ROWS", 100)
    kahi.total = 500

    body = client.get("/datos/personas/descargas").get_json()

    assert body["archivos"][0]["partes"] == [] and "agrega filtros" in body["archivos"][0]["sugerencia"]


def test_downloads_public_url_and_invalid_parameters(
    client: FlaskClient, kahi: FakeKahi, parts: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATOS_API_PUBLIC_URL", "https://api.dev.example/")

    body = client.get("/datos/productos/descargas").get_json()

    assert body["archivos"][0]["partes"][0]["url_csv"].startswith("https://api.dev.example/datos/productos/csv")
    assert client.get("/datos/productos/descargas?tabla=work_authors").status_code == 400
    assert client.get("/datos/productos/descargas?sep=coma").status_code == 400
    assert client.get("/datos/inexistente/descargas").status_code == 400


def test_downloads_only_the_chosen_tables(client: FlaskClient, kahi: FakeKahi, parts: dict) -> None:
    """B47: `tablas=a,b` keeps those files, in the order of the catalog; the scripts and the URLs carry only them."""
    body = client.get("/datos/productos/descargas?city=Cali&tablas=work_authors,works,work_authors").get_json()

    assert [item["tabla"] for item in body["archivos"]] == ["works", "work_authors"]
    assert "tablas" not in body["filtros"] and "tablas" not in body["archivos"][0]["partes"][0]["url_csv"]
    assert "work_types" not in body["power_query"] and "work_authors" in body["power_query"]
    assert "work_types" not in body["python"]
    related = client.get("/datos/productos/descargas?tablas=work_types").get_json()
    assert [item["tabla"] for item in related["archivos"]] == ["work_types"]
    assert len(client.get("/datos/productos/descargas").get_json()["archivos"]) > 2  # without `tablas`, every file
    assert len(client.get("/datos/productos/descargas?tablas=").get_json()["archivos"]) > 2
    for wrong in ("tablas=persons", "tablas=work_abstracts", "tablas=work_authors&tablas=works"):
        assert (
            client.get("/datos/productos/descargas?" + wrong).status_code == 400
        )  # not a file / not downloadable / repeated


def test_downloads_are_cached(client: FlaskClient, kahi: FakeKahi, parts: dict) -> None:
    client.get("/datos/productos/descargas?city=Cali")
    calls = len(kahi.calls)

    client.get("/datos/productos/descargas?city=Cali")

    assert len(kahi.calls) == calls


def test_interface_parameters_are_ignored(client: FlaskClient, kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch) -> None:
    """B39 (D-068): what the viewer puts in its URL only for the interface does not give 400 and is not in the cache key."""
    monkeypatch.setattr(settings, "DATOS_UI_PARAMS", "detalle, panel")
    first = client.get("/datos/productos?year_published=2020&max=10")
    calls = len(kahi.calls)

    second = client.get("/datos/productos?year_published=2020&max=10&detalle=w1&panel=abierto")

    assert first.status_code == second.status_code == 200 and first.get_json() == second.get_json()
    assert len(kahi.calls) == calls  # the same cache entry
    assert client.get("/datos/productos?year_published=2020&otro=1").status_code == 400  # not a list of «anything»


def test_interface_parameters_are_not_in_the_download_urls(client: FlaskClient, kahi: FakeKahi, parts: dict) -> None:
    body = client.get("/datos/productos/descargas?year_published=2020&detalle=w1").get_json()

    assert "detalle" not in body["archivos"][0]["partes"][0]["url_csv"] and "detalle" not in body["filtros"]


def _keep(seen: list, item: object, result: Any) -> Any:
    """Remember what the fake received and answer with `result` (a lambda cannot do both)."""
    seen.append(item)
    return result


def test_paging_of_the_list_does_not_break_downloads(
    client: FlaskClient, kahi: FakeKahi, parts: dict, small: dict
) -> None:
    """B44: the button of the viewer carries the `page` and `max` of the list; /descargas, /csv and /csv/estimar ignore them."""
    paging = "&page=2&max=50"
    body = client.get("/datos/productos/descargas?year_published=2020" + paging).get_json()

    for name in ("page", "max"):
        assert name not in body["filtros"] and name not in body["archivos"][0]["partes"][0]["url_csv"]
    assert client.get("/datos/productos/csv/estimar?year_published=2020" + paging).status_code == 200
    assert client.get("/datos/productos/csv?year_published=2020" + paging).status_code == 200
    assert (
        client.get("/datos/productos?year_published=2020&max=10").get_json()["meta"]["max"] == 10
    )  # the list uses them


def test_escaped_comma_in_a_value(client: FlaskClient, kahi: FakeKahi, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    monkeypatch.setattr(datos_repository, "get_count", lambda table, conditions, visitor: _keep(seen, conditions, 1))

    response = client.get("/datos/productos", query_string={"city": "Bogotá\\, D.C."})

    assert response.status_code == 200
    assert seen[0][0].values == ("Bogotá, D.C.",)
