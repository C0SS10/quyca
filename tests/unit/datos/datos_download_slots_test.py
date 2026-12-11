"""Slots of the large downloads: a few in total and one per visitor."""

import threading
from pathlib import Path

import pytest

from quyca.security import datos_download_slots


@pytest.fixture(autouse=True)
def own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(datos_download_slots, "FOLDER", tmp_path)


def test_one_per_visitor_and_two_in_total() -> None:
    first = datos_download_slots.acquire("1.1.1.1")

    assert first
    assert datos_download_slots.acquire("1.1.1.1") is None
    second = datos_download_slots.acquire("2.2.2.2")
    assert second
    assert datos_download_slots.acquire("3.3.3.3") is None
    first.close()
    # the freed slot comes before the one the visitor holds: still one per visitor
    assert datos_download_slots.acquire("2.2.2.2") is None
    third = datos_download_slots.acquire("3.3.3.3")
    assert third
    second.close()
    third.close()


def test_waits_for_a_slot_to_be_released() -> None:
    first = datos_download_slots.acquire("1.1.1.1")
    second = datos_download_slots.acquire("2.2.2.2")
    assert first and second
    threading.Timer(0.3, first.close).start()

    third = datos_download_slots.acquire("3.3.3.3", max_wait_s=5)

    assert third
    second.close()
    third.close()


def test_gives_up_when_the_wait_ends() -> None:
    first = datos_download_slots.acquire("1.1.1.1")
    second = datos_download_slots.acquire("2.2.2.2")

    assert datos_download_slots.acquire("3.3.3.3", max_wait_s=0.5) is None
    assert first and second
    first.close()
    second.close()


class FakeClock:
    """A clock that moves only when the code sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def full_slots() -> list:
    return [datos_download_slots.acquire("8.8.8.1"), datos_download_slots.acquire("8.8.8.2")]


def test_queue_of_a_visitor_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(datos_download_slots.time, "sleep", clock.sleep)
    monkeypatch.setattr(datos_download_slots.time, "monotonic", clock.monotonic)
    slots = full_slots()
    places = [datos_download_slots._join_queue("1.1.1.1", 3, 16) for _ in range(3)]
    assert all(places)

    # a fourth one of that IP is refused at once, without waiting; another IP still gets a place
    assert datos_download_slots.acquire("1.1.1.1", 120, 3, 16) is None
    assert clock.now == 0
    other = datos_download_slots._join_queue("2.2.2.2", 3, 16)
    assert other
    for item in [*places, other, *slots]:
        item.close()


def test_whole_queue_is_full() -> None:
    slots = full_slots()
    places = [datos_download_slots._join_queue(f"9.9.9.{n}", 6, 4) for n in range(2)]  # 2 running + 2 waiting = 4

    assert all(places)
    assert datos_download_slots._join_queue("7.7.7.7", 6, 4) is None
    for item in [*places, *slots]:
        item.close()


def test_a_place_is_freed_when_the_wait_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(datos_download_slots.time, "sleep", clock.sleep)
    monkeypatch.setattr(datos_download_slots.time, "monotonic", clock.monotonic)
    slots = full_slots()

    assert datos_download_slots.acquire("1.1.1.1", 5, 3, 16) is None  # waits 5 s of the fake clock and gives up
    assert clock.now >= 5
    assert datos_download_slots._waiters() == []
    for item in slots:
        item.close()


def test_a_dead_waiter_does_not_count() -> None:
    slots = full_slots()
    place = datos_download_slots._join_queue("1.1.1.1", 1, 16)
    assert place
    path = datos_download_slots.Path(place.name)
    place.close()  # the process died: its lock is gone, the file stays

    assert path.exists()
    assert datos_download_slots._join_queue("1.1.1.1", 1, 16)  # the stale file did not count
    assert not path.exists()
    for item in slots:
        item.close()
