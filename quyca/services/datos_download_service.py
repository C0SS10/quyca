"""Large downloads of the table viewer: ClickHouse writes the CSV and quyca passes its bytes along."""

import logging
import time
import zlib
from typing import IO, Any, Iterator, Mapping, Sequence

from sentry_sdk import capture_exception
from urllib3 import HTTPResponse

from quyca.constants.datos_catalog import PERSON_NAME_COLUMNS, get_aliases, get_labels, get_row_columns
from quyca.config import settings
from quyca.exceptions import DatosException
from quyca.repositories import datos_download_repository, datos_repository
from quyca.security import datos_download_slots
from quyca.validators.datos_validator import Condition, SortKey

PART_BYTES = 64 * 1024
# A spreadsheet reads a file as UTF-8 only if it starts with these bytes.
BOM = b"\xef\xbb\xbf"
GZIP_WINDOW = 31  # zlib: gzip framing
GZIP_LEVEL = 1  # the cost of the file is the compression, and the network of the visitor is the slow part anyway
RETRY_AFTER_S = 60
BUSY_MESSAGE = "Hay otras descargas grandes en curso. Inténtalo en un momento."
# gunicorn's logger: its messages reach the output of the container.
logger = logging.getLogger("gunicorn.error")


def _title_source(theme: dict) -> tuple[str, str, str] | tuple[str, bool]:
    column = theme["titulo"]["col"]
    if theme["titulo"]["de"] != "enriquecer":
        return column, column in PERSON_NAME_COLUMNS
    source = next(item for item in theme["enriquecer"] if item["col"] == column)
    return source["tabla"], source["por"], source["col"]


class Download:
    """The bytes of one large download. `close` frees the slot, whether the file was sent, cut or never started.

    ClickHouse sends the CSV as gzip. The file needs the BOM at its first byte, so each part is unzipped, the BOM goes
    before the first one and, for a visitor that accepts gzip, the result is zipped again, part by part."""

    def __init__(self, stream: HTTPResponse, slot: IO[str] | None, record: dict[str, Any], compressed: bool) -> None:
        self.stream = stream
        self.slot = slot
        self.record = record
        self.compressed = compressed
        self.decoder = zlib.decompressobj(GZIP_WINDOW)
        self.encoder = zlib.compressobj(GZIP_LEVEL, zlib.DEFLATED, GZIP_WINDOW) if compressed else None
        self.start = time.monotonic()
        self.bytes = 0
        self.complete = False
        self.closed = False
        self.first = b""

    def read_first(self) -> None:
        """Waits for the first bytes, so a query that fails does so before the answer starts."""
        self.first = self.stream.read(PART_BYTES, decode_content=False)

    def _recode(self, part: bytes, first: bool) -> bytes:
        data = (BOM if first else b"") + self.decoder.decompress(part)
        if self.encoder is None:
            return data
        return self.encoder.compress(data) + self.encoder.flush(zlib.Z_SYNC_FLUSH)

    def __iter__(self) -> Iterator[bytes]:
        try:
            part = self.first
            first = True
            while part:
                out = self._recode(part, first)
                first = False
                self.bytes += len(out)
                if out:
                    yield out
                part = self.stream.read(PART_BYTES, decode_content=False)
            if not self.decoder.eof:
                raise OSError("ClickHouse cut the file.")
            if self.encoder is not None:
                tail = self.encoder.flush(zlib.Z_FINISH)
                self.bytes += len(tail)
                yield tail
            self.complete = True
        except Exception as error:  # ClickHouse cut the query: the answer ends unfinished and the browser sees it
            capture_exception(error)
            raise
        finally:
            self.close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self.complete:
                self.stream.release_conn()
            else:
                self.stream.close()  # the connection drops and ClickHouse cancels the query
        finally:
            if self.slot:
                self.slot.close()
            logger.info(
                "datos descarga grande: ip=%s tema=%s filtros=%s filas=%s bytes=%s segundos=%.1f completa=%s",
                self.record["ip"],
                self.record["theme"],
                self.record["filters"],
                self.record["rows"],
                self.bytes,
                time.monotonic() - self.start,
                self.complete,
            )


def _open(
    sql: str,
    parameters: dict[str, Any],
    record: dict[str, Any],
    visitor: str,
    compressed: bool,
    delimiter: str,
    use_slot: bool,
) -> Download:
    slot = None
    if use_slot:
        slot = datos_download_slots.acquire(
            visitor, settings.DATOS_COLA_ESPERA_S, settings.DATOS_COLA_MAX_POR_IP, settings.DATOS_COLA_MAX_TOTAL
        )
        if slot is None:
            raise DatosException(BUSY_MESSAGE, "limite", 429, retry_after=RETRY_AFTER_S)
    download = None
    deadline = time.monotonic() + settings.DATOS_COLA_ESPERA_S
    attempt = 0
    while True:
        try:
            stream = datos_download_repository.open_stream(sql, parameters, visitor, delimiter)
            download = Download(stream, slot, record, compressed)
            download.read_first()
            return download
        except BaseException as error:
            # ClickHouse is full of queries (the user has a few at once): the download waits its turn, with its slot.
            if datos_repository.is_busy(error) and datos_repository.wait_turn(attempt, deadline):
                if download:
                    download.stream.close()
                    download = None
                attempt += 1
                continue
            if download:
                download.close()
            elif slot:
                slot.close()
            raise


def start(
    theme: dict,
    fields: Sequence[str],
    conditions: Sequence[Condition],
    sort: Sequence[SortKey],
    args: Mapping[str, list[str]],
    total: int,
    visitor: str,
    compressed: bool,
    delimiter: str = ",",
    use_slot: bool = True,
) -> Download:
    """The CSV of the theme itself. Up to DATOS_CSV_GRANDE_DESDE rows it takes no slot."""
    columns = get_row_columns(theme)
    aliases = get_aliases(theme)
    labels = get_labels(theme)
    typed = [
        (name, "texto" if name in aliases or name in labels else columns[name]["tipo"], name in PERSON_NAME_COLUMNS)
        for name in fields
    ]
    sql, parameters = datos_download_repository.build_sql(
        theme["tabla"],
        theme["clave"],
        typed,
        _title_source(theme),
        conditions,
        sort,
        {name: aliases[name] for name in fields if name in aliases},
        labels,
    )
    record = {"ip": visitor, "theme": theme["id"], "filters": repr(dict(args))[:500], "rows": total}
    return _open(sql, parameters, record, visitor, compressed, delimiter, use_slot)


def start_related(
    theme: dict,
    section: Mapping[str, Any],
    conditions: Sequence[Condition],
    args: Mapping[str, list[str]],
    total: int,
    visitor: str,
    compressed: bool,
    delimiter: str = ",",
    use_slot: bool = True,
) -> Download:
    """The CSV of a related table. Up to DATOS_CSV_GRANDE_DESDE rows it takes no slot, like a normal download."""
    sql, parameters = datos_download_repository.build_related_sql(section, theme["tabla"], theme["clave"], conditions)
    record = {
        "ip": visitor,
        "theme": f"{theme['id']}/{section['tabla']}",
        "filters": repr(dict(args))[:500],
        "rows": total,
    }
    return _open(sql, parameters, record, visitor, compressed, delimiter, use_slot)
