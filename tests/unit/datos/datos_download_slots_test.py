"""Slots of the large downloads: a few in total and one per visitor."""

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
