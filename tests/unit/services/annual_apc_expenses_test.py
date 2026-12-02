"""The APC chart sums source.apc by year over every work of the affiliation (37k for UdeA): any other field it reads,
such as the authors, multiplies what Mongo sends and what Pydantic parses (52 s with the authors, nov-2026)."""

from typing import Any

import pytest

from quyca.models.base_model import QueryParams
from quyca.repositories import work_repository
from quyca.services import affiliation_plot_service, export_affiliation_plot_service


def test_the_chart_and_its_csv_read_only_the_fields_they_sum(monkeypatch: pytest.MonkeyPatch) -> None:
    projections: list[list[str]] = []

    def get_works_by_affiliation(affiliation_id: str, query_params: QueryParams, pipeline_params: dict) -> Any:
        projections.append(sorted(pipeline_params["project"]))
        return iter([])

    monkeypatch.setattr(work_repository, "get_works_by_affiliation", get_works_by_affiliation)
    query = QueryParams(plot="annual_apc_expenses")

    affiliation_plot_service.plot_annual_apc_expenses("a1", query)
    list(export_affiliation_plot_service.export_annual_apc_expenses("a1", query))

    assert projections == [["source.apc", "year_published"]] * 2
