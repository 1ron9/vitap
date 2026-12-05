from datetime import date, datetime
from typing import Generic, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class CatalogRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Ingredient(CatalogRecord):
    id: UUID
    name: str
    atc_code: str | None
    description: str | None


class DrugSource(CatalogRecord):
    id: UUID
    source_name: str
    version: str | None
    source_url: str | None
    license_info: str | None
    published_at: date | None
    updated_at: datetime | None


class DrugIngredient(CatalogRecord):
    ingredient_id: UUID
    name: str
    amount: float | None
    unit: str | None


class DrugSummary(CatalogRecord):
    id: UUID
    brand_name: str
    generic_name: str | None
    dosage_form: str | None
    strength: str | None
    route: str | None
    registration_number: str | None
    ingredients: list[DrugIngredient]
    source: DrugSource | None
    data_warnings: list[str]


class DrugDetail(DrugSummary):
    manufacturer: str | None
    country: str | None
    indications: str | None
    contraindications: str | None
    side_effects: str | None
    precautions: str | None
    created_at: datetime | None


class CatalogPagination(BaseModel):
    page: int
    page_size: int
    total: int


T = TypeVar("T")


class CatalogPage(BaseModel, Generic[T]):
    items: list[T]
    pagination: CatalogPagination
