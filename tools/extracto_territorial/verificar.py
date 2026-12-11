"""Checks of an extract (only aggregates): row counts, orphan keys, and that nothing excluded is present.

Usage: python verificar.py ~/extractos/<nombre>   (reads <nombre>.duckdb)
"""

import json
import sys
from pathlib import Path

import duckdb

rules = json.loads((Path(__file__).parent / "exclusiones.yaml").read_text(encoding="utf-8"))
folder = Path(sys.argv[1]).expanduser()
con = duckdb.connect(str(next(folder.glob("*.duckdb"))), read_only=True)
failures: list[str] = []
tables = {t for (t,) in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
report: dict = {"filas": {t: con.execute(f'SELECT count() FROM "{t}"').fetchone()[0] for t in sorted(tables)}}


def check(name: str, sql: str) -> None:
    value = con.execute(sql).fetchone()[0]
    report.setdefault("comprobaciones", {})[name] = value
    if value:
        failures.append(f"{name}: {value}")


# 1. Keys that cross without orphans (children whose parent is not in the extract)
for child, key, parent in [
    ("work_titles", "work_id", "works"),
    ("work_abstracts", "work_id", "works"),
    ("work_authors", "work_id", "works"),
    ("work_author_affiliations", "work_id", "works"),
    ("work_types", "work_id", "works"),
    ("work_topics", "work_id", "works"),
    ("person_affiliations", "person_id", "person"),
    ("person_external_ids", "person_id", "person"),
    ("affiliation_names", "affiliation_id", "affiliations"),
    ("affiliation_addresses", "affiliation_id", "affiliations"),
    ("source_names", "source_id", "sources"),
    ("project_titles", "project_id", "projects"),
    ("patent_titles", "patent_id", "patents"),
    ("event_titles", "event_id", "events"),
]:
    check(
        f"huérfanos {child}.{key}",
        f'SELECT count() FROM "{child}" c WHERE NOT EXISTS (SELECT 1 FROM "{parent}" p WHERE p."{key}" = c."{key}")',
    )
# 1b. The window of years of the extract applies to works, projects (year_init) and patents (year_filed)
manifest_file = folder / "manifest.json"
if manifest_file.exists():
    window = json.loads(manifest_file.read_text(encoding="utf-8"))
    for table, column in [("works", "year_published"), ("projects", "year_init"), ("patents", "year_filed")]:
        if table in tables:
            check(
                f"{table}.{column} fuera de {window['desde']}–{window['hasta']}",
                f'SELECT count() FROM "{table}" WHERE "{column}" IS NULL OR "{column}" NOT BETWEEN {window["desde"]} AND {window["hasta"]}',
            )
# 2. Nothing excluded
for table in tables:
    for column in rules["columnas_excluidas_siempre"]:
        check(
            f"columna {column} en {table}",
            f"SELECT count() FROM information_schema.columns WHERE table_name = '{table}' AND column_name = '{column}'",
        )
check("fuente observed_orcids", "SELECT count() FROM person_external_ids WHERE source = 'observed_orcids'")
for table, entry in rules["tablas"].items():
    if table in tables and "fuentes_permitidas" in entry:
        allowed = ", ".join(f"'{s}'" for s in entry["fuentes_permitidas"])
        check(f"fuentes fuera de la lista en {table}", f'SELECT count() FROM "{table}" WHERE source NOT IN ({allowed})')
check(
    "nit fuera del patrón",
    f"SELECT count() FROM affiliation_external_ids WHERE source = 'nit' AND NOT regexp_matches(id, '{rules['tablas']['affiliation_external_ids']['patrones_permitidos']['nit']}')",
)
for table, entry in rules["tablas"].items():
    for column in entry.get("nombres_sin_numeros", []):
        if table in tables:
            check(
                f"números de 6+ dígitos en {table}.{column}",
                f'SELECT count() FROM "{table}" WHERE regexp_matches("{column}", \'[0-9]{{6,}}\')',
            )
report["fallas"] = failures
print(json.dumps(report, ensure_ascii=False, indent=1))
sys.exit(1 if failures else 0)
