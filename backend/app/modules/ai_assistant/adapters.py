"""Connect the M3 ports to the application's Auth and M1 policy."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Sequence
from uuid import UUID

from fastapi import Depends
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.core.database import SessionLocal
from app.modules.auth.models import User
from app.modules.auth.router import Principal as AuthPrincipal
from app.modules.health.policy import PersonalHealthContext
from app.modules.medication.interaction_schemas import InteractionCheck, InteractionSelection
from app.modules.medication.interactions import check_interactions
from app.modules.medication.models import DrugIngredients, Drugs, Ingredients
from app.modules.medication.service import MedicationOcrService
from app.services.ocr.schemas import MedicationItem
from app.shared.principal import require_ai_consent

from .enums import PersonalContextSection as Section
from .integration import (
    AllergyData,
    ConditionData,
    DrugResolution,
    DrugSelection,
    DrugSummary,
    MedicationData,
    Principal,
    ProfileData,
    RawHealthContext,
)


@dataclass(frozen=True)
class AssistantPrincipal:
    user_id: UUID
    is_guest: bool = False


def get_ai_principal(user: User = Depends(require_ai_consent)) -> AssistantPrincipal:
    return AssistantPrincipal(user.id)


class HealthContextAdapter:
    sections = {
        Section.HEALTH_PROFILE: "profile",
        Section.HEALTH_CONDITIONS: "conditions",
        Section.ALLERGIES: "allergies",
        Section.ACTIVE_MEDICATIONS: "courses",
    }

    async def get_personal_health_context(self, principal: Principal, sections: frozenset[Section]) -> RawHealthContext:
        requested = [name for section, name in self.sections.items() if section in sections]
        if not requested:
            return RawHealthContext()
        return await run_in_threadpool(self._get_context, principal.user_id, requested)

    @staticmethod
    def _get_context(user_id: UUID, sections: list[str]) -> RawHealthContext:
        with SessionLocal() as db:
            data = PersonalHealthContext(db).get_context(AuthPrincipal("USER", user_id), sections, "PERSONAL")
        rows = data["sections"]
        profile = rows.get("profile")
        return RawHealthContext(
            profile=ProfileData(**profile) if profile else None,
            conditions=[
                ConditionData(row["condition_name"], row["status"], row["icd10_code"], row["verified"])
                for row in rows.get("conditions", [])
            ],
            allergies=[
                AllergyData(
                    row["allergen_name"], row["allergen_type"], row["severity"], row["reaction"],
                    row["ingredient_id"], row["verified"],
                )
                for row in rows.get("allergies", [])
            ],
            medications=[
                MedicationData(
                    row["brand_name"], row["drug_id"], dosage=row["dosage"],
                    frequency=row["frequency"], status=row["status"],
                )
                for row in rows.get("courses", [])
            ],
        )


class DrugEntityResolverAdapter:
    """Connect M3 DrugEntityResolver port to M2 MedicationOcrService."""

    async def resolve_drug_entity(self, extracted_name: str, extracted_strength: str | None = None) -> DrugResolution:
        return await run_in_threadpool(self._resolve, extracted_name, extracted_strength)

    @staticmethod
    def _resolve(extracted_name: str, extracted_strength: str | None) -> DrugResolution:
        with SessionLocal() as db:
            cand_id, status, candidates = MedicationOcrService._resolve_drug_entity(
                MedicationItem(drug_name=extracted_name, strength=extracted_strength),
                db,
            )
        mapped_status = "UNRESOLVED" if status == "UNRESOLVED_DRUG" else status
        top_score = candidates[0]["score"] if candidates else None
        return DrugResolution(
            resolution_status=mapped_status,
            candidate_drug_id=cand_id if mapped_status == "MATCHED" else None,
            match_score=top_score,
        )


class DrugDirectoryAdapter:
    """Connect M3 DrugDirectory port to M2 Drugs & Ingredients tables."""

    async def get_drug_summaries(self, drug_ids: Sequence[UUID]) -> dict[UUID, DrugSummary]:
        if not drug_ids:
            return {}
        return await run_in_threadpool(self._load, list(dict.fromkeys(drug_ids)))

    @staticmethod
    def _load(drug_ids: list[UUID]) -> dict[UUID, DrugSummary]:
        with SessionLocal() as db:
            drugs = db.scalars(select(Drugs).where(Drugs.id.in_(drug_ids))).all()
            ing_rows = db.execute(
                select(DrugIngredients.drug_id, Ingredients.name)
                .join(Ingredients, Ingredients.id == DrugIngredients.ingredient_id)
                .where(DrugIngredients.drug_id.in_(drug_ids))
            ).all()
        by_drug: dict[UUID, list[str]] = defaultdict(list)
        for d_id, ing_name in ing_rows:
            if ing_name and ing_name not in by_drug[d_id]:
                by_drug[d_id].append(ing_name)
        return {
            drug.id: DrugSummary(
                drug_id=drug.id,
                name=drug.brand_name,
                ingredient_names=tuple(by_drug.get(drug.id, ())),
            )
            for drug in drugs
        }


class InteractionCheckerAdapter:
    """Connect M3 InteractionChecker port to M2 check_interactions Rule Engine."""

    async def check_drug_interactions(
        self, principal: Principal, selections: Sequence[DrugSelection]
    ) -> dict[str, Any]:
        return await run_in_threadpool(self._check, principal.user_id, list(selections))

    @staticmethod
    def _check(user_id: UUID, selections: list[DrugSelection]) -> dict[str, Any]:
        payload = InteractionCheck(
            items=[InteractionSelection(selection_id=s.selection_id, drug_id=s.drug_id) for s in selections]
        )
        with SessionLocal() as db:
            report = check_interactions(db, payload, AuthPrincipal("USER", user_id))
        return report.model_dump(mode="json")
