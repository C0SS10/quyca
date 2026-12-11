"""Descarga con /descargas: lee la lista de archivos de una consulta, baja cada parte y las une con pandas.

Uso:  API=https://<servidor-de-la-api> python descargar_todo.py [--ciudad Medellín] [--desde 2016] [--hasta 2026]
                                                               [--sep punto_y_coma] [--salida descargas_todo] [--tablas work_authors,...]
Necesita `requests` y `pandas`. Si no defines API, usa http://127.0.0.1:8090.
La API hace esperar las descargas hasta 2 minutos; si responde 429 o 503 el script espera los segundos de Retry-After.
"""

from typing import Any
import argparse
import os
import time
from pathlib import Path

import pandas as pd
import requests  # type: ignore[import-untyped]

API = os.environ.get("API", "http://127.0.0.1:8090").rstrip("/")


def get(url: str, **params: Any) -> requests.Response:
    """GET que respeta Retry-After (429 o 503) y espera hasta 15 minutos una descarga grande."""
    for _ in range(8):
        response = requests.get(url if url.startswith("http") else f"{API}{url}", params=params or None, timeout=900)
        if response.status_code in (429, 503):
            espera = int(response.headers.get("Retry-After", 5))
            print(f"  La API pide esperar {espera} s ({response.status_code})…")
            time.sleep(espera)
            continue
        response.raise_for_status()
        return response
    raise RuntimeError(f"La API sigue ocupada: {url}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ciudad", default="Medellín")
    parser.add_argument("--desde", type=int, default=2016)
    parser.add_argument("--hasta", type=int, default=2026)
    parser.add_argument(
        "--sep", choices=["coma", "punto_y_coma"], default="coma", help="punto_y_coma abre bien en Excel en español"
    )
    parser.add_argument("--salida", default="descargas_todo")
    parser.add_argument("--tablas", help="solo estas tablas, separadas por coma (por defecto, todas)")
    args = parser.parse_args()
    carpeta = Path(args.salida)
    carpeta.mkdir(exist_ok=True)
    delimitador = ";" if args.sep == "punto_y_coma" else ","
    elegidas = set(args.tablas.split(",")) if args.tablas else None

    # 1. La lista de archivos (en frío puede tardar hasta un minuto)
    lista = get(
        "/datos/productos/descargas", city=args.ciudad, year_published__gte=args.desde, year_published__lte=args.hasta
    ).json()
    print(f"Corte {lista['fecha_corte']}. Licencia: {lista['licencia']['atribucion']}")

    # 2. Cada parte de cada archivo, una a la vez (una descarga grande por visitante)
    tablas: dict[str, pd.DataFrame] = {}
    for archivo in lista["archivos"]:
        if elegidas and archivo["tabla"] not in elegidas and archivo["clave_padre"]:
            continue
        if not archivo["partes"]:
            print(f"  {archivo['tabla']}: {archivo.get('sugerencia', 'sin partes')}")
            continue
        partes = []
        for numero, parte in enumerate(archivo["partes"], 1):
            url = parte["url_csv_excel"] if args.sep == "punto_y_coma" else parte["url_csv"]
            destino = carpeta / f"{archivo['tabla']}_{numero}.csv"
            destino.write_bytes(get(url).content)  # requests descomprime el gzip solo
            # utf-8-sig quita la marca BOM con la que empieza el archivo
            partes.append(pd.read_csv(destino, sep=delimitador, encoding="utf-8-sig", low_memory=False))
            print(f"  {archivo['tabla']} parte {numero}/{len(archivo['partes'])}: {len(partes[-1]):,} filas")
        tablas[archivo["tabla"]] = pd.concat(partes, ignore_index=True)
        if len(tablas[archivo["tabla"]]) != archivo["filas"]:
            print(
                f"  Aviso: {archivo['tabla']} trae {len(tablas[archivo['tabla']]):,} filas y la lista decía {archivo['filas']:,}"
            )

    # 3. Unión por work_id, la clave que va en la primera columna de cada archivo
    productos = tablas["works"]
    if "work_authors" in tablas:
        union = tablas["work_authors"].merge(
            productos[["work_id", "title", "year_published"]], on="work_id", how="left", suffixes=("", "_producto")
        )
        print(f"{len(productos):,} productos, {len(tablas['work_authors']):,} autores, {len(union):,} filas unidas")
    else:
        print(f"{len(productos):,} productos")


if __name__ == "__main__":
    main()
