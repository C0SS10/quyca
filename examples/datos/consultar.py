"""Ejemplo de consulta a la API pública /datos de ImpactU (solo `requests`).

Uso:  API=https://<servidor-de-la-api> python consultar.py
Si no defines API, usa http://127.0.0.1:8090.
"""

from typing import Any
import os
import time

import requests  # type: ignore[import-untyped]

API = os.environ.get("API", "http://127.0.0.1:8090").rstrip("/")
session = requests.Session()


def get(path: str, **params: Any) -> Any:
    """GET con reintento cuando la API pide esperar (429 o 503 con Retry-After)."""
    for _ in range(5):
        response = session.get(f"{API}{path}", params=params, timeout=60)
        if response.status_code in (429, 503):
            time.sleep(int(response.headers.get("Retry-After", 5)))
            continue
        response.raise_for_status()
        return response.json()
    raise RuntimeError(f"La API sigue ocupada: {path}")


def main() -> None:
    # 1. Versión de los datos y catálogo
    version = get("/datos/version")
    print("Carga:", version["load_id"], "- fecha de corte:", version["fecha_corte"])
    catalogo = get("/datos/catalogo")
    print("Temas:", [tema["id"] for tema in catalogo["temas"]])

    # 2. Productos de Antioquia 2020-2024, paginando (máximo 100 por página)
    filtros = {"state": "Antioquia", "year_published__gte": 2020, "year_published__lte": 2024}
    primera = get("/datos/productos", **filtros, max=100, page=1, fields="year_published,doi")
    total = primera["meta"]["count"]
    print(f"Productos de Antioquia 2020-2024: {total:,}")
    filas = list(primera["data"])
    for pagina in range(2, 4):  # solo 3 páginas en el ejemplo; la API deja recorrer hasta 100.000 filas
        filas += get("/datos/productos", **filtros, max=100, page=pagina, fields="year_published,doi")["data"]
    print("Filas leídas:", len(filas), "- ejemplo:", filas[0])

    # 3. Conteos por tipo de producto (el grupo sin valor es «Sin información»)
    conteo = get("/datos/productos/conteos", by="impactu_type", **filtros)
    for grupo in conteo["groups"][:5]:
        print(f"  {grupo['value'] or 'Sin información'}: {grupo['count']:,}")

    # 4. Buscar una institución con /sugerir y filtrar por su ID, con y sin dependencias
    opciones = get("/datos/afiliaciones/sugerir", q="Universidad de Antioquia", variante=0)["data"]
    institucion = opciones[0]
    print("Institución:", institucion["etiqueta"], institucion["id"])
    con = get("/datos/productos", affiliation_id=institucion["id"], max=10)["meta"]["count"]
    sin = get("/datos/productos", affiliation_id=institucion["id"], affiliation_id__dependencias="false", max=10)[
        "meta"
    ]["count"]
    print(f"Productos con dependencias: {con:,}; solo la institución: {sin:,}")


if __name__ == "__main__":
    main()
