from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import combinations, product
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.modules.medication.interaction_schemas import (
    EvidenceSource,
    InteractionCheck,
    InteractionDataset,
    InteractionFinding,
    InteractionPair,
    InteractionReport,
    InteractionSummary,
)
from app.modules.medication.models import DrugIngredients, DrugInteractions, Drugs, DrugSources, PrescriptionItems, Prescriptions
from app.shared.enums import InteractionStatus
from app.shared.principal import AuthError, Principal


SEVERITY_RANK = {"MINOR": 1, "MODERATE": 2, "MAJOR": 3, "CONTRAINDICATED": 4}
IngredientPair = tuple[UUID, UUID]


@dataclass(frozen=True)
class ReviewedCoverage:
    """Server-provided review records tied to a specific data release."""

    dataset_version: str
    version: str
    reviewed_pairs: frozenset[IngredientPair]


def _canonical(a: UUID, b: UUID) -> IngredientPair:
    return (a, b) if a < b else (b, a)


def _selection_drugs(db: Session, request: InteractionCheck, principal: Principal, now: datetime):
    item_ids = {item.prescription_item_id for item in request.items if item.prescription_item_id is not None}
    prescription_drugs = {}
    if item_ids:
        if principal.kind == "PUBLIC":
            raise AuthError(401, "AUTH_REQUIRED", "Cần đăng nhập hoặc phiên Guest để kiểm tra khoản mục đơn")
        owner = (
            Prescriptions.user_id == principal.id if principal.kind == "USER"
            else Prescriptions.guest_session_id == principal.id
        )
        rows = db.execute(
            select(PrescriptionItems.id, PrescriptionItems.drug_id, PrescriptionItems.resolution_status,
                   PrescriptionItems.verification_status)
            .join(Prescriptions, PrescriptionItems.prescription_id == Prescriptions.id)
            .where(
                PrescriptionItems.id.in_(item_ids),
                owner,
                Prescriptions.status.in_(("PENDING_REVIEW", "CONFIRMED")),
                or_(Prescriptions.expires_at.is_(None), Prescriptions.expires_at > now),
            )
        )
        for item_id, drug_id, resolution, verification in rows:
            if verification in ("VERIFIED_BY_USER", "EDITED_BY_USER"):
                prescription_drugs[item_id] = drug_id if resolution == "MATCHED" else None
        if prescription_drugs.keys() != item_ids:
            raise HTTPException(404, "Không tìm thấy khoản mục đã rà soát")

    selected = {
        item.selection_id: prescription_drugs[item.prescription_item_id]
        if item.prescription_item_id is not None else item.drug_id
        for item in request.items
    }
    ids = [drug_id for drug_id in selected.values() if drug_id is not None]
    if len(set(ids)) != len(ids):
        raise HTTPException(422, "Một thuốc đã được chọn nhiều lần")
    if ids and set(db.scalars(select(Drugs.id).where(Drugs.id.in_(ids)))) != set(ids):
        raise HTTPException(422, "Thuốc không tồn tại trong danh mục")
    return selected, ids


def _load_findings(db: Session, activity_ids: set[UUID]):
    findings = {}
    invalid = set()
    if len(activity_ids) < 2:
        return findings, invalid
    rows = db.execute(
        select(DrugInteractions, DrugSources)
        .outerjoin(DrugSources, DrugSources.id == DrugInteractions.source_id)
        .where(
            DrugInteractions.ingredient_a_id.in_(activity_ids),
            DrugInteractions.ingredient_b_id.in_(activity_ids),
        )
    )
    for rule, source in rows:
        key = _canonical(rule.ingredient_a_id, rule.ingredient_b_id)
        if (
            source is None or not (source.source_name or "").strip() or not (source.version or "").strip()
            or not (rule.evidence_locator or "").strip() or not (rule.description or "").strip()
            or rule.severity not in SEVERITY_RANK
        ):
            invalid.add(key)
            continue
        findings[key] = InteractionFinding(
            interaction_id=rule.id,
            ingredient_a_id=key[0],
            ingredient_b_id=key[1],
            severity=rule.severity,
            description=rule.description,
            mechanism=rule.mechanism,
            recommendation=rule.recommendation,
            evidence_level=rule.evidence_level,
            evidence_locator=rule.evidence_locator,
            source=EvidenceSource.model_validate(source),
        )
    return findings, invalid


def _report_pair(a, b, selected, ingredients, findings, invalid, reviewed):
    missing = []
    for label, selection in (("A", a), ("B", b)):
        drug = selected[selection]
        if drug is None:
            missing.append(f"SELECTION_{label}_UNRESOLVED")
        elif not ingredients.get(drug):
            missing.append(f"SELECTION_{label}_INGREDIENTS_UNAVAILABLE")
    cross = {
        _canonical(first, second)
        for first, second in product(ingredients.get(selected[a], ()), ingredients.get(selected[b], ()))
        if first != second
    }
    matched = [findings[pair] for pair in sorted(cross & findings.keys())]
    matched.sort(key=lambda finding: -SEVERITY_RANK[finding.severity])
    if cross & invalid:
        missing.append("EVIDENCE_UNAVAILABLE")
    if cross - reviewed:
        missing.append("COVERAGE_UNAVAILABLE")
    if not cross and not missing:
        missing.append("NO_DISTINCT_INGREDIENT_PAIR")

    if matched:
        indicator = InteractionStatus.INTERACTION_FOUND
    elif selected[a] is None or selected[b] is None:
        indicator = InteractionStatus.UNRESOLVED_DRUG
    elif missing:
        indicator = InteractionStatus.INSUFFICIENT_DATA
    else:
        indicator = InteractionStatus.NO_KNOWN_INTERACTION_IN_DATABASE

    return InteractionPair(
        selection_a=a, selection_b=b, status=indicator,
        highest_severity=matched[0].severity if matched else None,
        findings=matched, missing_data=missing,
        sources=list({finding.source.id: finding.source for finding in matched}.values()),
    )


def check_interactions(
    db: Session, request: InteractionCheck, principal: Principal, *,
    dataset_version: str | None = None, coverage: ReviewedCoverage | None = None,
) -> InteractionReport:
    now = datetime.now(timezone.utc)
    if dataset_version is None:
        versions = db.scalars(
            select(DrugSources.dataset_version).where(DrugSources.dataset_version.is_not(None)).distinct()
        ).all()
        dataset_version = versions[0] if len(versions) == 1 else None
    selected, ids = _selection_drugs(db, request, principal, now)
    ingredients = defaultdict(set)
    if ids:
        for drug_id, ingredient_id in db.execute(
            select(DrugIngredients.drug_id, DrugIngredients.ingredient_id).where(DrugIngredients.drug_id.in_(ids))
        ):
            ingredients[drug_id].add(ingredient_id)
    findings, invalid = _load_findings(db, set().union(*ingredients.values()))

    if dataset_version is None or coverage is None or coverage.dataset_version != dataset_version:
        coverage = None
    reviewed = coverage.reviewed_pairs if coverage else frozenset()
    pairs = [
        _report_pair(a, b, selected, ingredients, findings, invalid, reviewed)
        for a, b in combinations(selected, 2)
    ]
    counts = dict.fromkeys(InteractionStatus, 0)
    for pair in pairs:
        counts[pair.status] += 1
    evaluated = sum(not pair.missing_data for pair in pairs)
    return InteractionReport(
        check_id=uuid4(), checked_at=now, pairs=pairs,
        summary=InteractionSummary(
            overall_status=next(status for status, count in counts.items() if count),
            pair_count=len(pairs), evaluated_pair_count=evaluated, is_complete=evaluated == len(pairs),
            status_counts=counts,
        ),
        dataset=InteractionDataset(
            version=dataset_version, coverage_version=coverage.version if coverage else None,
            sources=list({source.id: source for pair in pairs for source in pair.sources}.values()),
        ),
        limitations=[
            "Kiểm tra theo cặp hoạt chất trong phạm vi dữ liệu hiện có. Chưa xét liều, đường dùng hoặc dạng bào chế.",
            "Kết quả không thay thế đánh giá của bác sĩ hoặc dược sĩ.",
        ],
    )
