import mongomock
import pytest
from bson import ObjectId

from quyca.constants.summary_rules import PATENT_SUMMARY_FIELDS
from quyca.exceptions import NotEntityException
from quyca.models.base_model import QueryParams
from quyca.repositories import patent_repository, project_repository
from quyca.services.base_service import build_pipeline_params

HASH_ID = "0001a389b5f19b45fd3b213bad7867bfd2a6bf12aa26973befce382040592f74"
SIIU_ID = "6afa39484c083dc35a5bd1d5"
INSTITUTION_ID = "059yx9a68"
EDUCATION = [{"source": "ror", "type": "education"}]
AUTHORED_BY_INSTITUTION = [{"id": "person-1", "affiliations": [{"id": INSTITUTION_ID, "types": EDUCATION}]}]
HELD_BY_INSTITUTION = [
    {
        "id": INSTITUTION_ID,
        "name": "Universidad Nacional de Colombia",
        "types": EDUCATION,
        "source": "minciencias",
        "provenance": "cvlac",
    },
    {
        "id": None,
        "name": "REY FERRO CAMILO",
        "types": [{"source": "lens", "type": "person"}],
        "source": "lens",
        "provenance": "lens",
    },
]
NEW_PATENT_FIELDS = {"applicants", "date_filed", "year_filed", "date_published", "year_published", "jurisdiction"}


@pytest.fixture(autouse=True)
def database(monkeypatch: pytest.MonkeyPatch) -> mongomock.Database:
    database: mongomock.Database = mongomock.MongoClient()["unit_kahi"]
    database["patents"].insert_many(
        [
            {
                "_id": HASH_ID,
                "applicants": HELD_BY_INSTITUTION,
                "date_filed": 1365742800,
                "year_filed": 2013,
                "date_published": 1413867600,
                "year_published": 2014,
                "jurisdiction": "CO",
            },
            {"_id": "PIV-0000000590-14-3", "authors": AUTHORED_BY_INSTITUTION},
            {"_id": "PIV-both", "authors": AUTHORED_BY_INSTITUTION, "applicants": HELD_BY_INSTITUTION},
            {"_id": "PIV-other", "applicants": [{"id": "03bp5hc83", "name": "Universidad de Antioquia"}]},
        ]
    )
    database["projects"].insert_many([{"_id": HASH_ID}, {"_id": "PE-0000000678-5"}, {"_id": ObjectId(SIIU_ID)}])
    monkeypatch.setattr(patent_repository, "database", database)
    monkeypatch.setattr(project_repository, "database", database)
    return database


@pytest.mark.parametrize("patent_id", [HASH_ID, "PIV-0000000590-14-3"])
def test_patents_are_found_by_their_string_id(patent_id: str) -> None:
    assert patent_repository.get_patent_by_id(patent_id).id == patent_id


def test_a_patent_carries_its_applicants_dates_and_jurisdiction() -> None:
    patent = patent_repository.get_patent_by_id(HASH_ID)

    assert [(applicant.id, applicant.name, applicant.types[0].type) for applicant in patent.applicants or []] == [
        (INSTITUTION_ID, "Universidad Nacional de Colombia", "education"),
        (None, "REY FERRO CAMILO", "person"),
    ]
    assert patent.model_dump(include=NEW_PATENT_FIELDS - {"applicants"}) == {
        "date_filed": 1365742800,
        "year_filed": 2013,
        "date_published": 1413867600,
        "year_published": 2014,
        "jurisdiction": "CO",
    }


def test_the_summary_view_keeps_the_applicants_dates_and_jurisdiction() -> None:
    expected = patent_repository.get_patent_by_id(HASH_ID).model_dump(include=NEW_PATENT_FIELDS)
    summary = patent_repository.get_patent_by_id(HASH_ID, build_pipeline_params("summary", PATENT_SUMMARY_FIELDS))

    assert expected.keys() == NEW_PATENT_FIELDS
    assert summary.model_dump(include=NEW_PATENT_FIELDS) == expected


def test_an_institution_has_the_patents_of_its_authors_and_the_ones_it_holds() -> None:
    patents = patent_repository.get_patents_by_affiliation(INSTITUTION_ID, "institution", QueryParams())

    assert sorted(patent.id for patent in patents) == sorted([HASH_ID, "PIV-0000000590-14-3", "PIV-both"])
    assert patent_repository.get_patents_count_by_affiliation(INSTITUTION_ID, "institution") == 3


def test_the_patents_an_institution_holds_are_not_counted_under_another_affiliation_type() -> None:
    assert patent_repository.get_patents_count_by_affiliation(INSTITUTION_ID, "group") == 0


@pytest.mark.parametrize("project_id", [HASH_ID, "PE-0000000678-5", SIIU_ID])
def test_projects_are_found_by_string_id_or_older_object_id(project_id: str) -> None:
    assert project_repository.get_project_by_id(project_id).id == project_id


def test_unknown_id_is_not_found() -> None:
    with pytest.raises(NotEntityException):
        project_repository.get_project_by_id("does-not-exist")
