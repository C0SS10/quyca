"""The plot is looked up by name in the module, where `plot_repository` (a module, not a plot) also lives."""

from collections.abc import Callable

import pytest

from quyca.exceptions import InvalidParamException
from quyca.models.base_model import QueryParams
from quyca.services import affiliation_plot_service, source_plot_service

GET_PLOT: list[Callable[[QueryParams], object]] = [
    lambda query: affiliation_plot_service.get_affiliation_plot("a1", "institution", query),
    lambda query: source_plot_service.get_source_products_plot("s1", query),
]


@pytest.mark.parametrize("get_plot", GET_PLOT, ids=["affiliation", "source"])
def test_a_name_that_is_not_a_plot_answers_400(get_plot: Callable[[QueryParams], object]) -> None:
    with pytest.raises(InvalidParamException, match="'repository' is not available"):
        get_plot(QueryParams(plot="repository"))
