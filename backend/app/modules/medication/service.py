"""Medication and Prescription OCR domain service."""
from datetime import datetime, timedelta, timezone
import io
import logging
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException

from app.core.config import settings
from app.integrations.storage import LocalPrivateStorage
from app.modules.medication.prescriptions import owned_prescription
from app.modules.auth.models import GuestSession, User
from app.modules.auth.router import AuthError, Principal
from app.modules.medication.models import AuditLogs, Drugs, OcrJobItems, OcrJobs, PrescriptionItems, Prescriptions
from app.modules.medication.schemas import (
    OcrJobErrorDTO,
    OcrJobItemDTO,
    OcrJobResponse,
    PrescriptionUploadResponse,
    OcrReviewRequest,
    OcrReviewResponse,
)
from app.services.fuzzy_matcher import calculate_similarity
from app.services.ocr.scanner import extract_full_prescription
from app.services.ocr.schemas import MedicationItem
from app.shared.principal import require_ai_consent
from app.workers.models import BackgroundJob

logger = logging.getLogger(__name__)
DEFAULT_LASA_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("prednisone", "prednisolone"),
    ("prednison", "prednisolon"),
    ("losec", "lasix"),
    ("amlodipine", "amiloride"),
    ("amlodipin", "amilorid"),
    ("cefixime", "cefalexin"),
    ("cefixim", "cefalexin"),
    ("cefuroxime", "cefotaxime"),
    ("cefuroxim", "cefotaxim"),
    ("cefotaxime", "ceftriaxone"),
    ("cefotaxim", "ceftriaxon"),
    ("clonidine", "clozapine"),
    ("clonidin", "clozapin"),
    ("glipizide", "glyburide"),
    ("glipizid", "glyburid"),
    ("tramadol", "trazodone"),
    ("tramadol", "trazodon"),
    ("hydralazine", "hydroxyzine"),
    ("hydralazin", "hydroxyzin"),
    ("zyrtec", "zantac"),
    ("daonil", "danazol"),
    ("metformin", "metronidazole"),
    ("metformin", "metronidazol"),
    ("celebrex", "celexa"),
    ("enalapril", "ramipril"),
    ("perindopril", "ramipril"),
    ("atorvastatin", "rosuvastatin"),
    ("atorvastatin", "simvastatin"),
    ("paracetamol", "pantoprazole"),
    ("paracetamol", "pantoprazol"),
    ("novoxim", "novocain"),
    ("augmentin", "amoxicillin"),
    ("diclofenac", "diazepam"),
    ("carbamazepine", "oxcarbazepine"),
    ("lamictal", "lamisil"),
    ("xanax", "zantac"),
    ("vinblastine", "vincristine"),
    ("dopamine", "dobutamine"),
    ("ephedrine", "epinephrine"),
)
_LASA_PAIR_SET = {
    (a.lower(), b.lower()) for a, b in DEFAULT_LASA_PAIRS
} | {
    (b.lower(), a.lower()) for a, b in DEFAULT_LASA_PAIRS
}

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
DEFAULT_DRAFT_TTL_HOURS = 24


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fold_vi(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", (text or "").lower().replace("đ", "d"))
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def _extract_strength_parts(text: Optional[str]) -> Tuple[Tuple[str, str], ...]:
    """Extract canonicalized (number, unit) pairs so 0,5g == 500mg, 500mg != 500mcg, and order-insensitive."""
    if not text:
        return ()
    unit_map = {"µg": "mcg", "ug": "mcg", "ui": "iu"}
    parts: List[Tuple[str, str]] = []
    for num_raw, unit_raw in re.findall(r"(\d+(?:[.,]\d+)?)\s*(mg|g|mcg|µg|ug|ml|iu|ui|mmol|%)?", text.lower()):
        unit = unit_map.get(unit_raw, unit_raw)
        try:
            val = float(num_raw.replace(",", "."))
            if unit == "g":
                val = val * 1000.0
                unit = "mg"
            num = f"{val:.6f}".rstrip("0").rstrip(".")
        except ValueError:
            num = num_raw.replace(",", ".")
            if "." in num:
                num = num.rstrip("0").rstrip(".")
        parts.append((num, unit))
    parts.sort(key=lambda pair: (pair[1], pair[0]))
    return tuple(parts)


def _to_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

def _truncate(value: Optional[str], max_len: int) -> Optional[str]:
    if not value:
        return None
    text = value.strip()
    return text[:max_len] if text else None

def _to_item_dto(item: OcrJobItems) -> OcrJobItemDTO:
    return OcrJobItemDTO(
        id=item.id,
        item_order=item.item_order,
        extracted_name=item.extracted_name,
        extracted_strength=item.extracted_strength,
        extracted_dosage=item.extracted_dosage,
        frequency=item.frequency,
        duration_days=item.duration_days,
        route=item.route,
        instructions=item.instructions,
        confidence=float(item.confidence) if item.confidence is not None else None,
        bounding_box=item.bounding_box,
        candidate_drug_id=item.candidate_drug_id,
        resolution_status=item.resolution_status,
        field_confidences=item.field_confidences,
        candidates=item.candidates,
    )


class MedicationOcrService:
    def __init__(self, storage_root: Optional[str] = None):
        self.storage = LocalPrivateStorage(storage_root or settings.STORAGE_ROOT)

    @staticmethod
    def verify_ocr_consent(principal: Principal, db: Session) -> None:
        """Ensure USER has active AI-processing consent or GUEST accepted consent."""
        kind = principal.kind.upper()
        if kind == "USER":
            user = db.get(User, principal.id)
            if user is None:
                raise AuthError(401, "INVALID_TOKEN", "Token không hợp lệ")
            require_ai_consent(user, db)
        elif kind == "GUEST":
            session = db.get(GuestSession, principal.id)
            if session is None or not session.consent_accepted:
                raise AuthError(403, "CONSENT_REQUIRED", "Cần đồng ý xử lý dữ liệu AI")
        else:
            raise AuthError(401, "AUTH_REQUIRED", "Cần đăng nhập hoặc cung cấp phiên Guest để quét đơn thuốc")

    @classmethod
    def sanitize_image_bytes(cls, image_bytes: bytes) -> Tuple[str, bytes]:
        """Validate image and re-encode without EXIF/GPS or ancillary metadata."""
        if not image_bytes:
            raise HTTPException(status_code=422, detail="INVALID_IMAGE: Tệp ảnh tải lên bị rỗng")
        if len(image_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Tệp quá lớn, tối đa 10 MiB")

        if image_bytes.startswith(b"\xff\xd8\xff"):
            expected_format = "JPEG"
            mime_type = "image/jpeg"
        elif image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            expected_format = "PNG"
            mime_type = "image/png"
        else:
            raise HTTPException(status_code=415, detail="Định dạng tệp không được hỗ trợ (chỉ nhận JPEG/PNG)")

        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                if img.format != expected_format:
                    raise HTTPException(status_code=415, detail="Định dạng tệp không khớp (chỉ nhận JPEG/PNG)")
                if img.width * img.height > MAX_IMAGE_PIXELS:
                    raise HTTPException(
                        status_code=422,
                        detail="INVALID_IMAGE: Độ phân giải ảnh quá lớn (tối đa 25 MP)",
                    )
                img.load()
                oriented = ImageOps.exif_transpose(img)
                if oriented.mode == "P" or "A" in oriented.getbands():
                    rgba = oriented.convert("RGBA")
                    rgb_img = Image.new("RGB", rgba.size, (255, 255, 255))
                    rgb_img.paste(rgba, mask=rgba.getchannel("A"))
                else:
                    rgb_img = oriented.convert("RGB")
                clean_img = Image.fromarray(np.asarray(rgb_img))
                out = io.BytesIO()
                if expected_format == "JPEG":
                    clean_img.save(out, format="JPEG", quality=95)
                else:
                    clean_img.save(out, format="PNG")
                sanitized_bytes = out.getvalue()
        except HTTPException:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
            raise HTTPException(status_code=422, detail="INVALID_IMAGE: Tệp ảnh bị hỏng hoặc không thể giải mã")

        return mime_type, sanitized_bytes

    @classmethod
    def validate_image_bytes(cls, image_bytes: bytes) -> str:
        """Validate size (<= 10 MiB), magic bytes, and full image decode integrity."""
        mime_type, _ = cls.sanitize_image_bytes(image_bytes)
        return mime_type

    @staticmethod
    def _query_candidate_drugs(
        db: Session, query_name: str, allow_catalog_fallback: bool = True
    ) -> List[Drugs]:
        """Query candidate drugs via PostgreSQL pg_trgm GIN indexes or SQLite trigram LIKE filters."""
        cleaned = (query_name or "").strip().lower()
        if not cleaned:
            return []

        escaped = _escape_like(cleaned)
        dialect = db.bind.dialect.name if db.bind is not None else ""
        results: List[Drugs] = []
        seen_ids = set()

        if dialect == "postgresql":
            # Use raw indexed columns with pg_trgm '%' / ILIKE so idx_drugs_brand_name_trgm
            # and idx_drugs_generic_name_trgm Bitmap Index Scans are used instead of seq scans.
            sim_brand = func.similarity(Drugs.brand_name, cleaned)
            sim_generic = func.similarity(func.coalesce(Drugs.generic_name, ""), cleaned)
            best_sim = func.greatest(sim_brand, sim_generic)
            results = (
                db.query(Drugs)
                .filter(
                    or_(
                        Drugs.brand_name.op("%")(cleaned),
                        Drugs.generic_name.op("%")(cleaned),
                        Drugs.brand_name.ilike(f"%{escaped}%", escape="\\"),
                        Drugs.generic_name.ilike(f"%{escaped}%", escape="\\"),
                    )
                )
                .order_by(best_sim.desc(), Drugs.brand_name.asc())
                .limit(25)
                .all()
            )
            seen_ids = {drug.id for drug in results}
        else:
            # SQLite / generic SQL prefilter: Tier 1 exact/prefix match + Tier 2 trigram fallback
            tokens = [t for t in cleaned.replace("-", " ").replace(".", " ").split() if len(t) >= 2]
            primary_tok = tokens[0] if tokens else cleaned
            escaped_primary = _escape_like(primary_tok)
            tier1_filters = [
                Drugs.normalized_brand_name.ilike(f"{escaped}%", escape="\\"),
                Drugs.brand_name.ilike(f"{escaped}%", escape="\\"),
                Drugs.generic_name.ilike(f"{escaped}%", escape="\\"),
                Drugs.normalized_brand_name.ilike(f"%{escaped}%", escape="\\"),
                Drugs.brand_name.ilike(f"%{escaped}%", escape="\\"),
                Drugs.generic_name.ilike(f"%{escaped}%", escape="\\"),
            ]
            if primary_tok and primary_tok != cleaned:
                tier1_filters.extend([
                    Drugs.normalized_brand_name.ilike(f"{escaped_primary}%", escape="\\"),
                    Drugs.brand_name.ilike(f"{escaped_primary}%", escape="\\"),
                    Drugs.generic_name.ilike(f"{escaped_primary}%", escape="\\"),
                ])

            for drug in db.query(Drugs).filter(or_(*tier1_filters)).limit(50).all():
                if drug.id not in seen_ids:
                    seen_ids.add(drug.id)
                    results.append(drug)

            alnum = "".join(ch for ch in cleaned if ch.isalnum())
            grams = set()
            if len(alnum) <= 3:
                grams.add(alnum or cleaned)
            else:
                grams.add(alnum[:4] if len(alnum) >= 4 else alnum[:3])
                grams.add(alnum[1:4])
                grams.add(alnum[-4:] if len(alnum) >= 4 else alnum[-3:])
            for tok in tokens:
                if len(tok) >= 3:
                    grams.add(tok[:4] if len(tok) >= 4 else tok[:3])

            filters = []
            for g in grams:
                if not g:
                    continue
                pattern = f"%{_escape_like(g)}%"
                filters.append(Drugs.normalized_brand_name.ilike(pattern, escape="\\"))
                filters.append(Drugs.brand_name.ilike(pattern, escape="\\"))
                filters.append(Drugs.generic_name.ilike(pattern, escape="\\"))

            if filters and len(results) < 100:
                for drug in db.query(Drugs).filter(or_(*filters)).limit(100 - len(results)).all():
                    if drug.id not in seen_ids:
                        seen_ids.add(drug.id)
                        results.append(drug)

        # Shared accent-insensitive fallback (PostgreSQL unaccent + SQLite vitap_fold)
        if not results and allow_catalog_fallback:
            from app.modules.medication.catalog_search import CatalogSearch

            page = CatalogSearch(db).drugs(cleaned, None, 1, 25)
            hit_ids = [item.id for item in page.items if item.id not in seen_ids]
            if hit_ids:
                results.extend(db.query(Drugs).filter(Drugs.id.in_(hit_ids)).all())
        return results

    @staticmethod
    def _extract_name_parts(raw_name: str) -> List[str]:
        """Split BHYT 'Generic (Brand)' strings into full, inner brand, and outer generic query parts."""
        parts: List[str] = []
        if raw_name:
            parts.append(raw_name)
        for inner in re.findall(r"\(([^)]+)\)", raw_name):
            cleaned_inner = re.sub(r"\s+", " ", inner).strip(" -:,+")
            if cleaned_inner and sum(ch.isalpha() for ch in cleaned_inner) >= 2 and cleaned_inner not in parts:
                parts.append(cleaned_inner)
        if "(" in raw_name and ")" in raw_name:
            outer = re.sub(r"\([^)]*\)", " ", raw_name)
            cleaned_outer = re.sub(r"\s+", " ", outer).strip(" -:,+")
            if cleaned_outer and sum(ch.isalpha() for ch in cleaned_outer) >= 2 and cleaned_outer not in parts:
                parts.append(cleaned_outer)
        return parts

    @classmethod
    def _resolve_drug_entity(cls, med: Any, db: Session) -> Tuple[Optional[UUID], str, List[Dict[str, Any]]]:
        """Resolve extracted medication against brand_name and generic_name with LASA safety guard."""
        raw_name = (med.drug_name or "").strip()
        raw_strength = (med.strength or "").strip()
        q_strength_parts = _extract_strength_parts(raw_strength)

        base_names = cls._extract_name_parts(raw_name)
        query_variants: List[str] = []
        compact_str = raw_strength.replace(" ", "") if raw_strength else ""
        num_prefix = "".join(ch for ch in compact_str if ch.isdigit() or ch in ".,/") if compact_str else ""
        for base in base_names:
            if base not in query_variants:
                query_variants.append(base)
            if raw_strength:
                for variant in (
                    f"{base} {raw_strength}".strip(),
                    f"{base} {compact_str}".strip(),
                    f"{base} {num_prefix}".strip() if num_prefix else "",
                ):
                    if variant and variant not in query_variants:
                        query_variants.append(variant)

        candidate_drugs: List[Drugs] = []
        seen_cand_ids = set()
        for base in base_names:
            for drug in cls._query_candidate_drugs(db, base, allow_catalog_fallback=False):
                if drug.id not in seen_cand_ids:
                    seen_cand_ids.add(drug.id)
                    candidate_drugs.append(drug)
        if not candidate_drugs and base_names:
            # Run accent-insensitive CatalogSearch fallback at most once (prefer inner brand name if split)
            fallback_query = base_names[1] if len(base_names) > 1 else base_names[0]
            for drug in cls._query_candidate_drugs(db, fallback_query, allow_catalog_fallback=True):
                if drug.id not in seen_cand_ids:
                    seen_cand_ids.add(drug.id)
                    candidate_drugs.append(drug)

        best_match_id: Optional[UUID] = None
        best_rank: Tuple[float, bool] = (0.0, False)
        best_score = 0.0
        best_first_char_ok = False
        best_strength_conflict = False
        ranked_candidates: List[Tuple[bool, float, Dict[str, Any]]] = []

        for drug in candidate_drugs:
            brand_target = drug.normalized_brand_name or drug.brand_name or ""
            generic_target = drug.generic_name or ""
            drug_strength_parts = _extract_strength_parts(drug.strength)
            strength_conflict = bool(q_strength_parts and drug_strength_parts and q_strength_parts != drug_strength_parts)

            scores: List[Tuple[float, str, str]] = []
            for qv in query_variants:
                qv_fold = _fold_vi(qv)
                if brand_target:
                    scores.append((calculate_similarity(qv_fold, _fold_vi(brand_target)), brand_target, qv_fold))
                if generic_target:
                    scores.append((calculate_similarity(qv_fold, _fold_vi(generic_target)), generic_target, qv_fold))

            if not scores:
                continue

            score, matched_target, matched_qv_fold = max(scores, key=lambda item: item[0])
            q_first = next((ch for ch in matched_qv_fold if ch.isalnum()), "")
            t_norm = _fold_vi(matched_target.strip())
            t_first = next((ch for ch in t_norm if ch.isalnum()), "")
            first_char_ok = bool(q_first and t_first and q_first == t_first)

            if score >= 0.6:
                ranked_candidates.append((
                    not strength_conflict,
                    score,
                    {
                        "drug_id": str(drug.id),
                        "brand_name": drug.brand_name,
                        "generic_name": drug.generic_name,
                        "strength": drug.strength,
                        "score": round(score, 3),
                    },
                ))
            cand_rank = (round(score, 4), not strength_conflict)
            if cand_rank > best_rank:
                best_rank = cand_rank
                best_score = score
                best_match_id = drug.id
                best_first_char_ok = first_char_ok
                best_strength_conflict = strength_conflict

        ranked_candidates.sort(key=lambda item: (round(item[1], 4), item[0]), reverse=True)
        candidates_list = [item[2] for item in ranked_candidates]
        ambiguous_tie = False
        lasa_pair_risk = False
        if len(ranked_candidates) >= 2 and ranked_candidates[0][0] == ranked_candidates[1][0]:
            top0, top1 = candidates_list[0], candidates_list[1]
            id0 = _fold_vi(top0.get("generic_name") or top0.get("brand_name") or "")
            id1 = _fold_vi(top1.get("generic_name") or top1.get("brand_name") or "")
            if (ranked_candidates[0][1] - ranked_candidates[1][1]) < 0.05:
                ambiguous_tie = id0 != id1
            if id0 != id1 and best_score < 0.98:
                n0_tokens = set(_fold_vi(f"{top0.get('brand_name') or ''} {top0.get('generic_name') or ''}").split())
                n1_tokens = set(_fold_vi(f"{top1.get('brand_name') or ''} {top1.get('generic_name') or ''}").split())
                for t0 in n0_tokens:
                    for t1 in n1_tokens:
                        if (t0, t1) in _LASA_PAIR_SET:
                            lasa_pair_risk = True
                            break
                    if lasa_pair_risk:
                        break

        if (
            best_score >= 0.85
            and (best_score >= 0.99 or best_first_char_ok)
            and not best_strength_conflict
            and not ambiguous_tie
            and not lasa_pair_risk
        ):
            resolution_status = "MATCHED"
            candidate_drug_id = best_match_id
        elif best_score >= 0.60:
            resolution_status = "AMBIGUOUS"
            candidate_drug_id = None
        else:
            resolution_status = "UNRESOLVED_DRUG"
            candidate_drug_id = None

        return candidate_drug_id, resolution_status, candidates_list[:3]

    def process_prescription_upload(
        self,
        image_bytes: bytes,
        principal: Principal,
        db: Session,
        ip_address: Optional[str] = None,
    ) -> PrescriptionUploadResponse:
        """Persist an image and enqueue durable OCR work."""
        self.verify_ocr_consent(principal, db)
        file_type, sanitized_bytes = self.sanitize_image_bytes(image_bytes)
        storage_key = self.storage.put(sanitized_bytes)

        now = datetime.now(timezone.utc)
        is_user = principal.kind.upper() == "USER"
        is_guest = principal.kind.upper() == "GUEST"
        expires_at: Optional[datetime] = None
        if is_guest:
            expires_at = now + timedelta(hours=DEFAULT_DRAFT_TTL_HOURS)
            guest_session = db.get(GuestSession, principal.id)
            if guest_session and guest_session.expires_at:
                expires_at = min(expires_at, _to_utc(guest_session.expires_at))

        prescription = Prescriptions(
            id=uuid4(),
            user_id=principal.id if is_user else None,
            guest_session_id=principal.id if is_guest else None,
            is_guest=is_guest,
            original_file_url=storage_key,
            file_type=file_type,
            status="UPLOADED",
            source_type="IMAGE_UPLOAD",
            expires_at=expires_at,
            created_at=now,
        )
        mode = settings.OCR_MODE.lower()
        if mode in {"printed", "hybrid"}:
            model_name, model_version = "PaddleOCR", "3.3.0"
        else:
            model_name = settings.GEMINI_VISION_MODEL
            model_version = model_name
        ocr_job = OcrJobs(
            id=uuid4(),
            prescription_id=prescription.id,
            model_name=model_name,
            model_version=model_version,
            status="PENDING",
            created_at=now,
        )
        try:
            db.add(prescription)
            db.flush()
            db.add(ocr_job)
            db.flush()
            db.add(BackgroundJob(
                kind="PROCESS_OCR",
                payload={"ocr_job_id": str(ocr_job.id)},
                status="PENDING",
            ))
            db.add(AuditLogs(
                user_id=principal.id if is_user else None,
                guest_session_id=principal.id if is_guest else None,
                action="OCR_UPLOAD",
                resource_type="prescription",
                resource_id=prescription.id,
                ip_address=ip_address,
                created_at=now,
            ))
            db.commit()
        except Exception:
            db.rollback()
            self.storage.delete(storage_key)
            raise

        return PrescriptionUploadResponse(
            prescription_id=prescription.id,
            job_id=ocr_job.id,
            prescription_status=prescription.status,
            job_status=ocr_job.status,
            expires_at=_to_utc(prescription.expires_at),
            poll_after_seconds=1,
            items=[],
        )


    def process_ocr_job(self, ocr_job_id: UUID, db: Session) -> None:
        """Run one queued OCR job. Safe to retry after a worker lease expires."""
        job = db.query(OcrJobs).filter(OcrJobs.id == ocr_job_id).with_for_update().first()
        if job is None:
            raise ValueError("OCR_JOB_NOT_FOUND")
        if job.status == "COMPLETED":
            return
        prescription = db.get(Prescriptions, job.prescription_id)
        if prescription is None or not prescription.original_file_url:
            raise ValueError("OCR_IMAGE_NOT_FOUND")
        if prescription.user_id:
            self.verify_ocr_consent(Principal(kind="USER", id=prescription.user_id), db)
        elif prescription.guest_session_id:
            self.verify_ocr_consent(Principal(kind="GUEST", id=prescription.guest_session_id), db)
            guest_session = db.get(GuestSession, prescription.guest_session_id)
            if guest_session.expires_at and _to_utc(guest_session.expires_at) <= datetime.now(timezone.utc):
                raise ValueError("GUEST_SESSION_EXPIRED")
        else:
            raise ValueError("OCR_OWNER_NOT_FOUND")

        job.status = "PROCESSING"
        job.started_at = datetime.now(timezone.utc)
        job.error_message = None
        db.query(OcrJobItems).filter(OcrJobItems.ocr_job_id == job.id).delete(synchronize_session=False)
        db.commit()

        image_bytes = self.storage.read(prescription.original_file_url)
        # OCR must always process the uploaded image; global demo AI settings never
        # substitute fixture output for a user's prescription.
        parsed = extract_full_prescription(image_bytes, mode=settings.OCR_MODE, use_mock=False)
        logger.info(
            "ocr_job_extracted job_id=%s mode=%s model=%s fallback=%s reason=%s meds=%d timings_ms=%s",
            ocr_job_id,
            settings.OCR_MODE,
            parsed.model_name,
            parsed.fallback_triggered,
            parsed.fallback_reason or "-",
            len(parsed.medications),
            parsed.stage_timings_ms or {},
        )

        # Re-acquire row lock after long OCR/VLM call to prevent duplicate OcrJobItems on lease retry
        job = (
            db.query(OcrJobs)
            .filter(OcrJobs.id == ocr_job_id)
            .execution_options(populate_existing=True)
            .with_for_update()
            .first()
        )
        if job is None or job.status == "COMPLETED":
            return
        db.query(OcrJobItems).filter(OcrJobItems.ocr_job_id == job.id).delete(synchronize_session=False)

        if parsed.model_name:
            job.model_name = _truncate(parsed.model_name, 100)
        if parsed.model_version:
            job.model_version = _truncate(parsed.model_version, 100)
        prescription.raw_ocr_text = parsed.raw_text
        prescription.healthcare_facility = _truncate(parsed.facility_name, 255)

        confidences: List[float] = []
        for idx, med in enumerate(parsed.medications):
            med_conf = med.confidence if med.confidence is not None else 0.9
            confidences.append(med_conf)
            candidate_drug_id, resolution_status, top_candidates = self._resolve_drug_entity(med, db)

            dosage = (
                f"{med.quantity} {med.unit}"
                if med.quantity and med.unit
                else (str(med.quantity) if med.quantity else med.unit)
            )            
            db.add(OcrJobItems(
                id=uuid4(),
                ocr_job_id=job.id,
                item_order=idx + 1,
                extracted_name=_truncate(med.drug_name, 255) or "",
                extracted_strength=_truncate(med.strength, 100),
                extracted_dosage=dosage,
                instructions=med.instructions,
                confidence=med_conf,
                bounding_box=med.bbox,
                candidate_drug_id=candidate_drug_id,
                resolution_status=resolution_status,
                field_confidences=med.field_confidences,
                candidates=top_candidates or None,
                created_at=datetime.now(timezone.utc),
            ))

        job.status = "COMPLETED"
        job.confidence = round(sum(confidences) / len(confidences), 4) if confidences else 0.0
        job.completed_at = datetime.now(timezone.utc)
        prescription.status = "PENDING_REVIEW"
        prescription.updated_at = datetime.now(timezone.utc)
        db.commit()

    def get_ocr_job(self, job_id: UUID, principal: Principal, db: Session) -> OcrJobResponse:
        """Fetch OCR job details ensuring ownership boundary."""
        job = db.query(OcrJobs).filter(OcrJobs.id == job_id).first()
        if not job:
            raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ OCR")

        owned_prescription(db, principal, job.prescription_id)

        items = db.query(OcrJobItems).filter(OcrJobItems.ocr_job_id == job.id).order_by(OcrJobItems.item_order).all()

        items_dto = [_to_item_dto(item) for item in items]

        error_dto = None
        if job.status == "FAILED" and job.error_message:
            error_dto = OcrJobErrorDTO(
                code=job.error_message,
                message="Không thể xử lý nhận dạng đơn thuốc",
            )

        return OcrJobResponse(
            id=job.id,
            prescription_id=job.prescription_id,
            status=job.status,
            model_name=job.model_name,
            model_version=job.model_version,
            confidence=float(job.confidence) if job.confidence is not None else None,
            started_at=_to_utc(job.started_at),
            completed_at=_to_utc(job.completed_at),
            created_at=_to_utc(job.created_at),
            error=error_dto,
            items=items_dto,
        )

    def save_ocr_review(
        self,
        job_id: UUID,
        principal: Principal,
        request: OcrReviewRequest,
        db: Session,
        ip_address: Optional[str] = None,
    ) -> OcrReviewResponse:
        job = db.get(OcrJobs, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ OCR")
        prescription = owned_prescription(db, principal, job.prescription_id, lock=True)
        kind = principal.kind.upper()
        if job.status != "COMPLETED" or prescription.status != "PENDING_REVIEW":
            raise HTTPException(status_code=409, detail="Tác vụ OCR chưa hoàn tất")
        if kind == "USER":
            self.verify_ocr_consent(principal, db)
        source_ids = [row.source_ocr_item_id for row in request.items if row.source_ocr_item_id]
        if len(source_ids) != len(set(source_ids)):
            raise HTTPException(status_code=422, detail="Mục OCR nguồn bị lặp")
        source_items_by_id: Dict[UUID, OcrJobItems] = {}
        if source_ids:
            source_rows = (
                db.query(OcrJobItems)
                .filter(
                    OcrJobItems.ocr_job_id == job.id,
                    OcrJobItems.id.in_(source_ids),
                )
                .all()
            )
            source_items_by_id = {item.id: item for item in source_rows}
            if set(source_items_by_id.keys()) != set(source_ids):
                raise HTTPException(status_code=422, detail="Mục OCR nguồn không thuộc tác vụ này")

        from app.modules.health.models import MedicationCourses

        linked_course = (
            db.query(MedicationCourses.id)
            .join(PrescriptionItems, MedicationCourses.prescription_item_id == PrescriptionItems.id)
            .filter(PrescriptionItems.prescription_id == prescription.id)
            .first()
        )
        if linked_course is not None:
            raise HTTPException(
                status_code=409,
                detail="Đơn thuốc đã gắn với liệu trình uống thuốc, không thể ghi đè danh sách thuốc",
            )
        db.query(PrescriptionItems).filter(PrescriptionItems.prescription_id == prescription.id).delete(synchronize_session=False)
        now = datetime.now(timezone.utc)
        for row in request.items:
            name = row.extracted_name.strip()
            if not name:
                raise HTTPException(status_code=422, detail="Tên thuốc không được để trống")
            if row.unresolved:
                drug_id, resolution_status = None, "UNRESOLVED_DRUG"
            elif row.selected_drug_id is not None:
                selected_drug = db.get(Drugs, row.selected_drug_id)
                if selected_drug is None:
                    raise HTTPException(status_code=422, detail="Thuốc được chọn không tồn tại trong danh mục")
                drug_id, resolution_status = selected_drug.id, "MATCHED"
            else:
                drug_id, resolution_status, _ = self._resolve_drug_entity(
                    MedicationItem(
                        drug_name=name,
                        strength=row.extracted_strength,
                        confidence=row.confidence if row.confidence is not None else 1.0,
                        instructions=row.instructions,
                    ),
                    db,
                )
                if resolution_status != "MATCHED":
                    drug_id, resolution_status = None, "UNRESOLVED_DRUG"

            src_item = source_items_by_id.get(row.source_ocr_item_id) if row.source_ocr_item_id else None
            if src_item is not None:
                unchanged = (
                    name == (src_item.extracted_name or "").strip()
                    and (row.extracted_strength or None) == (src_item.extracted_strength or None)
                    and (row.extracted_dosage or None) == (src_item.extracted_dosage or None)
                    and (row.instructions or None) == (src_item.instructions or None)
                )
                verification_status = "VERIFIED_BY_USER" if unchanged else "EDITED_BY_USER"
                source_type = "OCR" if unchanged else "MANUAL_EDIT"
                item_confidence = float(src_item.confidence) if src_item.confidence is not None else row.confidence
            else:
                verification_status = "EDITED_BY_USER"
                source_type = "MANUAL_ENTRY"
                item_confidence = None

            db.add(PrescriptionItems(
                prescription_id=prescription.id,
                drug_id=drug_id,
                extracted_name=name,
                extracted_strength=row.extracted_strength,
                extracted_dosage=row.extracted_dosage,
                frequency=row.frequency,
                duration_days=row.duration_days,
                route=row.route,
                instructions=row.instructions,
                confidence=item_confidence,
                resolution_status=resolution_status,
                verification_status=verification_status,
                source_ocr_item_id=row.source_ocr_item_id,
                source_type=source_type,
                created_at=now,
                updated_at=now,
            ))
        prescription.status = "PENDING_REVIEW"
        prescription.updated_at = now
        db.add(AuditLogs(
            user_id=principal.id if kind == "USER" else None,
            guest_session_id=principal.id if kind == "GUEST" else None,
            action="OCR_REVIEW",
            resource_type="prescription",
            resource_id=prescription.id,
            ip_address=ip_address,
            created_at=now,
        ))
        db.commit()
        return OcrReviewResponse(prescription_id=prescription.id, saved_items=len(request.items), status=prescription.status)
