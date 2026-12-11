"""Territorial extract of the public relational layer (kahi), with the exclusions of exclusiones.yaml.

Read-only on ClickHouse, with a read-only user (kahi_read). Each table is requested in chunks (cityHash64(key) % N) so no
query goes over the user's limits (1 M rows, 30 s); nothing raises a limit.
Environment: KAHI_CH_HOST, KAHI_CH_PORT, KAHI_CH_USER, KAHI_CH_PASSWORD, KAHI_CH_DB (as in exportar.py).
Output (outside OneDrive): <salida>/<nombre>/{<nombre>.duckdb, parquet/, csv/, LEEME.md, diccionario.md, manifest.json}.

Usage: python extracto.py --nombre medellin_2016 [--ciudades Medellín | --area-metropolitana] [--desde 2016] [--hasta 2026]
                          [--sin-dependencias] [--salida ~/extractos]
"""

import argparse
import json
import math
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import duckdb

sys.path.insert(0, str(Path(__file__).parent))
from exportar import load_rules, request, select_sql  # noqa: E402

AREA_METROPOLITANA = [
    "Medellín",
    "Bello",
    "Itagüí",
    "Envigado",
    "Sabaneta",
    "La Estrella",
    "Caldas",
    "Copacabana",
    "Girardota",
    "Barbosa",
]
CHUNK_ROWS = 400_000  # well under the 1 M rows per query of kahi_read
# table -> (scope set, key column used to split in chunks)
SCOPE = {
    "works": ("W", "work_id"),
    "work_titles": ("W", "work_id"),
    "work_abstracts": ("W", "work_id"),
    "work_authors": ("W", "work_id"),
    "work_author_affiliations": ("W", "work_id"),
    "work_types": ("W", "work_id"),
    "work_topics": ("W", "work_id"),
    "person": ("P", "person_id"),
    "person_affiliations": ("P", "person_id"),
    "person_degrees": ("P", "person_id"),
    "person_external_ids": ("P", "person_id"),
    "person_topics": ("P", "person_id"),
    "affiliations": ("T", "affiliation_id"),
    "affiliation_names": ("T", "affiliation_id"),
    "affiliation_types": ("T", "affiliation_id"),
    "affiliation_addresses": ("T", "affiliation_id"),
    "affiliation_relations": ("T", "affiliation_id"),
    "affiliation_external_ids": ("T", "affiliation_id"),
    "affiliation_external_urls": ("T", "affiliation_id"),
    "sources": ("S", "source_id"),
    "source_names": ("S", "source_id"),
    "source_external_ids": ("S", "source_id"),
    "source_types": ("S", "source_id"),
    "source_licenses": ("S", "source_id"),
    "source_rankings": ("S", "source_id"),
    "source_external_urls": ("S", "source_id"),
    "projects": ("PR", "project_id"),
    "project_titles": ("PR", "project_id"),
    "project_authors": ("PR", "project_id"),
    "project_types": ("PR", "project_id"),
    "project_groups": ("PR", "project_id"),
    "project_external_ids": ("PR", "project_id"),
    "project_external_urls": ("PR", "project_id"),
    "project_topics": ("PR", "project_id"),
    "patents": ("PA", "patent_id"),
    "patent_titles": ("PA", "patent_id"),
    "patent_abstracts": ("PA", "patent_id"),
    "patent_authors": ("PA", "patent_id"),
    "patent_applicants": ("PA", "patent_id"),
    "patent_types": ("PA", "patent_id"),
    "patent_groups": ("PA", "patent_id"),
    "patent_external_ids": ("PA", "patent_id"),
    "patent_external_urls": ("PA", "patent_id"),
    "patent_topics": ("PA", "patent_id"),
    "events": ("EV", "event_id"),
    "event_titles": ("EV", "event_id"),
    "event_authors": ("EV", "event_id"),
    "event_author_affiliations": ("EV", "event_id"),
    "event_types": ("EV", "event_id"),
    "event_groups": ("EV", "event_id"),
    "event_external_ids": ("EV", "event_id"),
    "topics": (None, "topic_id"),
}
LOAD_INFO_SQL = (
    "SELECT recorded_at, event, load_id, data_cutoff, published_at, code_version, validation_status "
    "FROM load_info ORDER BY recorded_at DESC LIMIT 1"
)


MAX_ABSTRACT_WORDS = 20_000
ABSTRACT_TABLES = (
    "work_abstracts",
    "patent_abstracts",
)  # the source stores an inverted index; the text is rebuilt (D-028)


def parse_abstract(inverted_index: Any) -> str | None:
    """Text from an inverted index {word: [positions]} (also wrapped as {"InvertedIndex": {...}}); None if there is none."""
    if not isinstance(inverted_index, str) or not inverted_index.strip():
        return None
    try:
        index = json.loads(inverted_index)
    except (ValueError, RecursionError):
        return None
    if isinstance(index, dict) and isinstance(index.get("InvertedIndex"), dict):
        index = index["InvertedIndex"]
    if not isinstance(index, dict):
        return None
    words: dict[int, str] = {}
    for word, positions in index.items():
        if not isinstance(positions, list):
            continue
        for position in positions:
            if type(position) is int and position >= 0 and len(words) <= MAX_ABSTRACT_WORDS:
                words[position] = word
    text = " ".join(words[position] for position in sorted(words))
    return text.strip() or None


def literal(values: list[str]) -> str:
    return ", ".join("'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'" for v in values)


def project_or_patent(
    table: str, key: str, year: str, prefix: str, t: str, p: str, since: int | None, until: int | None, undated: bool
) -> str:
    """The projects (or patents) of the territory: by group or by author, in the window of years (and without year if undated)."""
    window = (
        "1" if since is None else f"{year} BETWEEN {since} AND {until}" + (f" OR {year} IS NULL" if undated else "")
    )
    return (
        f"SELECT {key} FROM {table} WHERE ({window}) AND {key} IN "
        f"(SELECT {key} FROM {prefix}_groups WHERE group_id IN ({t}) "
        f"UNION ALL SELECT {key} FROM {prefix}_authors WHERE person_id IN ({p}))"
    )


def scope_sets(cities: list[str], since: int, until: int, dependencies: bool, undated: bool = False) -> dict[str, str]:
    t0 = f"SELECT affiliation_id FROM affiliation_addresses WHERE country_code = 'CO' AND city IN ({literal(cities)})"
    t = t0 + (
        f" UNION ALL SELECT affiliation_id FROM affiliation_relations WHERE related_id IN ({t0})"
        if dependencies
        else ""
    )
    w = (
        "SELECT work_id FROM works WHERE year_published BETWEEN %d AND %d AND work_id IN "
        "(SELECT work_id FROM work_author_affiliations WHERE affiliation_id IN (%s))" % (since, until, t)
    )
    p = f"SELECT person_id FROM person_affiliations WHERE affiliation_id IN ({t})"
    return {
        "T": t,
        "W": w,
        "P": p,
        "S": f"SELECT source_id FROM works WHERE source_id IS NOT NULL AND work_id IN ({w})",
        # The window of years also applies to projects (year_init) and patents (year_filed). Without a year they are left
        # out, unless undated is True.
        "PR": project_or_patent("projects", "project_id", "year_init", "project", t, p, since, until, undated),
        "PA": project_or_patent("patents", "patent_id", "year_filed", "patent", t, p, since, until, undated),
        "PR_ALL": project_or_patent("projects", "project_id", "year_init", "project", t, p, None, None, True),
        "PA_ALL": project_or_patent("patents", "patent_id", "year_filed", "patent", t, p, None, None, True),
        "EV": f"SELECT event_id FROM event_groups WHERE group_id IN ({t}) UNION ALL SELECT event_id FROM event_author_affiliations WHERE affiliation_id IN ({t})",
    }


def table_sql(table: str, rules: dict, sets: dict[str, str]) -> tuple[str, str]:
    """(select, key): the exported select (with exclusions) restricted to the territory; the caller adds the chunk."""
    scope, key = SCOPE[table]
    sql = select_sql(table, rules)
    if table in ABSTRACT_TABLES:
        sql = sql.replace("`abstract`", "`abstract_inverted_index`", 1)
    if scope:
        sql += (" AND " if " WHERE " in sql else " WHERE ") + f"`{key}` IN ({sets[scope]})"
    return sql, key


def scalar(sql: str) -> str:
    with request(sql + " FORMAT TSV") as response:
        return response.read().decode().strip()


def fetch(sql: str, target: Path) -> None:
    with request(sql + " FORMAT Parquet", {"output_format_parquet_compression_method": "zstd"}) as response, open(
        target, "wb"
    ) as out:
        shutil.copyfileobj(response, out, 1 << 20)


def export_table(table: str, rules: dict, sets: dict[str, str], parts: Path) -> dict:
    started = time.time()
    sql, key = table_sql(table, rules, sets)
    total = int(scalar(f"SELECT count() FROM ({sql})"))
    chunks = max(1, math.ceil(total / CHUNK_ROWS))
    files = []
    for k in range(chunks):
        chunk_sql = (
            sql
            if chunks == 1
            else sql + (" AND " if " WHERE " in sql else " WHERE ") + f"cityHash64(`{key}`) % {chunks} = {k}"
        )
        target = parts / f"{table}.{k:03d}.parquet"
        fetch(chunk_sql, target)
        files.append(target)
    return {
        "tabla": table,
        "filas": total,
        "trozos": chunks,
        "segundos": round(time.time() - started, 1),
        "archivos": files,
    }


def left_out(sets: dict[str, str], args: Any) -> dict:
    """How many projects and patents of the territory the window leaves out, and how many of them have no year."""
    result = {}
    for name, table, year, key in (
        ("proyectos", "projects", "year_init", "PR"),
        ("patentes", "patents", "year_filed", "PA"),
    ):
        everything = int(scalar(f"SELECT count() FROM ({sets[key + '_ALL']})"))
        kept = int(scalar(f"SELECT count() FROM ({sets[key]})"))
        undated = int(
            scalar(
                f"SELECT count() FROM ({sets[key + '_ALL']}) WHERE {table[:-1]}_id IN (SELECT {table[:-1]}_id FROM {table} WHERE {year} IS NULL)"
            )
        )
        result[name] = {
            "del_territorio": everything,
            "en_el_extracto": kept,
            "fuera_de_la_ventana": everything - kept,
            "sin_anio_en_el_territorio": undated,
            "sin_anio_incluidos": bool(args.incluir_sin_anio),
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nombre", required=True)
    parser.add_argument("--ciudades", default="Medellín", help="lista separada por comas")
    parser.add_argument("--area-metropolitana", action="store_true")
    parser.add_argument("--desde", type=int, default=2016)
    parser.add_argument("--hasta", type=int, help="por defecto, el año del corte")
    parser.add_argument("--sin-dependencias", action="store_true")
    parser.add_argument(
        "--incluir-sin-anio", action="store_true", help="incluye proyectos y patentes sin año (por defecto no)"
    )
    parser.add_argument("--salida", default="~/extractos")
    args = parser.parse_args()
    out = Path(args.salida).expanduser().resolve()
    if "OneDrive" in str(out) or "data_modeling" in str(out):
        raise SystemExit("La salida no puede estar en OneDrive ni en data_modeling.")
    cities = (
        AREA_METROPOLITANA if args.area_metropolitana else [c.strip() for c in args.ciudades.split(",") if c.strip()]
    )
    rules = load_rules()
    cutoff = scalar("SELECT toYear(data_cutoff) FROM load_info ORDER BY recorded_at DESC LIMIT 1")
    until = args.hasta or int(cutoff)
    sets = scope_sets(cities, args.desde, until, not args.sin_dependencias, args.incluir_sin_anio)
    excluded = left_out(sets, args)
    folder = out / args.nombre
    parts = folder / "_trozos"
    parts.mkdir(parents=True, exist_ok=True)
    (folder / "parquet").mkdir(exist_ok=True)
    (folder / "csv").mkdir(exist_ok=True)
    summaries = []
    for table in SCOPE:
        if table not in rules["tablas"]:
            continue
        summaries.append(export_table(table, rules, sets, parts))
        print(table, summaries[-1]["filas"], summaries[-1]["segundos"], flush=True)
    info_file = parts / "load_info.000.parquet"
    fetch(LOAD_INFO_SQL, info_file)
    summaries.append({"tabla": "load_info", "filas": 1, "trozos": 1, "segundos": 0, "archivos": [info_file]})
    database = folder / f"{args.nombre}.duckdb"
    database.unlink(missing_ok=True)
    con = duckdb.connect(str(database))
    con.create_function("parse_abstract", parse_abstract, ["VARCHAR"], "VARCHAR")
    manifest = []
    for item in summaries:
        table, files = item["tabla"], ", ".join(f"'{p}'" for p in item["archivos"])
        if table in ABSTRACT_TABLES:
            key = SCOPE[table][1]
            con.execute(
                f'CREATE TABLE "{table}" AS SELECT "{key}", parse_abstract(abstract_inverted_index) AS abstract, lang FROM read_parquet([{files}])'
            )
        else:
            con.execute(f'CREATE TABLE "{table}" AS SELECT * FROM read_parquet([{files}])')
        con.execute(
            f"COPY \"{table}\" TO '{folder / 'parquet' / (table + '.parquet')}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        csv_path = folder / "csv" / f"{table}.csv"
        con.execute(f"COPY \"{table}\" TO '{csv_path}.tmp' (FORMAT CSV, HEADER)")
        with open(f"{csv_path}.tmp", "rb") as src, open(csv_path, "wb") as dst:
            dst.write(b"\xef\xbb\xbf")  # BOM for Excel
            shutil.copyfileobj(src, dst, 1 << 20)
        Path(f"{csv_path}.tmp").unlink()
        manifest.append(
            {k: v for k, v in item.items() if k != "archivos"}
            | {"filas_final": con.execute(f'SELECT count() FROM "{table}"').fetchone()[0]}
        )
    shutil.rmtree(parts)
    load = con.execute("SELECT load_id, CAST(CAST(data_cutoff AS DATE) AS VARCHAR) FROM load_info").fetchone()
    write_docs(folder, args, cities, until, load, con, excluded)
    con.close()
    (folder / "manifest.json").write_text(
        json.dumps(
            {
                "ciudades": cities,
                "desde": args.desde,
                "hasta": until,
                "dependencias": not args.sin_dependencias,
                "load_id": load[0],
                "sin_anio": excluded,
                "tablas": manifest,
            },
            ensure_ascii=False,
            indent=1,
            default=str,
        ),
        encoding="utf-8",
    )
    print(json.dumps({"carpeta": str(folder), "tablas": len(manifest)}))


def miles(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def sin_anio_text(excluded: dict, args: Any) -> str:
    p, q = excluded["proyectos"], excluded["patentes"]
    if args.incluir_sin_anio:
        return (
            f"Se incluyen también los que no tienen ese año ({miles(p['sin_anio_en_el_territorio'])} proyectos y "
            f"{miles(q['sin_anio_en_el_territorio'])} patentes)."
        )
    return (
        f"Quedaron fuera por no tener ese año {miles(p['sin_anio_en_el_territorio'])} proyectos y "
        f"{miles(q['sin_anio_en_el_territorio'])} patentes del territorio (y otros {miles(p['fuera_de_la_ventana'] - p['sin_anio_en_el_territorio'])} "
        f"proyectos y {miles(q['fuera_de_la_ventana'] - q['sin_anio_en_el_territorio'])} patentes por empezar o solicitarse fuera de la ventana)."
    )


def write_docs(folder: Path, args: Any, cities: list[str], until: int, load: Any, con: Any, excluded: dict) -> None:
    licence = load_rules()["licencia"]
    (folder / "LEEME.md").write_text(
        f"""# Extracto de ImpactU: {', '.join(cities)}, {args.desde}–{until}

Datos abiertos de ImpactU (CoLaV – Universidad de Antioquia). Carga `{load[0]}`, fecha de corte {load[1]}.

## Qué contiene
- Productos publicados entre {args.desde} y {until} con al menos un autor afiliado a una institución de: {', '.join(cities)}
  ({'con' if not args.sin_dependencias else 'sin'} facultades, departamentos y grupos que dependen de ellas), y sus tablas relacionadas
  (autores, afiliaciones de autores, tipos, tópicos, títulos, resúmenes, identificadores permitidos).
- Personas: **todas las que tienen o tuvieron una afiliación en una institución del territorio, en cualquier año** (no solo
  las autoras de los productos de la ventana), con sus tablas. Una persona puede estar aquí sin ningún producto en la ventana.
- Instituciones, facultades, departamentos y grupos del territorio.
- Fuentes (revistas) de esos productos.
- Proyectos con participación del territorio (grupos o autores del territorio) que empezaron entre {args.desde} y {until}
  (`year_init`) y patentes solicitadas en esos años (`year_filed`). {sin_anio_text(excluded, args)}
- Eventos con participación del territorio (grupos o afiliaciones del territorio), sin límite de años.
- Tópicos completos y `load_info` (carga y fecha de corte).

No incluye identificadores sensibles: sin cédulas, sin `id_parts`, sin `observed_orcids`, solo las fuentes de identificadores
permitidas, sin NIT de persona natural y sin números largos en los nombres de persona (D-050).

## Formatos
`{args.nombre}.duckdb` (todas las tablas), `parquet/<tabla>.parquet` y `csv/<tabla>.csv` (UTF-8 con BOM, coma).

## Cómo relacionar las tablas
`work_id` (productos), `person_id` (personas), `affiliation_id` (instituciones, facultades, departamentos y grupos),
`source_id` (revistas), `project_id`, `patent_id`, `event_id`, `topic_id`. Ejemplo en DuckDB:
`SELECT w.work_id, a.full_name FROM works w JOIN work_authors a USING (work_id)`.
Una persona o institución citada en un producto puede no estar en el extracto si no pertenece al territorio.

## Licencia y cómo citar
{licence['nombre']} ({licence['url']}). {licence['atribucion'].replace('{fecha_corte}', str(load[1]))}
{licence['aviso_sensibles']}
""",
        encoding="utf-8",
    )
    lines = ["# Diccionario de las tablas incluidas\n"]
    for (table,) in con.execute("SELECT table_name FROM information_schema.tables ORDER BY table_name").fetchall():
        rows = con.execute(f'SELECT count() FROM "{table}"').fetchone()[0]
        lines.append(f"\n## {table} ({rows:,} filas)\n\n| Columna | Tipo |\n|---|---|")
        lines += [
            f"| {c} | {t} |"
            for c, t in con.execute(
                f"SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position",
                [table],
            ).fetchall()
        ]
    lines.append("\nDescripciones de cada columna: https://github.com/colav/impactu/tree/main/doc/datos")
    (folder / "diccionario.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
