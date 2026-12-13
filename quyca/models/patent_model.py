from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field

from quyca.models.base_model import (
    PyObjectId,
    Applicant,
    Type,
    ExternalId,
    ExternalUrl,
    Updated,
    Ranking,
    Author,
    Group,
    Title,
    ProductType,
)


class Patent(BaseModel):
    model_config = ConfigDict(json_encoders={ObjectId: str})

    id: str | PyObjectId = Field(alias="_id")
    applicants: list[Applicant] | None = None
    authors_count: int | None = Field(default_factory=int, alias="author_count")
    authors: list[Author] | str | None = None
    external_ids: list[ExternalId] | None = None
    external_urls: list[ExternalUrl] | None = None
    date_filed: int | None = None
    date_published: int | None = None
    groups: list[Group] | str | None = None
    jurisdiction: str | None = None
    ranking: list[Ranking] | str | None = None
    titles: list[Title] | None = None
    types: list[Type] | None = None
    updated: list[Updated] | None = None
    year_filed: int | None = None
    year_published: int | None = None

    language: str | None = None
    product_types: list[ProductType] | None = None
    title: str | None = None
