"""The products of an affiliation include those of every affiliation that hangs from it by relations.id (faculties,
departments, groups): the tree Kahi_impactu_post_cites_count follows for products_count, so the list and its count
match the count on the affiliation page."""

import mongomock
import pytest

from quyca.models.base_model import QueryParams
from quyca.repositories import affiliation_repository, export_repository, work_repository


def _work(work_id: str, *affiliation_ids: str) -> dict:
    authors = [
        {"id": f"person-{affiliation_id}", "affiliations": [{"id": affiliation_id}]}
        for affiliation_id in affiliation_ids
    ]
    return {"_id": work_id, "authors": authors}


@pytest.fixture(autouse=True)
def kahi(monkeypatch: pytest.MonkeyPatch) -> None:
    db = mongomock.MongoClient()["kahi"]
    for module in (affiliation_repository, work_repository, export_repository):
        monkeypatch.setattr(module, "database", db)
    db.affiliations.insert_many(
        [
            {"_id": "udea"},
            {"_id": "faculty", "relations": [{"id": "udea"}]},
            {"_id": "department", "relations": [{"id": "faculty"}]},
            {"_id": "group", "relations": [{"id": "department"}]},
            {"_id": "other"},
        ]
    )
    db.works.insert_many(
        [
            _work("w-udea", "udea"),
            _work("w-group", "group"),
            _work("w-both", "udea", "faculty"),
            _work("w-other", "other"),
        ]
    )


@pytest.mark.parametrize(
    "affiliation_id, works",
    [
        ("udea", {"w-udea", "w-group", "w-both"}),
        ("faculty", {"w-group", "w-both"}),
        ("group", {"w-group"}),
        ("unknown", set()),
    ],
)
def test_the_products_of_an_affiliation_include_those_under_it(affiliation_id: str, works: set) -> None:
    params = QueryParams()
    assert work_repository.get_works_count_by_affiliation(affiliation_id, params) == len(works)
    assert {work.id for work in work_repository.get_works_by_affiliation(affiliation_id, params)} == works
    assert {work.id for work in export_repository.get_works_by_affiliation(affiliation_id, params, {})} == works
