"""The queries carry the visitor and wait for a free slot."""

from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from quyca.clients import kahi_clickhouse
from quyca.repositories import datos_repository


class FakeResult:
    column_names = ("total",)
    result_rows = [(7,)]


class FakeClient:
    def __init__(self, failures: int, message: str) -> None:
        self.failures = failures
        self.message = message
        self.headers: list[dict] = []

    def query(self, sql: str, parameters: dict, transport_settings: dict) -> Any:
        self.headers.append(transport_settings)
        if len(self.headers) <= self.failures:
            raise DatabaseError(self.message)
        return FakeResult()


@pytest.mark.parametrize(
    "failures,message,calls",
    [(0, "", 1), (2, "Code: 202. TOO_MANY_SIMULTANEOUS_QUERIES", 3)],
)
def test_query_waits_for_a_slot(monkeypatch: pytest.MonkeyPatch, failures: int, message: str, calls: int) -> None:
    client = FakeClient(failures, message)
    monkeypatch.setattr(kahi_clickhouse, "get_client", lambda: client)
    monkeypatch.setattr(datos_repository.time, "sleep", lambda seconds: None)

    assert datos_repository.get_count("works", [], "1.2.3.4") == 7
    assert client.headers == [{"X-ClickHouse-Quota": "1.2.3.4"}] * calls


class FakeClock:
    """A clock that moves only when the code sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_query_gives_up_on_another_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(99, "Code: 241. MEMORY_LIMIT_EXCEEDED")
    monkeypatch.setattr(kahi_clickhouse, "get_client", lambda: client)
    monkeypatch.setattr(datos_repository.time, "sleep", lambda seconds: None)

    with pytest.raises(DatabaseError):
        datos_repository.get_count("works", [], "1.2.3.4")
    assert len(client.headers) == 1


def test_query_queues_until_the_wait_runs_out(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    client = FakeClient(99, "TOO_MANY_SIMULTANEOUS_QUERIES")
    monkeypatch.setattr(kahi_clickhouse, "get_client", lambda: client)
    monkeypatch.setattr(datos_repository.time, "sleep", clock.sleep)
    monkeypatch.setattr(datos_repository.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(datos_repository.settings, "DATOS_COLA_ESPERA_S", 10)

    with pytest.raises(DatabaseError):
        datos_repository.get_count("works", [], "1.2.3.4")
    assert sum(clock.slept) == pytest.approx(10)
    assert clock.slept[:4] == [0.2, 0.5, 1.0, 1.0]
    assert len(client.headers) == len(clock.slept) + 1


def test_query_runs_when_a_slot_frees_late(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    client = FakeClient(12, "Code: 202. TOO_MANY_SIMULTANEOUS_QUERIES")  # more tries than the old 3 waits
    monkeypatch.setattr(kahi_clickhouse, "get_client", lambda: client)
    monkeypatch.setattr(datos_repository.time, "sleep", clock.sleep)
    monkeypatch.setattr(datos_repository.time, "monotonic", clock.monotonic)

    assert datos_repository.get_count("works", [], "1.2.3.4") == 7
    assert len(client.headers) == 13


def _keep(seen: list, item: object, result: Any) -> Any:
    """Remember what the fake received and answer with `result` (a lambda cannot do both)."""
    seen.append(item)
    return result


def test_sources_of_a_detail_section_are_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple] = []
    monkeypatch.setattr(datos_repository, "_query", lambda sql, parameters, visitor: _keep(seen, (sql, parameters), []))

    datos_repository.get_section("t", "k", ["source"], "1", "`source`", "v", sources=["a"], excluded=["nit"])

    sql, parameters = seen[0]
    assert "`source` IN {sources:Array(String)} AND `source` NOT IN {excluded:Array(String)}" in sql
    assert parameters == {"id": "1", "sources": ["a"], "excluded": ["nit"]}


def test_id_patterns_of_a_detail_section_are_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple] = []
    monkeypatch.setattr(datos_repository, "_query", lambda sql, parameters, visitor: _keep(seen, (sql, parameters), []))
    pattern = "^[89][0-9]{8}$"

    datos_repository.get_section("t", "k", ["id"], "1", "`id`", "v", patterns={"nit": pattern})

    sql, parameters = seen[0]
    assert "(`source` != {source0:String} OR match(`id`, {pattern0:String}))" in sql and pattern not in sql
    assert parameters == {"id": "1", "source0": "nit", "pattern0": pattern}


def test_institution_root_rule_skips_groups_faculties_and_departments() -> None:
    from quyca.constants.datos_catalog import ROOT_EXCLUDED_TYPES, get_aliases, get_theme
    from quyca.repositories.datos_repository import build_root_sql

    theme = get_theme("afiliaciones")
    assert theme is not None
    source = get_aliases(theme)["pertenece_a"]

    sql = build_root_sql(theme["tabla"], theme["clave"], source, " AND r.`affiliation_id` IN {ids:Array(String)}")

    assert ROOT_EXCLUDED_TYPES == ("group", "faculty", "department")
    assert (
        "NOT IN (SELECT `affiliation_id` FROM `affiliation_types` WHERE `type` IN {root_excluded:Array(String)})" in sql
    )
    assert "argMax(r.`related_name`, (ifNull(a.`products_count`, 0), r.`related_name`))" in sql
    assert "`related_id`" in sql and "{ids:Array(String)}" in sql


def test_large_download_joins_the_enrichment() -> None:
    from quyca.constants.datos_catalog import get_aliases, get_theme
    from quyca.repositories import datos_download_repository
    from quyca.validators.datos_validator import SortKey

    theme = get_theme("afiliaciones")
    assert theme is not None
    source = get_aliases(theme)["pertenece_a"]
    fields = [("affiliation_id", "id", False), ("name", "texto", False), ("pertenece_a", "texto", False)]

    sql, parameters = datos_download_repository.build_sql(
        theme["tabla"],
        theme["clave"],
        fields,
        ("name", False),
        [],
        [SortKey("affiliation_id", False)],
        {"pertenece_a": source},
    )

    assert "e2.value AS c2" in sql and "LEFT JOIN (SELECT r.`affiliation_id` AS id" in sql
    assert "`pertenece_a`" in sql.split(" FROM (SELECT")[0]  # the cell, not a column read from the table
    assert "t.`pertenece_a`" not in sql
    assert parameters["root_excluded"] == ["group", "faculty", "department"]


def test_suggestions_are_one_query_with_the_enrichment_joined() -> None:
    from quyca.constants.datos_catalog import get_aliases, get_selector, get_theme
    from quyca.repositories.datos_repository import build_suggest_sql
    from quyca.validators import datos_validator

    theme = get_theme("afiliaciones")
    assert theme is not None
    selector = get_selector("afiliaciones")
    assert selector is not None
    conditions = datos_validator.validate_suggestion("afiliaciones", {"q": ["medicina"], "variante": ["1"]})[2][
        "conditions"
    ]
    sort = datos_validator.validate_sort(theme, selector["orden"])

    sql, parameters = build_suggest_sql(
        theme["tabla"],
        theme["clave"],
        ["name", "pertenece_a", "products_count"],
        sort,
        conditions,
        None,
        {"pertenece_a": get_aliases(theme)["pertenece_a"]},
        20,
    )

    assert sql.count("SELECT") >= 3 and "LIMIT 20" in sql and "LEFT JOIN" in sql
    assert "count()" not in sql.split("LEFT JOIN")[0] and "ORDER BY t.`products_count` DESC NULLS LAST" in sql
    assert "{ids" not in sql and parameters["root_excluded"] == ["group", "faculty", "department"]
    by_ids, by_ids_parameters = build_suggest_sql(theme["tabla"], theme["clave"], ["name"], sort, [], ["a", "b"], {}, 2)
    assert "WHERE `affiliation_id` IN {ids:Array(String)}" in by_ids and by_ids_parameters == {"ids": ["a", "b"]}
