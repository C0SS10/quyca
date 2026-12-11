"""ClickHouse client of the relational mirror (kahi). Separate from `clients.clickhouse`, which the curation tool and
the observatories use: another server, another (read-only) user and its own KAHI_CH_* variables."""

import threading

import clickhouse_connect
from clickhouse_connect.driver.client import Client

from quyca.config import settings

_local = threading.local()

# The user of the viewer cuts every query at 30 s; waiting a bit more lets ClickHouse report why.
SEND_RECEIVE_TIMEOUT_S = 35
CONNECT_TIMEOUT_S = 5
# A download may spend minutes sorting before its first byte, when its user allows it.
DOWNLOAD_TIMEOUT_S = 310


def _create_client(user: str, password: str, timeout: int) -> Client:
    return clickhouse_connect.get_client(
        host=settings.KAHI_CH_HOST,
        port=settings.KAHI_CH_PORT,
        username=user,
        password=password,
        database=settings.KAHI_CH_DB,
        autogenerate_session_id=False,
        connect_timeout=CONNECT_TIMEOUT_S,
        send_receive_timeout=timeout,
    )


def get_client() -> Client:
    """Connects on first use, so the API starts without this ClickHouse, and keeps one client per thread."""
    client = getattr(_local, "client", None)
    if client is None:
        client = _local.client = _create_client(
            settings.KAHI_CH_USER, settings.KAHI_CH_PASSWORD.get_secret_value(), SEND_RECEIVE_TIMEOUT_S
        )
    return client


def get_download_client() -> Client:
    """Client of the large downloads: their own user when it is configured."""
    client = getattr(_local, "download_client", None)
    if client is None:
        user, password = settings.KAHI_CH_USER, settings.KAHI_CH_PASSWORD
        if settings.KAHI_CH_DESCARGAS_USER:
            user, password = settings.KAHI_CH_DESCARGAS_USER, settings.KAHI_CH_DESCARGAS_PASSWORD
        client = _local.download_client = _create_client(user, password.get_secret_value(), DOWNLOAD_TIMEOUT_S)
    return client
