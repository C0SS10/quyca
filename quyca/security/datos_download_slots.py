"""Slots for the large downloads of the table viewer, shared by the gunicorn processes.

Each slot is a file locked with flock: the lock goes away by itself if the process dies, so a slot is never lost."""

import fcntl
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Iterator

MAX_TOTAL = 2
FOLDER = Path(tempfile.gettempdir())


def _try_lock(file: IO[str]) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextmanager
def _guard() -> Iterator[None]:
    """One process at a time looks at the slots."""
    with open(FOLDER / "quyca_datos_download.guard", "a", encoding="utf-8") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield


def acquire(visitor: str) -> IO[str] | None:
    """A free slot for the visitor, or None if all are taken or the visitor already has one. Closing it frees it."""
    with _guard():
        free: IO[str] | None = None
        for number in range(MAX_TOTAL):
            file = open(FOLDER / f"quyca_datos_download_{number}.lock", "a+", encoding="utf-8")
            if _try_lock(file):
                if free is None:
                    free = file
                else:
                    file.close()
                continue
            file.seek(0)
            holder = file.read()
            file.close()
            if holder == visitor:
                if free:
                    free.close()
                return None
        if free:
            free.truncate(0)
            free.write(visitor)
            free.flush()
        return free
