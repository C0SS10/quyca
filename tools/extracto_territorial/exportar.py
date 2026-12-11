"""Exports the public tables of kahi to Parquet (zstd), applying exclusiones.yaml. Read-only on ClickHouse.

Environment: KAHI_CH_HOST, KAHI_CH_PORT, KAHI_CH_USER, KAHI_CH_PASSWORD, KAHI_CH_DB (a read-only user).
Usage: python exportar.py --salida ~/descarga_completa [--tablas topics,patents,...]
"""

import argparse
import base64
import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from typing import Any
from pathlib import Path

HERE = Path(__file__).parent


def load_rules() -> dict:
    return json.loads((HERE / "exclusiones.yaml").read_text(encoding="utf-8"))  # JSON is valid YAML


def quote(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"nombre no permitido: {name}")
    return f"`{name}`"


def select_sql(table: str, rules: dict) -> str:
    """The SELECT of one table: only catalog columns, only allowed sources and patterns, names without long numbers."""
    entry = rules["tablas"][table]
    forbidden = set(rules["columnas_excluidas_siempre"])
    parts = []
    for column in entry["columnas"]:
        if column in forbidden:
            continue
        if column in entry.get("nombres_sin_numeros", []):
            parts.append(
                f"trim(replaceRegexpAll({quote(column)}, '\\\\s*\\\\(?[0-9]{{6,}}\\\\)?', '')) AS {quote(column)}"
            )
        else:
            parts.append(quote(column))
    where = []
    if "source" in entry["columnas"]:
        banned = ", ".join(f"'{s}'" for s in rules["fuentes_excluidas_siempre"])
        where.append(f"`source` NOT IN ({banned})")
        if "fuentes_permitidas" in entry:
            allowed = ", ".join(f"'{s}'" for s in entry["fuentes_permitidas"])
            where.append(f"`source` IN ({allowed})")
    for source, pattern in entry.get("patrones_permitidos", {}).items():
        escaped = pattern.replace("\\", "\\\\").replace("'", "\\'")
        where.append(f"(`source` != '{source}' OR match(`id`, '{escaped}'))")
    if "filas_excluidas" in entry:
        where.append(f"NOT ({entry['filas_excluidas']})")
    sql = f"SELECT {', '.join(parts)} FROM {quote(table)}"
    return sql + (" WHERE " + " AND ".join(where) if where else "")


def request(sql: str, settings: dict | None = None) -> Any:
    host, port = os.environ["KAHI_CH_HOST"], os.environ.get("KAHI_CH_PORT", "8123")
    user, password = os.environ["KAHI_CH_USER"], os.environ["KAHI_CH_PASSWORD"]
    params = {"database": os.environ.get("KAHI_CH_DB", "kahi"), **(settings or {})}
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return urllib.request.urlopen(
        urllib.request.Request(
            f"http://{host}:{port}/?{urllib.parse.urlencode(params)}",
            data=sql.encode(),
            headers={"Authorization": f"Basic {token}"},
        ),
        timeout=3600,
    )


def export_table(table: str, rules: dict, folder: Path) -> dict:
    target = folder / f"{table}.parquet"
    sql = select_sql(table, rules) + " FORMAT Parquet"
    digest = hashlib.sha256()
    size = 0
    with request(sql, {"output_format_parquet_compression_method": "zstd"}) as response, open(target, "wb") as out:
        while chunk := response.read(1 << 20):  # streaming to disk
            out.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return {"tabla": table, "archivo": target.name, "bytes": size, "sha256": digest.hexdigest()}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--salida", required=True)
    parser.add_argument("--tablas", help="lista separada por comas; por defecto, todas las del catálogo")
    args = parser.parse_args()
    rules = load_rules()
    tables = args.tablas.split(",") if args.tablas else list(rules["tablas"])
    unknown = [t for t in tables if t not in rules["tablas"]]
    if unknown:
        raise SystemExit(f"Tablas que no están en exclusiones.yaml (no se exportan): {unknown}")
    load_id = json.loads(request("SELECT load_id FROM load_info ORDER BY recorded_at DESC LIMIT 1 FORMAT JSON").read())[
        "data"
    ][0]["load_id"]
    folder = Path(args.salida).expanduser() / load_id
    folder.mkdir(parents=True, exist_ok=True)
    files = [export_table(table, rules, folder) for table in tables]
    (folder / "manifest.json").write_text(
        json.dumps(
            {"load_id": load_id, "catalogo": rules["catalogo_version"], "archivos": files}, ensure_ascii=False, indent=1
        ),
        encoding="utf-8",
    )
    licence = rules["licencia"]
    (folder / "LEEME.txt").write_text(
        f"Datos abiertos de ImpactU (CoLaV – Universidad de Antioquia), carga {load_id}.\nLicencia: {licence['nombre']} ({licence['url']}).\n"
        f"Cómo citar: {licence['atribucion']}\n{licence['aviso_sensibles']}\nDocumentación: https://github.com/colav/impactu/tree/main/doc/datos\n",
        encoding="utf-8",
    )
    (folder / "LICENSE").write_text(f"{licence['nombre']}\n{licence['url']}\n", encoding="utf-8")
    print(json.dumps({"carpeta": str(folder), "archivos": len(files)}))


if __name__ == "__main__":
    main()
