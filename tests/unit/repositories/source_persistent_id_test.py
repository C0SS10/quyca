"""Sources have persistent ids since nov-2026 (colav/impactu#732): an ISSN, an OpenAlex id, a DSpace name... A
database not migrated yet still has ObjectIds, so a source and its works are found by either."""

import mongomock
import pytest
from bson import ObjectId

from quyca.models.base_model import QueryParams
from quyca.repositories import source_repository, work_repository

NOT_MIGRATED = ObjectId()


@pytest.fixture(autouse=True)
def kahi(monkeypatch: pytest.MonkeyPatch) -> None:
    db = mongomock.MongoClient()["kahi"]
    monkeypatch.setattr(source_repository, "database", db)
    monkeypatch.setattr(work_repository, "database", db)
    db.sources.insert_many(
        [{"_id": source_id, "types": []} for source_id in ["1580-0261", "S4210177160", NOT_MIGRATED]]
    )
    db.works.insert_many(
        [
            {"_id": "w1", "source": {"id": "1580-0261"}},
            {"_id": "w2", "source": {"id": "S4210177160"}},
            {"_id": "w3", "source": {"id": NOT_MIGRATED}},
        ]
    )


@pytest.mark.parametrize("source_id", ["1580-0261", "S4210177160", str(NOT_MIGRATED)])
def test_a_source_and_its_works_are_found_by_its_id(source_id: str) -> None:
    assert source_repository.get_source_by_id(source_id).id == source_id
    assert work_repository.get_works_count_by_source(source_id, QueryParams()) == 1


def test_an_unknown_source_has_no_works() -> None:
    assert work_repository.get_works_count_by_source("0000-0000", QueryParams()) == 0
