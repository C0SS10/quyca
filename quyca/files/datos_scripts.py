"""Scripts that load the files of a download: Power Query (M) for Excel and Power BI, and Python with pandas."""

from typing import Any, Mapping, Sequence

# Type of the catalog -> type of Power Query. Anything else stays text.
M_TYPES = {"entero": "Int64.Type", "decimal": "type number", "fecha": "type date", "booleano": "type logical"}


def _m_text(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _m_name(value: str) -> str:
    return "#" + _m_text(value) if not value.replace("_", "").isalnum() or value[0].isdigit() else value


def _m_table(files: Sequence[Mapping[str, Any]], indent: str) -> str:
    return ",\n".join(f"{indent}{_m_name(item['tabla'])} = Cargar({_m_urls(item)}, {_m_types(item)})" for item in files)


def _m_urls(item: Mapping[str, Any]) -> str:
    return "{" + ", ".join(_m_text(part["url_csv"]) for part in item["partes"]) + "}"


def _m_types(item: Mapping[str, Any]) -> str:
    typed = [(column["col"], M_TYPES[column["tipo"]]) for column in item["columnas"] if column["tipo"] in M_TYPES]
    return "{" + ", ".join(f"{{{_m_text(name)}, {kind}}}" for name, kind in typed) + "}"


M_LOADER = """    Cargar = (urls as list, tipos as list) as table =>
        let
            Leer = (url as text) as table =>
                Table.PromoteHeaders(
                    Csv.Document(Web.Contents(url, [Timeout = #duration(0, 0, 15, 0)]), [Delimiter = ",", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),
                    [PromoteAllScalars = true]
                ),
            Unidas = Table.Combine(List.Transform(urls, Leer))
        in
            Table.TransformColumnTypes(Unidas, tipos, "en-US"),"""


def build_power_query(files: Sequence[Mapping[str, Any]]) -> str:
    """One query that returns a record with one table per file (its parts joined with Table.Combine)."""
    loadable = [item for item in files if item["partes"]]
    return (
        "// ImpactU: pega este script en «Consulta en blanco › Editor avanzado» (Excel: Datos › Obtener datos › De otras fuentes;\n"
        "// Power BI: Obtener datos › Consulta en blanco). Devuelve un registro con una tabla por archivo: haz clic derecho en\n"
        "// cada valor Table y elige «Agregar como nueva consulta». Si pide credenciales, elige «Anónimo».\n"
        "let\n" + M_LOADER + "\n    Tablas = [\n" + _m_table(loadable, "        ") + "\n    ]\nin\n    Tablas\n"
    )


def build_power_query_by_file(item: Mapping[str, Any]) -> str:
    """The same, for a single file: a query that returns its table, ready to paste on its own."""
    return "let\n" + M_LOADER + "\n    Tabla = Cargar(" + _m_urls(item) + ", " + _m_types(item) + ")\nin\n    Tabla\n"


PYTHON_HEADER = '''"""ImpactU: carga en pandas los archivos de la descarga (necesita `requests` y `pandas`)."""

import io
import time

import pandas as pd
import requests


def leer(url: str) -> pd.DataFrame:
    for _ in range(6):
        respuesta = requests.get(url, timeout=600)
        if respuesta.status_code in (429, 503):
            time.sleep(int(respuesta.headers.get("Retry-After", 5)))
            continue
        respuesta.raise_for_status()
        return pd.read_csv(io.BytesIO(respuesta.content), encoding="utf-8-sig", low_memory=False)
    raise RuntimeError("La API sigue ocupada: " + url)


def unir(urls: list[str]) -> pd.DataFrame:
    return pd.concat([leer(url) for url in urls], ignore_index=True)

'''


def build_python(files: Sequence[Mapping[str, Any]]) -> str:
    lines = [PYTHON_HEADER, "ARCHIVOS = {"]
    for item in files:
        if item["partes"]:
            urls = ", ".join(repr(part["url_csv"]) for part in item["partes"])
            lines.append(f"    {item['tabla']!r}: [{urls}],")
    lines.append("}")
    lines.append("tablas = {nombre: unir(urls) for nombre, urls in ARCHIVOS.items()}")
    loaded = {item["tabla"] for item in files if item["partes"]}
    main = next((item["tabla"] for item in files if not item["clave_padre"]), None)
    child = next((item for item in files if item["clave_padre"] and item["tabla"] in loaded), None)
    example = ""
    if main in loaded and child:  # only an example with files that are in the script
        example = f", por ejemplo: tablas[{child['tabla']!r}].merge(tablas[{main!r}], on={child['clave_padre']!r})"
    lines.append(f"# Se relacionan por las claves de `relaciones`{example}")
    return "\n".join(lines) + "\n"
