"""Idempotent v3.1 importer for m2-data-v1.0.0 (Drugs, Ingredients, DrugIngredients, DDI).

Usage:
    python -m data_seed.import_m2_v1 --data-dir sandbox/vt1_data_lab/m2-data-v1.0.0
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.modules.medication.models import DrugIngredients, DrugInteractions, Drugs, DrugSources, Ingredients

logger = logging.getLogger(__name__)
VALID_SEVERITIES = {"MINOR", "MODERATE", "MAJOR", "CONTRAINDICATED"}


def deterministic_uuid(external_id: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"vitap:m2-v1:{external_id}")


def _clean_trunc(value: Optional[str], max_len: int, stats: Dict[str, int], field: str) -> Optional[str]:
    if not value:
        return None
    text = " ".join(value.strip().split())
    if not text:
        return None
    if len(text) > max_len:
        stats[f"truncated_{field}"] = stats.get(f"truncated_{field}", 0) + 1
        return text[:max_len]
    return text


def _parse_decimal(raw: Optional[str]) -> Optional[Decimal]:
    if not raw or not raw.strip():
        return None
    try:
        val = Decimal(raw.strip().replace(",", "."))
    except InvalidOperation:
        return None
    if not val.is_finite() or abs(val) >= Decimal("100000000"):
        return None
    return val


def _parse_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def import_m2_dataset(db: Session, data_dir: Path, batch_size: int = 2000) -> Dict[str, int]:
    """Import m2-data-v1.0.0 CSV/JSON files idempotently into v3.1 tables."""
    data_dir = Path(data_dir)
    now = datetime.now(timezone.utc)
    stats: Dict[str, int] = defaultdict(int)

    # 1. Sources
    source_id_map: Dict[str, UUID] = {}
    sources_path = data_dir / "sources.json"
    if sources_path.exists():
        payload = json.loads(sources_path.read_text(encoding="utf-8"))
        for src in payload.get("sources", []):
            ext = src["source_id"]
            uid = deterministic_uuid(f"source:{ext}")
            source_id_map[ext] = uid
            if db.get(DrugSources, uid) is None:
                db.add(DrugSources(
                    id=uid,
                    source_name=src["source_name"][:255],
                    version=(src.get("source_version") or "")[:100] or None,
                    source_url=src.get("source_url"),
                    license_info=src.get("license_info"),
                    published_at=_parse_date(src.get("published_at")),
                    updated_at=now,
                ))
                stats["sources"] += 1
        db.commit()

    # 2. Ingredients
    ing_id_by_ext: Dict[str, UUID] = {}
    ing_name_by_ext: Dict[str, str] = {}
    existing_norm: Dict[str, UUID] = {
        norm: uid for norm, uid in db.query(Ingredients.normalized_name, Ingredients.id).all()
    }
    with (data_dir / "ingredients.csv").open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            ext = (row.get("external_id") or "").strip()
            name = _clean_trunc(row.get("inn_name"), 255, stats, "ingredient_name")
            if not ext or not name:
                continue
            norm = name.lower()
            if norm in existing_norm:
                ing_id_by_ext[ext] = existing_norm[norm]
                ing_name_by_ext[ext] = name
                continue
            uid = deterministic_uuid(ext)
            db.add(Ingredients(id=uid, name=name, normalized_name=norm, created_at=now))
            existing_norm[norm] = uid
            ing_id_by_ext[ext] = uid
            ing_name_by_ext[ext] = name
            stats["ingredients"] += 1
    db.commit()

    # 3. Pre-scan drug_ingredients.csv for drugs.generic_name & drugs.strength
    drug_ings_raw: Dict[str, List[Tuple[str, Optional[str], Optional[Decimal], Optional[str]]]] = defaultdict(list)
    with (data_dir / "drug_ingredients.csv").open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            d_ext = (row.get("drug_external_id") or "").strip()
            i_ext = (row.get("ingredient_external_id") or "").strip()
            if not d_ext or i_ext not in ing_id_by_ext:
                continue
            drug_ings_raw[d_ext].append((
                i_ext,
                (row.get("strength_raw") or "").strip() or None,
                _parse_decimal(row.get("amount")),
                _clean_trunc(row.get("unit"), 30, stats, "unit"),
            ))

    # 4. Drugs
    drug_id_by_ext: Dict[str, UUID] = {}
    existing_drugs = {uid for (uid,) in db.query(Drugs.id).all()}
    pending = 0
    with (data_dir / "drugs.csv").open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            ext = (row.get("external_id") or "").strip()
            brand = _clean_trunc(row.get("brand_name"), 255, stats, "brand_name")
            if not ext or not brand:
                continue
            uid = deterministic_uuid(ext)
            drug_id_by_ext[ext] = uid
            if uid in existing_drugs:
                continue
            ing_entries = drug_ings_raw.get(ext, [])
            generics = [ing_name_by_ext[e[0]] for e in ing_entries if e[0] in ing_name_by_ext]
            strengths = [e[1] for e in ing_entries if e[1]]
            generic_name = _clean_trunc(" + ".join(dict.fromkeys(generics)), 255, stats, "generic_name")
            strength = _clean_trunc(" / ".join(dict.fromkeys(strengths)), 100, stats, "strength")
            db.add(Drugs(
                id=uid,
                brand_name=brand,
                normalized_brand_name=brand.lower()[:255],
                generic_name=generic_name,
                dosage_form=_clean_trunc(row.get("dosage_form"), 100, stats, "dosage_form"),
                strength=strength,
                manufacturer=_clean_trunc(row.get("manufacturer"), 255, stats, "manufacturer"),
                country=_clean_trunc(row.get("origin_country"), 100, stats, "country"),
                registration_number=_clean_trunc(row.get("registration_number"), 100, stats, "registration_number"),
                source_id=source_id_map.get((row.get("source_id") or "").strip()),
                created_at=now,
            ))
            existing_drugs.add(uid)
            stats["drugs"] += 1
            pending += 1
            if pending >= batch_size:
                db.commit()
                pending = 0
    db.commit()

    # 5. DrugIngredients (PK: drug_id, ingredient_id)
    existing_links = set(db.query(DrugIngredients.drug_id, DrugIngredients.ingredient_id).all())
    pending = 0
    for d_ext, entries in drug_ings_raw.items():
        d_uid = drug_id_by_ext.get(d_ext)
        if d_uid is None:
            continue
        for i_ext, _, amt, unit in entries:
            i_uid = ing_id_by_ext.get(i_ext)
            if i_uid is None or (d_uid, i_uid) in existing_links:
                continue
            db.add(DrugIngredients(drug_id=d_uid, ingredient_id=i_uid, amount=amt, unit=unit))
            existing_links.add((d_uid, i_uid))
            stats["drug_ingredients"] += 1
            pending += 1
            if pending >= batch_size:
                db.commit()
                pending = 0
    db.commit()

    # 6. DrugInteractions (canonical order: ingredient_a_id < ingredient_b_id)
    existing_pairs = set(db.query(DrugInteractions.ingredient_a_id, DrugInteractions.ingredient_b_id).all())
    has_locator_col = hasattr(DrugInteractions, "evidence_locator")
    pending = 0
    with (data_dir / "ddi_rules.csv").open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            ext = (row.get("external_id") or "").strip()
            a_uid = ing_id_by_ext.get((row.get("ingredient_a_external_id") or "").strip())
            b_uid = ing_id_by_ext.get((row.get("ingredient_b_external_id") or "").strip())
            if not ext or not a_uid or not b_uid or a_uid == b_uid:
                continue
            if a_uid > b_uid:
                a_uid, b_uid = b_uid, a_uid
                stats["ddi_swapped_order"] += 1
            if (a_uid, b_uid) in existing_pairs:
                continue
            severity = (row.get("severity") or "").strip().upper()
            if severity not in VALID_SEVERITIES:
                stats["ddi_skipped_invalid_severity"] += 1
                continue
            source_uuid = source_id_map.get((row.get("source_id") or "").strip())
            if source_uuid is None:
                stats["ddi_missing_source"] += 1
            locator = (row.get("evidence_locator") or "").strip() or None
            if locator is None:
                stats["ddi_missing_evidence_locator"] += 1
            kwargs: Dict[str, Any] = {
                "id": deterministic_uuid(ext),
                "ingredient_a_id": a_uid,
                "ingredient_b_id": b_uid,
                "severity": severity,
                "description": (row.get("description") or "").strip() or f"Tương tác mức độ {severity}.",
                "mechanism": (row.get("mechanism") or "").strip() or None,
                "recommendation": (row.get("recommendation") or "").strip() or None,
                "source_id": source_uuid,
                "created_at": now,
            }
            if has_locator_col:
                kwargs["evidence_locator"] = locator
            db.add(DrugInteractions(**kwargs))
            existing_pairs.add((a_uid, b_uid))
            stats["ddi_rules"] += 1
            pending += 1
            if pending >= batch_size:
                db.commit()
                pending = 0
    db.commit()
    if stats.get("ddi_missing_evidence_locator") or stats.get("ddi_missing_source"):
        logger.warning(
            "DDI import metadata gaps: missing_evidence_locator=%s, missing_source=%s",
            stats.get("ddi_missing_evidence_locator", 0),
            stats.get("ddi_missing_source", 0),
        )
    return dict(stats)


def main() -> None:
    parser = argparse.ArgumentParser(description="Import m2-data-v1.0.0 into VitaP v3.1 database.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "sandbox" / "vt1_data_lab" / "m2-data-v1.0.0",
    )
    args = parser.parse_args()
    db = SessionLocal()
    try:
        summary = import_m2_dataset(db, args.data_dir)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    finally:
        db.close()


if __name__ == "__main__":
    main()
