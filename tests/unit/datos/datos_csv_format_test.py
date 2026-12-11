"""CSV para Excel: BOM, separador y tablas relacionadas (B16)."""

import pytest

from quyca.constants.datos_catalog import get_theme
from quyca.exceptions import DatosException
from quyca.files import tabular_writer_exporter
from quyca.repositories import datos_download_repository
from quyca.validators import datos_validator
from quyca.validators.datos_validator import Condition


def test_write_csv_bom_and_delimiter() -> None:
    text = "".join(tabular_writer_exporter.write_csv([{"a": "x;y", "b": 1}], ["a", "b"], ";", bom=True))

    assert text == '﻿a;b\r\n"x;y";1\r\n'
    assert "".join(tabular_writer_exporter.write_csv([{"a": 1}], ["a"])) == "a\r\n1\r\n"


@pytest.mark.parametrize("raw,expected", [(None, ","), ("", ","), ("coma", ","), ("punto_y_coma", ";")])
def test_separator(raw: str | None, expected: str) -> None:
    assert datos_validator.validate_separator(raw) == expected


def test_invalid_separator() -> None:
    with pytest.raises(DatosException) as error:
        datos_validator.validate_separator("tab")

    assert error.value.status == 400


def test_related_table_must_be_downloadable() -> None:
    theme = get_theme("productos")

    assert datos_validator.validate_related_table(theme, None) is None
    assert datos_validator.validate_related_table(theme, "work_authors")["por"] == "work_id"
    for name in ("work_titles", "work_abstracts", "works", "work_references"):  # not downloadable, or not a section
        with pytest.raises(DatosException):
            datos_validator.validate_related_table(theme, name)


def test_related_sql_key_first_linked_columns_and_rules() -> None:
    theme = get_theme("productos")
    section = next(item for item in theme["detalle"] if item["tabla"] == "work_topics")
    condition = Condition("year_published", "in", "entero", (2020,))

    sql, parameters = datos_download_repository.build_related_sql(section, "works", "work_id", [condition])

    assert "FROM `work_topics` AS c LEFT JOIN `topics` AS l ON l.`topic_id` = c.`topic_id`" in sql
    assert "WHERE c.`work_id` IN (SELECT `work_id` FROM `works` WHERE `year_published` IN {p0:Array(Int64)})" in sql
    assert sql.index("AS `work_id`") < sql.index("AS `topic_id`") < sql.index("AS `name`")
    assert [name for name, *_ in datos_download_repository.related_columns(section)] == [
        "work_id", "topic_id", "score", "is_primary", "name", "field_name", "domain_name",
    ]  # fmt: skip
    assert "{line_breaks:String}" in sql and parameters["p0"] == [2020] and parameters["line_breaks"]


def test_related_sql_keeps_the_source_rules_and_the_name_rule() -> None:
    theme = get_theme("personas")
    section = next(item for item in theme["detalle"] if item["tabla"] == "person_external_ids")

    sql, parameters = datos_download_repository.build_related_sql(section, "person", "person_id", [])

    assert "c.`source` IN {sources:Array(String)}" in sql
    assert parameters["sources"] == section["fuentes_permitidas"] and "id_parts" not in sql
    theme = get_theme("productos")
    authors = next(item for item in theme["detalle"] if item["tabla"] == "work_authors")
    sql, _ = datos_download_repository.build_related_sql(authors, "works", "work_id", [])
    assert "long_number" in sql  # full_name goes through the long-number rule
    assert "ORDER BY c0, c1" in sql  # key, then position


def test_related_sql_sample_has_a_limit() -> None:
    section = next(item for item in get_theme("productos")["detalle"] if item["tabla"] == "work_types")

    sql, parameters = datos_download_repository.build_related_sql(section, "works", "work_id", [], sample=200)

    assert sql.endswith("LIMIT {sample_rows:UInt32}") and parameters["sample_rows"] == 200
