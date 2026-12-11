"""/descargas (B40): parts by year, scripts for Power Query and Python, and `__null__` on range columns."""

from typing import Any

from quyca.constants.datos_catalog import get_theme
from quyca.files import datos_scripts
from quyca.services import datos_service
from quyca.validators import datos_validator


def test_split_parts_fit_in_ranges() -> None:
    years = {2016: 400, 2017: 400, 2018: 400, 2019: 900, 2020: 100}

    parts = datos_service.split_parts(years, 50, 2200, 220_000, 1_000, 10**9)

    assert [(p["desde"], p["hasta"], p["filas"]) for p in parts] == [
        (2016, 2017, 800),
        (2018, 2018, 400),
        (2019, 2020, 1_000),
        (None, None, 50),
    ]
    assert sum(p["filas"] for p in parts) == 2_250  # the years and the rows without year
    assert parts[-1]["sin_anio"] is True and not any("excede" in p for p in parts)


def test_split_parts_by_bytes() -> None:
    parts = datos_service.split_parts({2020: 100, 2021: 100, 2022: 100}, 0, 300, 3_000, 10**6, 2_500)

    assert [(p["desde"], p["hasta"]) for p in parts] == [(2020, 2021), (2022, 2022)]
    assert parts[0]["bytes_estimados"] == 2_000 and parts[0]["filas"] == 200


def test_split_parts_marks_a_year_over_the_limit() -> None:
    parts = datos_service.split_parts({2020: 5_000, 2021: 10}, 0, 5_010, 5_010, 1_000, 10**9)

    assert parts[0]["excede"] is True and "excede" not in parts[1]


def test_part_params_replace_the_range_of_the_visitor() -> None:
    filters = [("city", "Medellín"), ("year_published__gte", "2010"), ("year_published__lte", "2030")]

    ranged = datos_service._part_params(filters, "year_published", {"desde": 2016, "hasta": 2018})
    missing = datos_service._part_params(filters, "year_published", {"desde": None, "hasta": None, "sin_anio": True})
    whole = datos_service._part_params(filters, "year_published", {"desde": None, "hasta": None})

    assert ranged == [("city", "Medellín"), ("year_published__gte", "2016"), ("year_published__lte", "2018")]
    assert missing == [("city", "Medellín"), ("year_published", "__null__")]  # no range can hold an empty year
    assert whole == filters


def test_null_code_on_a_range_column() -> None:
    theme = get_theme("productos")
    assert theme is not None

    conditions = datos_validator.validate_filters(theme, {"year_published": ["__null__"]}, set())

    assert conditions[0].with_null is True and conditions[0].values == ()


FILES: list[dict[str, Any]] = [
    {
        "tabla": "works",
        "clave_padre": None,
        "partes": [{"url_csv": "https://api.test/datos/productos/csv?a=1"}],
        "columnas": [{"col": "work_id", "tipo": "id"}, {"col": "year_published", "tipo": "entero"}],
    },
    {
        "tabla": "work_authors",
        "clave_padre": "work_id",
        "partes": [{"url_csv": "https://api.test/x?y=1"}, {"url_csv": 'https://api.test/x?y="2"'}],
        "columnas": [{"col": "score", "tipo": "decimal"}, {"col": "is_primary", "tipo": "booleano"}],
    },
    {"tabla": "work_titles", "clave_padre": "work_id", "partes": [], "columnas": []},
]


def test_power_query_script() -> None:
    script = datos_scripts.build_power_query(FILES)

    assert "Table.Combine" in script and "Encoding = 65001" in script and "Table.PromoteHeaders" in script
    assert "Web.Contents(url, [Timeout = #duration(0, 0, 15, 0)])" in script  # a big file takes minutes
    assert 'works = Cargar({"https://api.test/datos/productos/csv?a=1"}, {{"year_published", Int64.Type}})' in script
    assert '"https://api.test/x?y=""2"""' in script  # quotes doubled in M text
    assert '{"score", type number}, {"is_primary", type logical}' in script
    assert "work_titles" not in script  # a file without parts is not loaded
    assert datos_scripts.build_power_query_by_file(FILES[0]).startswith("let\n")


def test_python_script_is_valid_python() -> None:
    script = datos_scripts.build_python(FILES)

    compile(script, "descargas.py", "exec")
    assert "'work_authors': ['https://api.test/x?y=1'" in script and "work_titles" not in script


def test_python_script_example_only_names_loaded_files() -> None:
    both = datos_scripts.build_python(FILES)
    only_child = datos_scripts.build_python([item for item in FILES if item["clave_padre"]])

    assert "merge(tablas[" in both
    assert "merge(" not in only_child and "por ejemplo" not in only_child  # the parent file is not loaded
