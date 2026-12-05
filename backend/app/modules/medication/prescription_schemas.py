from datetime import date, datetime, timezone
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


def _aware_time(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


UtcDateTime = Annotated[datetime, AfterValidator(_aware_time)]


class PrescriptionMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prescription_date: date | None = None
    prescriber_name: ShortText | None = None
    healthcare_facility: ShortText | None = None


class PrescriptionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    status: str
    prescription_date: date | None
    prescriber_name: str | None
    healthcare_facility: str | None
    created_at: UtcDateTime | None
    updated_at: UtcDateTime | None
    item_count: int

class PrescriptionItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    drug_id: UUID | None
    extracted_name: str
    extracted_strength: str | None
    extracted_dosage: str | None
    frequency: str | None
    duration_days: int | None
    route: str | None
    instructions: str | None
    confidence: float | None
    resolution_status: str
    verification_status: str
    source_ocr_item_id: UUID | None
    source_type: str


class PrescriptionDetail(PrescriptionSummary):
    expires_at: UtcDateTime | None
    has_image: bool
    source_type: str
    latest_ocr_job_id: UUID | None
    items: list[PrescriptionItem]

class PrescriptionPagination(BaseModel):
    page: int
    page_size: int
    total: int


class PrescriptionPage(BaseModel):
    items: list[PrescriptionSummary]
    pagination: PrescriptionPagination
