"""Requests per visitor of the table viewer that reach ClickHouse (answers from the cache do not count).

The API runs several gunicorn processes, so the window lives in a small SQLite file shared by all of them (in the
temporary folder of the container; rows older than the window are deleted)."""

import ipaddress
import math
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from quyca.config import settings

MAX_REQUESTS = settings.DATOS_CONSULTAS_POR_MINUTO  # general quota (DATOS_CONSULTAS_POR_MINUTO)
MAX_SUGGESTIONS = settings.DATOS_SUGERIR_POR_MINUTO  # /sugerir has its own quota (DATOS_SUGERIR_POR_MINUTO)
WINDOW_S = 60
DATABASE = Path(tempfile.gettempdir()) / "quyca_datos_rate_limit.sqlite3"


def parse_ip(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def is_trusted(address: str, trusted_proxies: str) -> bool:
    """`trusted_proxies` is a comma separated list of IP addresses or networks."""
    ip = parse_ip(address)
    if ip is None:
        return False
    for item in trusted_proxies.split(","):
        try:
            if ipaddress.ip_address(ip) in ipaddress.ip_network(item.strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


def get_visitor_ip(remote_address: str, forwarded_for: str | None, trusted_proxies: str) -> str:
    """X-Forwarded-For counts only when a trusted proxy sends it. It is read from the right (each proxy appends what it
    saw), skipping the trusted ones, so a visitor cannot choose the address."""
    remote = parse_ip(remote_address) or "0.0.0.0"
    if not forwarded_for or not is_trusted(remote, trusted_proxies):
        return remote
    visitor = remote
    for item in reversed(forwarded_for.split(",")):
        address = parse_ip(item)
        if address is None:
            break
        visitor = address
        if not is_trusted(address, trusted_proxies):
            break
    return visitor


def get_retry_after(visitor: str, now: float | None = None, suggest: bool = False) -> int | None:
    """Counts a request. None if it fits in the window; otherwise the seconds to wait. The suggestions of the selectors
    are counted apart (own quota), so typing in a selector does not use up the general one."""
    now = time.time() if now is None else now
    limit = MAX_SUGGESTIONS if suggest else MAX_REQUESTS
    visitor = f"sugerir:{visitor}" if suggest else visitor
    with closing(sqlite3.connect(DATABASE, timeout=2, isolation_level=None)) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS hits (visitor TEXT NOT NULL, at REAL NOT NULL)")
        connection.execute("CREATE INDEX IF NOT EXISTS hits_visitor ON hits (visitor, at)")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM hits WHERE at <= ?", (now - WINDOW_S,))
        count, oldest = connection.execute(
            "SELECT count(*), min(at) FROM hits WHERE visitor = ?", (visitor,)
        ).fetchone()
        if count < limit:
            connection.execute("INSERT INTO hits VALUES (?, ?)", (visitor, now))
        connection.execute("COMMIT")
    return None if count < limit else max(1, math.ceil(oldest + WINDOW_S - now))
