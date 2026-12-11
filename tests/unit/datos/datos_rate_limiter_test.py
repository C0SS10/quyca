"""Visitor address and requests per minute."""

from pathlib import Path

import pytest

from quyca.security import datos_rate_limiter as limiter


@pytest.mark.parametrize(
    "remote,forwarded,trusted,expected",
    [
        ("10.0.0.5", "1.2.3.4", "", "10.0.0.5"),  # nobody is trusted
        ("9.9.9.9", "1.2.3.4", "10.0.0.0/8", "9.9.9.9"),  # the header of a stranger is ignored
        ("10.0.0.5", "1.2.3.4", "10.0.0.5", "1.2.3.4"),
        ("10.0.0.5", "6.6.6.6, 1.2.3.4", "10.0.0.5", "1.2.3.4"),  # the left side is written by the client
        ("10.0.0.5", "1.2.3.4, 10.0.0.7", "10.0.0.0/8", "1.2.3.4"),
        ("10.0.0.5", "evil\r\nX: 1", "10.0.0.5", "10.0.0.5"),
        ("10.0.0.5", "", "10.0.0.5", "10.0.0.5"),
    ],
)
def test_visitor_ip(remote: str, forwarded: str, trusted: str, expected: str) -> None:
    assert limiter.get_visitor_ip(remote, forwarded, trusted) == expected


def test_window_per_visitor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limiter, "DATABASE", tmp_path / "hits.sqlite3")
    for _ in range(limiter.MAX_REQUESTS):
        assert limiter.get_retry_after("a", now=1000.0) is None

    assert limiter.get_retry_after("a", now=1010.0) == 50
    assert limiter.get_retry_after("b", now=1010.0) is None
    assert limiter.get_retry_after("a", now=1061.0) is None


def test_suggestions_have_their_own_quota(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(limiter, "DATABASE", tmp_path / "hits.sqlite3")
    monkeypatch.setattr(limiter, "MAX_REQUESTS", 2)
    monkeypatch.setattr(limiter, "MAX_SUGGESTIONS", 5)

    assert [limiter.get_retry_after("a", now=1000.0) for _ in range(2)] == [None, None]
    assert limiter.get_retry_after("a", now=1000.0) is not None  # the general quota is used up
    assert [limiter.get_retry_after("a", now=1000.0, suggest=True) for _ in range(5)] == [None] * 5
    assert limiter.get_retry_after("a", now=1000.0, suggest=True) is not None
