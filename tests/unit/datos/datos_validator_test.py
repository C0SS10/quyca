"""Allow list of the table viewer: only the catalog gets through and values never become SQL."""

from datetime import date

import pytest

from quyca.exceptions import DatosException
from quyca.repositories.datos_repository import build_where
from quyca.validators import datos_validator
from quyca.validators.datos_validator import Condition, SortKey

THEME = datos_validator.validate_theme("productos")
INJECTION = "x'); DROP TABLE works; --"


@pytest.mark.parametrize("theme", ["works", "load_info", "system.users", "productos;--", ""])
def test_unknown_theme(theme: str) -> None:
    with pytest.raises(DatosException):
        datos_validator.validate_theme(theme)


@pytest.mark.parametrize(
    "args",
    [
        {"updated_at": ["x"]},  # column of the table that the catalog does not list
        {"source_name": ["x"]},  # listed, but not filterable
        {"keywords": ["x"]},
        {"doi__gte": ["a"]},  # ranges only where the catalog says so
        {"year_published__eq": ["1"]},
        {"1=1 OR work_id": ["x"]},
        {"work_id` OR 1=1 --": ["x"]},
        {"year_published": ["2020 OR 1=1"]},
        {"year_published": ["9" * 30]},
        {"apc_paid_value_usd__gte": ["nan"]},
        {"date_published__gte": ["2020-01-01"]},  # no longer a filter of Productos (catalog 1.8)
        {"is_open_access": ["true"]},
        {"is_thesis": ["1"]},
        {"work_id": ["a" * 501]},
        {"work_id": [str(number) for number in range(101)]},
        {"year_published__gte": ["2000", "2001"]},
    ],
)
def test_filters_outside_the_allow_list(args: dict) -> None:
    with pytest.raises(DatosException) as error:
        datos_validator.validate_filters(THEME, args, set())
    assert error.value.status == 400 and error.value.tipo == "validacion"


def test_values_travel_as_parameters() -> None:
    conditions = datos_validator.validate_filters(
        THEME, {"source_id": [INJECTION], "oa_status": [INJECTION, "gold"], "data_sources": [INJECTION]}, set()
    )

    where, parameters = build_where(conditions)

    assert INJECTION not in where
    assert "`source_id` IN {p2:Array(String)}" in where
    assert "hasAny(`data_sources`, {p0:Array(String)})" in where
    assert parameters["p2"] == [INJECTION]


def test_null_code_filters_the_empty_values() -> None:
    only_null = build_where(datos_validator.validate_filters(THEME, {"oa_status": ["__null__"]}, set()))
    with_codes = build_where(datos_validator.validate_filters(THEME, {"oa_status": ["__null__", "gold"]}, set()))
    sources = build_where(datos_validator.validate_filters(THEME, {"data_sources": ["__null__"]}, set()))

    assert only_null == (" WHERE `oa_status` IS NULL", {})
    assert with_codes == (
        " WHERE (`oa_status` IN {p0:Array(String)} OR `oa_status` IS NULL)",
        {"p0": ["gold"]},
    )
    assert sources == (" WHERE hasAny(`data_sources`, {p0:Array(String)})", {"p0": ["__null__"]})  # no `valores`


def test_keys_are_not_filters_anymore() -> None:
    for theme_id, key in (("productos", "work_id"), ("personas", "person_id"), ("afiliaciones", "affiliation_id")):
        with pytest.raises(DatosException):
            datos_validator.validate_filters(datos_validator.validate_theme(theme_id), {key: ["x"]}, set())


def test_types_and_ranges() -> None:
    conditions = datos_validator.validate_filters(
        THEME,
        {"year_published__gte": ["2000"], "apc_paid_value_usd__lte": ["1.5"]},
        set(),
    )

    assert conditions == [
        Condition("apc_paid_value_usd", "lte", "decimal", (1.5,)),
        Condition("year_published", "gte", "entero", (2000,)),
    ]
    assert build_where(conditions)[0] == (
        " WHERE `apc_paid_value_usd` <= {p0:Float64} " "AND `year_published` >= {p1:Int64}"
    )


@pytest.mark.parametrize("raw", ["2020-13-01", "0001-01-01", "2020-1-1"])
def test_dates_are_validated(raw: str) -> None:
    projects = datos_validator.validate_theme("proyectos")
    with pytest.raises(DatosException):
        datos_validator.validate_filters(projects, {"date_init__gte": [raw]}, set())
    ok = datos_validator.validate_filters(projects, {"date_init__gte": ["2020-01-31"]}, set())
    assert ok[0].values == (date(2020, 1, 31),)


def test_doi_matches_bare_and_url_forms() -> None:
    assert {"10.1/abc", "https://doi.org/10.1/abc"} <= set(datos_validator.doi_variants(["10.1/ABC"]))


def test_default_sort_ends_with_the_key() -> None:
    assert datos_validator.validate_sort(THEME, None) == [
        SortKey("citations_count_openalex", True),
        SortKey("work_id", False),
    ]
    assert datos_validator.validate_sort(THEME, "-year_published")[-1] == SortKey("work_id", False)


@pytest.mark.parametrize("sort", ["updated_at", "keywords", "work_id; DROP TABLE works", "--work_id", "a,b,c,d,e"])
def test_sort_outside_the_allow_list(sort: str) -> None:
    with pytest.raises(DatosException):
        datos_validator.validate_sort(THEME, sort)


def test_default_fields_are_the_key_and_the_visible_columns() -> None:
    fields = datos_validator.validate_fields(THEME, None)

    assert fields[0] == "work_id"
    visible = [
        column["col"]
        for column in THEME["columnas"]
        if column.get("visible") and not column.get("origen") and column["col"] != "title"
    ]
    assert "year_published" in fields and "title" not in fields
    assert set(fields) == {"work_id", *visible}  # v1.12: every column of the catalog is visible by default
    assert datos_validator.validate_fields(THEME, "title,doi,doi") == ["work_id", "doi"]
    with pytest.raises(DatosException):
        datos_validator.validate_fields(THEME, "doi,updated_at")


@pytest.mark.parametrize(
    "page,size,expected",
    [(None, None, (1, 10)), ("3", "50", (3, 50)), ("1001", "100", (1001, 100)), ("10001", "10", (10001, 10))],
)
def test_paging(page: str | None, size: str | None, expected: tuple[int, int]) -> None:
    assert datos_validator.validate_paging(page, size) == expected


@pytest.mark.parametrize(
    "page,size", [("0", "10"), ("-1", "10"), ("a", "10"), ("1", "15"), ("1002", "100"), ("10002", "10")]
)
def test_paging_rejected(page: str, size: str) -> None:
    with pytest.raises(DatosException):
        datos_validator.validate_paging(page, size)


def test_search_is_a_parameter_without_case() -> None:
    sources = datos_validator.validate_theme("fuentes")

    conditions = datos_validator.validate_filters(sources, {"name__contiene": ["  " + INJECTION + " "]}, set())
    where, parameters = build_where(conditions)

    assert where == " WHERE positionCaseInsensitiveUTF8(`name`, {p0:String}) > 0"
    assert parameters == {"p0": INJECTION}


@pytest.mark.parametrize(
    "theme,args",
    [
        ("fuentes", {"name__contiene": ["ab"]}),
        ("fuentes", {"name__contiene": ["a" * 101]}),
        ("fuentes", {"name__contiene": ["abc", "def"]}),
        ("fuentes", {"name": ["abc"]}),
        ("fuentes", {"publisher_name__contiene": ["abc"]}),
        ("personas", {"full_name__contiene": ["ana 99"]}),
        ("topicos", {"name__gte": ["abc"]}),
    ],
)
def test_search_rejected(theme: str, args: dict) -> None:
    with pytest.raises(DatosException):
        datos_validator.validate_filters(datos_validator.validate_theme(theme), args, set())


def test_child_table_filter_is_a_semi_join() -> None:
    affiliations = datos_validator.validate_theme("afiliaciones")

    where, parameters = build_where(datos_validator.validate_filters(affiliations, {"type": ["group"]}, set()))

    assert where == (
        " WHERE `affiliation_id` IN (SELECT `affiliation_id` FROM `affiliation_types` "
        "WHERE `type` IN {p0:Array(String)})"
    )
    assert parameters == {"p0": ["group"]}


def test_default_order_may_have_more_columns_than_the_visitor_can_ask() -> None:
    topics = datos_validator.validate_theme("topicos")

    assert [key.column for key in datos_validator.validate_sort(topics, None)] == [
        "domain_name",
        "field_name",
        "subfield_name",
        "name",
        "topic_id",
    ]
    with pytest.raises(DatosException):
        datos_validator.validate_sort(topics, "domain_name,field_name,subfield_name,name")


def test_facets() -> None:
    affiliations = datos_validator.validate_theme("afiliaciones")

    assert [column["col"] for column in datos_validator.validate_facets(affiliations, "type, status,type")] == [
        "type",
        "status",
    ]
    for by in (None, "", "name", "type,name", "a,b,c,d,e,f,g"):
        with pytest.raises(DatosException):
            datos_validator.validate_facets(affiliations, by)


def test_only_ordenable_columns_can_be_sorted_by_the_visitor() -> None:
    events = datos_validator.validate_theme("eventos")

    assert datos_validator.validate_sort(events, None) == [SortKey("event_id", False)]
    for sort in ("author_count", "-author_count", "abstract", "event_id"):
        with pytest.raises(DatosException):
            datos_validator.validate_sort(events, sort)
    with pytest.raises(DatosException):
        datos_validator.validate_filters(events, {"author_count__gte": ["1"]}, set())
    # not measured as fast: filtered, shown, but not `ordenable`
    for sort in ("-citations_count_scholar", "-doi_x", "domain_name"):
        with pytest.raises(DatosException):
            datos_validator.validate_sort(THEME, sort)
    with pytest.raises(DatosException):
        datos_validator.validate_sort(datos_validator.validate_theme("topicos"), "domain_name")
    assert datos_validator.validate_sort(THEME, "-year_published")[0] == SortKey("year_published", True)
    assert datos_validator.validate_sort(THEME, "-citations_count_openalex,year_published")[1] == SortKey(
        "year_published", False
    )


def test_filter_through_a_bridge_table_is_a_double_semi_join() -> None:
    conditions = datos_validator.validate_filters(THEME, {"city": [INJECTION, "Cali"]}, set())

    where, parameters = build_where(conditions)

    assert where == (
        " WHERE `work_id` IN (SELECT `work_id` FROM `work_author_affiliations` WHERE `affiliation_id` IN "
        "(SELECT `affiliation_id` FROM `affiliation_addresses` WHERE `city` IN {p0:Array(String)}))"
    )
    assert parameters == {"p0": sorted([INJECTION, "Cali"])}


@pytest.mark.parametrize("theme", ["productos", "personas"])
def test_location_through_a_bridge_has_no_facet_nor_order(theme: str) -> None:
    catalog_theme = datos_validator.validate_theme(theme)

    for column in ("city", "state"):
        with pytest.raises(DatosException):
            datos_validator.validate_facets(catalog_theme, column)
        with pytest.raises(DatosException):
            datos_validator.validate_sort(catalog_theme, column)


def test_affiliation_filter_includes_dependencies_by_default() -> None:
    conditions = datos_validator.validate_filters(THEME, {"affiliation_id": ["03bp5hc83"]}, set())

    where, parameters = build_where(conditions)

    assert where == (
        " WHERE `work_id` IN (SELECT `work_id` FROM `work_author_affiliations` WHERE "
        "(`affiliation_id` IN {p0:Array(String)} OR `affiliation_id` IN (SELECT `affiliation_id` FROM "
        "`affiliation_relations` WHERE `related_id` IN {p0:Array(String)})))"
    )
    assert parameters == {"p0": ["03bp5hc83"]}


def test_dependencies_can_be_switched_off() -> None:
    args = {"affiliation_id": ["03bp5hc83"], "affiliation_id__dependencias": ["false"]}

    where, _ = build_where(datos_validator.validate_filters(THEME, args, set()))

    assert where == (
        " WHERE `work_id` IN (SELECT `work_id` FROM `work_author_affiliations` WHERE "
        "`affiliation_id` IN {p0:Array(String)})"
    )


@pytest.mark.parametrize(
    "args",
    [
        {"affiliation_id": ["A"], "affiliation_id__dependencias": ["si"]},
        {"affiliation_id": ["A"], "affiliation_id__dependencias": ["true", "false"]},
        {"city": ["Cali"], "city__dependencias": ["true"]},  # the catalog gives no dependencies to this column
        {"nada__dependencias": ["true"]},
    ],
)
def test_dependencies_switch_is_validated(args: dict) -> None:
    with pytest.raises(DatosException):
        datos_validator.validate_filters(THEME, args, set())


def test_dependencies_switch_alone_is_harmless() -> None:
    assert datos_validator.validate_filters(THEME, {"affiliation_id__dependencias": ["false"]}, set()) == []


def test_no_operator_on_a_child_table_column_negates_the_semi_join() -> None:
    theme = datos_validator.validate_theme("afiliaciones")
    args = {"type__no": ["group", "faculty"], "name__contiene": ["antioquia"]}

    where, parameters = build_where(datos_validator.validate_filters(theme, args, set()))

    assert where == (
        " WHERE positionCaseInsensitiveUTF8(`name`, {p0:String}) > 0 AND NOT ifNull((`affiliation_id` IN "
        "(SELECT `affiliation_id` FROM `affiliation_types` WHERE `type` IN {p1:Array(String)})), 0)"
    )
    assert parameters == {"p0": "antioquia", "p1": ["faculty", "group"]}


def test_no_operator_on_plain_columns() -> None:
    where, parameters = build_where(
        datos_validator.validate_filters(THEME, {"data_sources__no": ["scopus"], "oa_status__no": ["closed"]}, set())
    )

    assert where == (
        " WHERE NOT ifNull((hasAny(`data_sources`, {p0:Array(String)})), 0)"
        " AND NOT ifNull((`oa_status` IN {p1:Array(String)}), 0)"
    )
    assert parameters == {"p0": ["scopus"], "p1": ["closed"]}


@pytest.mark.parametrize("args", [{"year_published__no": ["2020"]}, {"title__no": ["x"]}, {"source_name__no": ["x"]}])
def test_no_operator_only_on_list_columns(args: dict) -> None:
    with pytest.raises(DatosException):
        datos_validator.validate_filters(THEME, args, set())


def test_no_and_equal_filters_combine() -> None:
    theme = datos_validator.validate_theme("afiliaciones")
    where, _ = build_where(datos_validator.validate_filters(theme, {"type": ["group"], "type__no": ["faculty"]}, set()))
    assert where.count("`affiliation_types`") == 2 and "NOT ifNull" in where


def test_enrichment_alias_is_a_field_but_not_a_filter_nor_a_sort_key() -> None:
    theme = datos_validator.validate_theme("afiliaciones")

    assert datos_validator.validate_fields(theme, "affiliation_id,name,pertenece_a") == [
        "affiliation_id",
        "name",
        "pertenece_a",
    ]
    assert "pertenece_a" not in datos_validator.validate_fields(theme, None)
    with pytest.raises(DatosException):
        datos_validator.validate_filters(theme, {"pertenece_a": ["x"]}, set())
    with pytest.raises(DatosException):
        datos_validator.validate_sort(theme, "pertenece_a")
    with pytest.raises(DatosException):
        datos_validator.validate_fields(datos_validator.validate_theme("productos"), "pertenece_a")


def test_suggestions_of_a_variant_use_its_filters() -> None:
    theme, selector, query = datos_validator.validate_suggestion("afiliaciones", {"q": ["medicina"], "variante": ["0"]})

    where, parameters = build_where(query["conditions"])

    assert theme["id"] == "afiliaciones" and selector["texto"] == "name" and query["ids"] is None
    assert where.startswith(" WHERE positionCaseInsensitiveUTF8(`name`, {p0:String}) > 0 AND NOT ifNull(")
    assert parameters["p0"] == "medicina" and parameters["p1"] == ["department", "faculty", "group"]
    faculties = datos_validator.validate_suggestion("afiliaciones", {"q": ["medicina"], "variante": ["1"]})[2]
    assert parameters != build_where(faculties["conditions"])[1]


def test_suggestions_by_ids() -> None:
    query = datos_validator.validate_suggestion("fuentes", {"ids": ["a, b,a"]})[2]
    assert query["ids"] == ["a", "b"] and query["conditions"] == []


@pytest.mark.parametrize(
    ("theme", "args"),
    [
        ("productos", {"q": ["abc"]}),  # not the target of a selector
        ("afiliaciones", {}),
        ("afiliaciones", {"q": ["ab"]}),
        ("afiliaciones", {"q": ["a" * 101]}),
        ("afiliaciones", {"q": ["abc"], "variante": ["4"]}),
        ("afiliaciones", {"q": ["abc"], "variante": ["x"]}),
        ("afiliaciones", {"q": ["abc", "def"]}),
        ("afiliaciones", {"q": ["abc"], "nada": ["1"]}),
        ("fuentes", {"ids": [",".join(str(number) for number in range(101))]}),
    ],
)
def test_suggestions_validation(theme: str, args: dict) -> None:
    with pytest.raises(DatosException):
        datos_validator.validate_suggestion(theme, args)


def _child_condition(values: tuple) -> Condition:
    return Condition(
        "type", "in", "texto", values, child=("work_id", "work_types", "work_id"), child_where=(("source", "impactu"),)
    )


def test_child_filter_adds_the_fixed_condition_of_the_origin() -> None:
    conditions = [_child_condition(("article",))]  # no column of the catalog uses `origen.condicion` since v1.11
    where, parameters = build_where(conditions)

    assert "`source` = {c0_0:String}" in where
    assert parameters == {"p0": ["article"], "c0_0": "impactu"}


def test_variant_of_a_row() -> None:
    from quyca.services.datos_service import _variant_of

    variants = [
        {"filtros_no": {"type": ["group", "faculty"]}},
        {"filtros": {"type": ["group"]}},
        {"filtros": {"type": ["faculty"]}},
    ]

    assert _variant_of(variants, {"type": []}) == 0
    assert _variant_of(variants, {"type": ["education"]}) == 0
    assert _variant_of(variants, {"type": ["group"]}) == 1
    assert _variant_of(variants, {"type": ["faculty", "x"]}) == 2


def test_null_of_a_child_column_means_no_row_in_the_child() -> None:
    import dataclasses

    condition = _child_condition(("article",))
    only_null = build_where([dataclasses.replace(condition, values=(), with_null=True)])[0]
    with_value = build_where([dataclasses.replace(condition, with_null=True)])[0]

    assert only_null == (
        " WHERE `work_id` NOT IN (SELECT `work_id` FROM `work_types` WHERE `work_id` IS NOT NULL "
        "AND `source` = {c0_0:String})"
    )
    assert "OR `work_id` NOT IN" in with_value and "`type` IN {p0:Array(String)}" in with_value


def test_download_tables() -> None:
    assert datos_validator.validate_download_tables(THEME, None) is None
    assert datos_validator.validate_download_tables(THEME, " ") is None
    assert datos_validator.validate_download_tables(THEME, "work_authors,works,work_authors") == [
        "works",
        "work_authors",
    ]
    for wrong in ("persons", "work_abstracts", "works,nope"):  # not a file of the theme, or not downloadable
        with pytest.raises(DatosException):
            datos_validator.validate_download_tables(THEME, wrong)
