from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.shared.enums import InteractionStatus


Severity = Literal["MINOR", "MODERATE", "MAJOR", "CONTRAINDICATED"]


class InteractionSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selection_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    drug_id: UUID | None = None
    prescription_item_id: UUID | None = None
    unresolved_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None

    @model_validator(mode="after")
    def exactly_one_selection(self):
        if sum(value is not None for value in (self.drug_id, self.prescription_item_id, self.unresolved_name)) != 1:
            raise ValueError("ONE_SELECTION_REQUIRED")
        return self


class InteractionCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[InteractionSelection] = Field(min_length=2, max_length=10)
    include_explanation: Literal[False] = False

    @model_validator(mode="after")
    def unique_selections(self):
        if len({item.selection_id for item in self.items}) != len(self.items):
            raise ValueError("DUPLICATE_SELECTION_ID")
        for field in ("drug_id", "prescription_item_id"):
            values = [getattr(item, field) for item in self.items if getattr(item, field) is not None]
            if len(set(values)) != len(values):
                raise ValueError("DUPLICATE_MEDICATION")
        return self


class EvidenceSource(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    source_name: str
    version: str | None
    source_url: str | None


class InteractionFinding(BaseModel):
    interaction_id: UUID
    ingredient_a_id: UUID
    ingredient_b_id: UUID
    severity: Severity
    description: str
    mechanism: str | None
    recommendation: str | None
    evidence_level: str | None
    evidence_locator: str
    source: EvidenceSource


class InteractionPair(BaseModel):
    selection_a: str
    selection_b: str
    status: InteractionStatus
    highest_severity: Severity | None
    findings: list[InteractionFinding]
    missing_data: list[str]
    sources: list[EvidenceSource]


class InteractionSummary(BaseModel):
    overall_status: InteractionStatus
    pair_count: int
    evaluated_pair_count: int
    is_complete: bool
    status_counts: dict[InteractionStatus, int]


class InteractionDataset(BaseModel):
    version: str | None
    coverage_version: str | None
    sources: list[EvidenceSource]


class InteractionExplanation(BaseModel):
    status: Literal["SKIPPED"] = "SKIPPED"
    text: None = None
    citations: list[UUID] = Field(default_factory=list)


class InteractionReport(BaseModel):
    check_id: UUID
    checked_at: datetime
    summary: InteractionSummary
    pairs: list[InteractionPair]
    dataset: InteractionDataset
    limitations: list[str]
    explanation: InteractionExplanation = Field(default_factory=InteractionExplanation)
