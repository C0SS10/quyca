"""Ejemplo de descarga CSV de la API pública /datos de ImpactU: productos de Medellín por año y sus tablas relacionadas.

Uso:  API=https://<servidor-de-la-api> python descargar.py [--desde 2022] [--hasta 2023] [--sep punto_y_coma] [--salida descargas]
Necesita `requests` y `pandas`. Si no defines API, usa http://127.0.0.1:8090.
"""

from typing import Any
import argparse
import os
import time
from pathlib import Path

import pandas as pd
import requests  # type: ignore[import-untyped]

API = os.environ.get("API", "http://127.0.0.1:8090").rstrip("/")
TABLAS = ["work_authors", "work_author_affiliations"]  # tablas relacionadas descargables (las marca el catálogo)


def get(url: str, **params: Any) -> requests.Response:
    """GET con reintento cuando la API pide esperar (429 o 503 con Retry-After)."""
    for _ in range(6):
        response = requests.get(f"{API}{url}", params=params, timeout=600)
        if response.status_code in (429, 503):
            time.sleep(int(response.headers.get("Retry-After", 5)))
            continue
        response.raise_for_status()
        return response
    raise RuntimeError(f"La API sigue ocupada: {url}")


def descargar(tabla: str | None, anio: int, sep: str, carpeta: Path) -> Path:
    filtros = {"city": "Medellín", "year_published": anio, "sep": sep}
    if tabla:
        filtros["tabla"] = tabla
    estimacion = get("/datos/productos/csv/estimar", **filtros).json()  # cuántas filas y cuánto pesaría
    print(
        f"  {tabla or 'productos'} {anio}: {estimacion['total']:,} filas, ≈ {estimacion['bytes_estimados'] / 1e6:.1f} MB"
    )
    destino = carpeta / f"{tabla or 'productos'}_medellin_{anio}.csv"
    destino.write_bytes(get("/datos/productos/csv", **filtros).content)  # requests descomprime el gzip solo
    return destino


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--desde", type=int, default=2022)
    parser.add_argument("--hasta", type=int, default=2023)
    parser.add_argument(
        "--sep", choices=["coma", "punto_y_coma"], default="coma", help="punto_y_coma abre bien en Excel en español"
    )
    parser.add_argument("--salida", default="descargas")
    args = parser.parse_args()
    carpeta = Path(args.salida)
    carpeta.mkdir(exist_ok=True)
    delimitador = ";" if args.sep == "punto_y_coma" else ","
    for anio in range(args.desde, args.hasta + 1):
        archivos = {tabla: descargar(tabla, anio, args.sep, carpeta) for tabla in [None, *TABLAS]}
        # utf-8-sig quita la marca BOM con la que empieza el archivo
        leer = lambda ruta: pd.read_csv(ruta, sep=delimitador, encoding="utf-8-sig", low_memory=False)
        productos, autores, afiliaciones = (leer(archivos[t]) for t in (None, *TABLAS))
        # Se unen por work_id, la clave que va en la primera columna de cada archivo
        union = autores.merge(afiliaciones, on=["work_id", "position"], how="left", suffixes=("", "_afiliacion")).merge(
            productos[["work_id", "title", "year_published"]], on="work_id", how="left", suffixes=("", "_producto")
        )
        print(f"  {anio}: {len(productos):,} productos, {len(autores):,} autores, {len(union):,} filas unidas")


if __name__ == "__main__":
    main()
