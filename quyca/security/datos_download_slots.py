"""Slots for the large downloads of the table viewer, shared by the gunicorn processes.

Each slot is a file locked with flock: the lock goes away by itself if the process dies, so a slot is never lost."""

import fcntl
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Iterator

MAX_TOTAL = 2
POLL_S = 0.25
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


def _holders() -> list[str]:
    """The visitors that hold a slot right now."""
    holders = []
    for number in range(MAX_TOTAL):
        with open(FOLDER / f"quyca_datos_download_{number}.lock", "a+", encoding="utf-8") as file:
            if _try_lock(file):
                continue  # free (the lock is released when the file closes)
            file.seek(0)
            holders.append(file.read())
    return holders


def _waiters() -> list[tuple[Path, str]]:
    """The live waiters: a waiter file stays locked while its process waits, so a lock that opens means it died."""
    live = []
    for path in sorted(FOLDER.glob("quyca_datos_wait_*.lock")):
        try:
            file = open(path, "a+", encoding="utf-8")
        except OSError:
            continue
        with file:
            if _try_lock(file):
                path.unlink(missing_ok=True)
                continue
            file.seek(0)
            live.append((path, file.read()))
    return live


def _join_queue(visitor: str, max_per_visitor: int, max_total: int) -> IO[str] | None:
    """A place in the queue, or None if the queue of the visitor or the whole queue is full. Those in the queue count
    together with the downloads that are running."""
    with _guard():
        names = [name for _, name in _waiters()] + _holders()
        if len(names) >= max_total or names.count(visitor) >= max_per_visitor:
            return None
        file = tempfile.NamedTemporaryFile(
            "w+", prefix="quyca_datos_wait_", suffix=".lock", dir=FOLDER, delete=False, encoding="utf-8"
        )
        _try_lock(file)
        file.write(visitor)
        file.flush()
        return file


def acquire(
    visitor: str,
    max_wait_s: float = 0,
    max_per_visitor: int = 1_000_000,
    max_total: int = 1_000_000,
) -> IO[str] | None:
    """A free slot for the visitor, waiting up to max_wait_s for one to be released (a queue: nobody is refused while
    there is time left and room in the queue). None if there is none by then, if the queue is full (max_per_visitor
    downloads of the visitor, max_total downloads, counting those running) or if the visitor already has a slot.
    Closing the slot frees it.
    """
    slot = _try_acquire(visitor)
    if slot is not None or max_wait_s <= 0:
        return slot
    place = _join_queue(visitor, max_per_visitor, max_total)
    if place is None:
        return None
    try:
        deadline = time.monotonic() + max_wait_s
        while True:
            time.sleep(min(POLL_S, max(0.0, deadline - time.monotonic())))
            slot = _try_acquire(visitor)
            if slot is not None or time.monotonic() >= deadline:
                return slot
    finally:
        Path(place.name).unlink(missing_ok=True)
        place.close()


def _try_acquire(visitor: str) -> IO[str] | None:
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
