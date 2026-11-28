"""kahi guarda open_access.open_access_status como {"value", "source"} desde nov-2026; antes era un texto."""

from collections.abc import Iterator
from typing import Any

import pytest

from quyca.models.export_model import ExportEntity
from quyca.models.work_model import Work
from quyca.parsers import export_parser, export_plot_parser, pie_parser, work_parser


def works(*statuses: Any) -> Iterator[Work]:
    return (Work(_id=f"w{i}", open_access={"open_access_status": status}) for i, status in enumerate(statuses))


def kahi(value: str) -> dict:
    return {"value": value, "source": "openalex"}


@pytest.mark.parametrize(
    "stored, expected",
    [
        pytest.param(kahi("gold"), "gold", id="objeto"),
        pytest.param("gold", "gold", id="texto-anterior"),
        pytest.param(kahi("unknown"), None, id="unknown-es-sin-informacion"),
        pytest.param(None, None, id="sin-dato"),
    ],
)
def test_the_work_keeps_the_status_as_text(stored: Any, expected: str | None) -> None:
    work = next(works(stored))

    assert work.open_access is not None and work.open_access.open_access_status == expected


def test_the_access_route_plot_counts_the_kahi_shape() -> None:
    result = pie_parser.parse_products_by_access_route(works(kahi("gold"), kahi("gold"), kahi("unknown")))

    assert result["plot"] == [
        {"name": "Dorado", "value": 2, "percentage": 66.67},
        {"name": "Sin información", "value": 1, "percentage": 33.33},
    ]


def test_the_access_route_csv_counts_the_kahi_shape() -> None:
    assert list(export_plot_parser.parse_articles_by_access_route(works(kahi("green")))) == [
        {"access_route": "Verde", "count": 1}
    ]


def test_the_works_export_writes_the_status_as_text() -> None:
    (row,) = export_parser.export_rows(works(kahi("hybrid")), ExportEntity.SOURCE, None)

    assert row["open_access_status"] == "hybrid"


def test_the_status_filter_shows_unknown_as_missing_info_not_as_open() -> None:
    status = [{"_id": "gold", "count": 5}, {"_id": "unknown", "count": 3}, {"_id": "closed", "count": 2}]

    assert work_parser.parse_status_filter(status) == [
        {
            "value": "open",
            "title": "Abierto",
            "children": [{"value": "gold", "title": "Dorado", "count": 5}],
            "count": 5,
        },
        {"value": "unknown", "title": "Sin información", "count": 3},
        {"value": "closed", "title": "Cerrado", "count": 2},
    ]
