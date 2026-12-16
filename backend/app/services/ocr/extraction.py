"""M4. Information Extraction Module (Convert OCR/VLM outputs into structured PrescriptionData)."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from difflib import SequenceMatcher
import logging
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar, Union

from .ocr import HAS_PADDLE, PrintedOCREngine, _FOOTER_FUZZY_RE
from .preprocessing import load_image, preprocess_image, resize_image
from .schemas import MedicationItem, PrescriptionData
from .vision_model import (
    TextLlmParserEngine,
    VisionModelEngine,
    VlmQuotaExceededError,
    _resolve_gemini_api_key,
)
from app.core.config import settings

logger = logging.getLogger(__name__)

_UNIT = r"(?:(?:mg|g|mcg|µg|ug|ml|iu|ui|mmol)(?!\w)|%)"
STRENGTH_PATTERN = re.compile(
    rf"\b(\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)?\s*{_UNIT}"
    rf"(?:\s*[\+/]\s*\d+(?:[.,]\d+)?\s*{_UNIT}?|\s*,\s*\d+(?:[.,]\d+)?\s*{_UNIT})*)",
    re.IGNORECASE,
)
_STRENGTH_COMMA_SEP = re.compile(rf"({_UNIT})\s*,\s*(?=\d)", re.IGNORECASE)
_CANONICAL_UNITS = {
    "vien": "Viên",
    "hop": "Hộp",
    "goi": "Gói",
    "ong": "Ống",
    "lo": "Lọ",
    "chai": "Chai",
    "tuyp": "Tuýp",
    "vi": "Vỉ",
}
QTY_UNIT_PATTERN = re.compile(
    r"(?:số lượng|so luong|sl|x|:)?\s*(\d+)\s*(viên|vien|hộp|hop|gói|goi|ống|ong|lọ|lo|chai|tuýp|tuyp|vỉ|vi)\b",
    re.IGNORECASE,
)
_INLINE_QTY_UNIT_STRIP_RE = re.compile(
    r"(?:(?:\b(?:s[ốo]\s*l[ượuo]ng|sl)\s*:?|\bx)\s*\d+\s*"
    r"(?:vi[êéèẻẽẹe]n|h[ộôóòỏõọo]p|g[óòỏõọo]i|[ốôóòỏõọo]ng|l[ọóòỏõo]|chai|tu[ýy]p|v[ỉi])\b"
    r"|\b\d+\s*(?:vi[êéèẻẽẹe]n|h[ộôóòỏõọo]p|g[óòỏõọo]i|[ốôóòỏõọo]ng|l[ọóòỏõo]|chai|tu[ýy]p|v[ỉi])\b)",
    re.IGNORECASE,
)
DOSAGE_SCHEDULE_KEYWORDS = (
    "sáng", "trưa", "chiều", "chiu", "tối", "uống", "ung", "ngày", "lần", "trước", "trưc", "trực", "sau", "ghi chú",
)


def _strip_accents(text: str) -> str:
    """Strip Vietnamese diacritics and normalize đ/Đ -> d for accent-tolerant keyword matching."""
    norm = unicodedata.normalize("NFD", text or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return stripped.replace("đ", "d").replace("Đ", "D")


def _canonicalize_unit(raw_unit: str) -> str:
    key = _strip_accents(raw_unit).lower().strip()
    return _CANONICAL_UNITS.get(key, raw_unit.capitalize())


def _normalize_strength_token(raw_strength: str) -> str:
    # Normalize comma separators between two explicit strengths (e.g. "150mg, 20mg" -> "150mg+20mg")
    # while preserving decimal commas inside numbers (e.g. "12,5mg").
    normalized = _STRENGTH_COMMA_SEP.sub(r"\1+", raw_strength)
    return re.sub(r"\s+", "", normalized)
LINE_PREFIX_PATTERN = re.compile(
    r"^\s*(?:"
    r"(?:0?[1-9]|[1-2]\d)\s*(?:[\.\):]\s*){1,2}(?=[A-Za-zÀ-ỹ(])"
    r"|(?:0?[1-9]|[1-2]\d)\s*[/\-]\s+(?=[A-Za-zÀ-ỹ])"
    r"|(?:0?[1-9]|[1-2]\d)\s+[A-Z]\s+(?=[A-Za-zÀ-ỹ]{2,})"
    r"|[Il]\s*(?:[\.\)]\s*){1,2}(?=[A-Za-zÀ-ỹ])"
    r"|\)\s+(?=[A-Za-zÀ-ỹ])"
    r")"
)
_HEADER_OR_LAB_KEYWORDS = (
    "cân nặng", "chiều cao", "huyết áp", "nhịp tim", "mạch", "thân nhiệt",
    "đường huyết", "cận lâm sàng", "xét nghiệm", "thẻ bảo hiểm", "địa chỉ",
    "mã số", "số phiếu", "toa thuốc", "họ tên", "tuổi", "giới tính",
    "bảo hiểm y tế", "người bệnh", "chẩn đoán", "chấn đoán",
)
_INSTRUCTION_START_PATTERN = re.compile(
    r"^\s*(?:ghi\s*chú|uống|ung|sáng|trưa|chiều|chiu|tối|ngày\s+uống|đường\s+uống|cách\s+dùng|hướng\s+dẫn|liều\s+dùng)\b",
    re.IGNORECASE,
)
_DATE_OR_RATIO_PATTERN = re.compile(
    r"^\s*\d{1,2}\s*/\s*\d{1,2}(?:\s*/\s*\d{2,4})?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*$"
)
_CORRUPTED_UONG_BEFORE_MEAL = re.compile(
    r"(?<![A-Za-zÀ-ỹ])(?:[uúùủũụưứừửữự]\s*[oóòỏõọôốồổỗộơớờởỡợ]{1,2}n?g|[uúùủũụưứừửữự][oóòỏõọôốồổỗộ]{0,2}g)"
    r"(?=\s+(?:tr[ưự]c|trước|sau)\s+(?:khi\s+)?(?:ăn|an)\b)",
    re.IGNORECASE,
)


def _match_case(template: str, replacement: str) -> str:
    if template.isupper():
        return replacement.upper()
    if template[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def _normalize_vi_ocr_instructions(text: str) -> str:
    """Repair deterministic Vietnamese dosage tokens and CTC artifacts from PaddleOCR/VietOCR."""
    out = re.sub(r"[ \t]{2,}", " ", text).strip()
    out = _CORRUPTED_UONG_BEFORE_MEAL.sub(
        lambda m: _match_case(m.group(0), "uống"),
        out,
    )
    out = re.sub(r"\bung\b", lambda m: _match_case(m.group(0), "uống"), out, flags=re.IGNORECASE)
    out = re.sub(r"\bchiu\b", lambda m: _match_case(m.group(0), "chiều"), out, flags=re.IGNORECASE)
    out = re.sub(
        r"\btr[ưự]c(?=\s+(?:khi\s+)?(?:ăn|an)\b)",
        lambda m: _match_case(m.group(0), "trước"),
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"(?<=\d\s)ln\b", lambda m: _match_case(m.group(0), "lần"), out, flags=re.IGNORECASE)
    out = re.sub(r"\bngy\b", lambda m: _match_case(m.group(0), "ngày"), out, flags=re.IGNORECASE)
    out = re.sub(r"\bGhi\s*chú\s*;\s*", "Ghi chú: ", out, flags=re.IGNORECASE)
    out = re.sub(r"(Ghi chú:\s*)uống\b", r"\1Uống", out)
    out = re.sub(r":\s*;\s*", "; ", out)
    out = re.sub(r";\s*;\s*", "; ", out)
    return out.strip()


def _is_non_medication_line(text: str) -> bool:
    """Return True for headers, lab values, dates, standalone quantities, or pure instructions."""
    stripped = text.strip()
    if sum(ch.isalnum() for ch in stripped) < 2:
        return True
    if _DATE_OR_RATIO_PATTERN.match(stripped):
        return True
    low = stripped.lower()
    if any(kw in low for kw in _HEADER_OR_LAB_KEYWORDS):
        return True
    if _is_pure_quantity_part(stripped):
        return True
    if _INSTRUCTION_START_PATTERN.match(stripped):
        return True
    return False


def _is_pure_quantity_part(part: str) -> bool:
    low = _strip_accents(part).lower().strip()
    if "so luong" in low or low.startswith("sl:") or low.startswith("sl "):
        return True
    if any(kw in part.lower() for kw in DOSAGE_SCHEDULE_KEYWORDS):
        return False
    return bool(QTY_UNIT_PATTERN.search(part))


def _looks_like_unindexed_medication_header(text: str, current_block: List[Dict[str, Any]]) -> bool:
    """Detect a new medication header line even when OCR dropped/corrupted its leading index."""
    if _is_non_medication_line(text):
        return False
    strength_match = STRENGTH_PATTERN.search(text)
    if not strength_match:
        return False
    # Must contain real drug-name letters outside the strength token (avoid splitting wrapped "500mg" lines)
    without_strength = STRENGTH_PATTERN.sub("", text)
    if sum(ch.isalpha() for ch in without_strength) < 3:
        return False
    if not current_block:
        return True
    # Only split an existing block if it already accumulated quantity/instruction details or another strength
    has_detail_or_strength = len(current_block) >= 2 and any(
        _is_pure_quantity_part(item["text"])
        or bool(_INSTRUCTION_START_PATTERN.match(item["text"]))
        or bool(STRENGTH_PATTERN.search(item["text"]))
        for item in current_block
    )
    return has_detail_or_strength


def detect_structural_anomalies(
    medications: List[MedicationItem],
    raw_text: str = "",
) -> List[str]:
    """Detect high-confidence structural extraction anomalies that warrant VLM fallback."""
    anomalies: List[str] = []
    if not medications:
        return anomalies

    for idx, med in enumerate(medications, start=1):
        ins = (med.instructions or "").strip()
        if not ins:
            continue
        if STRENGTH_PATTERN.search(ins) or re.search(r"\b(?:sl\s*:|số\s*lượng\s*:)", ins, re.IGNORECASE):
            anomalies.append(f"merged_med_in_instructions:med_{idx}")
        elif re.search(r"(?:^|[;\n])\s*(?:0?[1-9]|[1-2]\d)\s*(?:[\.\)]\s*){1,2}[A-Za-zÀ-ỹ(]", ins):
            anomalies.append(f"embedded_index_in_instructions:med_{idx}")

    if raw_text:
        indexed_lines = [
            line.strip()
            for line in raw_text.splitlines()
            if LINE_PREFIX_PATTERN.match(line.strip())
        ]
        if len(indexed_lines) > len(medications):
            anomalies.append(f"med_count_mismatch:{len(medications)}/{len(indexed_lines)}")

    return anomalies


def _split_inline_header_parts(header_text: str) -> List[str]:
    """Split a single-line medication entry on ' - ' only when trailing parts are qty/instructions,
    preserving drug names that contain spaced hyphens (e.g. 'DOROCRON - MR 30mg')."""
    raw_parts = [p.strip() for p in re.split(r"(?:\s*-\s+|\s+-\s*)", header_text) if p.strip()]
    if len(raw_parts) <= 1:
        return raw_parts

    merged: List[str] = [raw_parts[0]]
    for seg in raw_parts[1:]:
        seg_low = seg.lower()
        is_field_part = (
            _is_pure_quantity_part(seg)
            or bool(_INSTRUCTION_START_PATTERN.match(seg))
            or any(kw in seg_low for kw in DOSAGE_SCHEDULE_KEYWORDS)
        )
        # Keep hyphenated drug-name continuations (e.g. "MR 30mg", "SR", "FORTE") attached to drug_part
        if len(merged) == 1 and not is_field_part:
            merged[0] = f"{merged[0]} - {seg}"
        else:
            merged.append(seg)
    return merged


def _parse_medication_parts(parts: List[str], confidence: float = 1.0) -> Optional[MedicationItem]:
    if not parts:
        return None
    cleaned = " - ".join(parts)
    drug_part = parts[0]

    strength = None
    strength_match = STRENGTH_PATTERN.search(drug_part) or STRENGTH_PATTERN.search(cleaned)
    if strength_match:
        strength = _normalize_strength_token(strength_match.group(1))

    quantity = None
    unit = None
    qty_source = next((p for p in parts if _is_pure_quantity_part(p)), None)
    if qty_source is None:
        if (
            not any(kw in parts[0].lower() for kw in DOSAGE_SCHEDULE_KEYWORDS)
            and QTY_UNIT_PATTERN.search(_strip_accents(parts[0]))
        ):
            qty_source = parts[0]
        else:
            low_cleaned = _strip_accents(cleaned).lower()
            if (
                "so luong" in low_cleaned
                or "sl:" in low_cleaned
                or "sl " in low_cleaned
                or not any(kw in cleaned.lower() for kw in DOSAGE_SCHEDULE_KEYWORDS)
            ):
                qty_source = cleaned
    if qty_source:
        qty_match = QTY_UNIT_PATTERN.search(qty_source) or QTY_UNIT_PATTERN.search(_strip_accents(qty_source))
        if qty_match:
            qty_val = int(qty_match.group(1))
            if qty_val >= 1:
                quantity = qty_val
                unit = _canonicalize_unit(qty_match.group(2))

    # Extract instructions inside parentheses or after dash / subsequent block lines
    instructions_parts: List[str] = []
    for paren_match in re.finditer(r"\(([^)]+)\)", cleaned):
        content = paren_match.group(1).strip()
        if any(kw in content.lower() for kw in DOSAGE_SCHEDULE_KEYWORDS):
            instructions_parts.append(content)
            drug_part = drug_part.replace(paren_match.group(0), "")

    if strength_match:
        drug_part = STRENGTH_PATTERN.sub("", drug_part)
    if quantity is not None:
        drug_part = _INLINE_QTY_UNIT_STRIP_RE.sub("", drug_part)
    drug_name = re.sub(r"^[\)\]\s•·▪●◦–—\-*]+", "", drug_part)
    drug_name = re.sub(r"\s+", " ", drug_name).strip(" -:,+")

    if len(parts) > 1:
        for extra in parts[1:]:
            if not _is_pure_quantity_part(extra) and extra not in instructions_parts:
                instructions_parts.append(extra)
    instructions = _normalize_vi_ocr_instructions("; ".join(instructions_parts)) if instructions_parts else None
    if not drug_name:
        return None

    return MedicationItem(
        drug_name=drug_name,
        strength=strength,
        quantity=quantity,
        unit=unit,
        instructions=instructions,
        confidence=round(float(confidence), 4),
    )


def parse_medication_block(block_lines: List[str], confidence: float = 1.0) -> Optional[MedicationItem]:
    """Parse a multi-line medication OCR block preserving line boundaries cleanly."""
    non_empty = [ln.strip() for ln in block_lines if ln and ln.strip()]
    if not non_empty:
        return None
    header = LINE_PREFIX_PATTERN.sub("", non_empty[0]).strip()
    if not header:
        return None
    parts = _split_inline_header_parts(header) + non_empty[1:]
    return _parse_medication_parts(parts, confidence=confidence)


def parse_medication_line(text: str, confidence: float = 1.0) -> Optional[MedicationItem]:
    """Parse a single Vietnamese medication line into a structured MedicationItem."""
    cleaned = LINE_PREFIX_PATTERN.sub("", text).strip()
    if not cleaned:
        return None
    parts = _split_inline_header_parts(cleaned)
    return _parse_medication_parts(parts, confidence=confidence)


def _merge_bboxes(items: List[Dict[str, Any]]) -> Optional[Dict[str, float]]:
    """Merge polygon or [x1, y1, x2, y2] bboxes into {x, y, width, height}."""
    xs: List[float] = []
    ys: List[float] = []
    for item in items:
        bbox = item.get("bbox")
        if not bbox:
            continue
        if isinstance(bbox[0], (list, tuple)):
            xs.extend(float(p[0]) for p in bbox)
            ys.extend(float(p[1]) for p in bbox)
        elif len(bbox) >= 4:
            xs.extend((float(bbox[0]), float(bbox[2])))
            ys.extend((float(bbox[1]), float(bbox[3])))
    if not xs or not ys:
        return None
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    return {
        "x": round(min_x, 2),
        "y": round(min_y, 2),
        "width": round(max(0.0, max_x - min_x), 2),
        "height": round(max(0.0, max_y - min_y), 2),
    }


def parse_ocr_lines_to_prescription(lines: List[Dict[str, Any]]) -> PrescriptionData:
    """Convert raw OCR text lines from M3 PrintedOCREngine into M4 PrescriptionData."""
    raw_lines: List[str] = []
    prescription_code = None
    facility_name = None
    diagnosis = None
    medications: List[MedicationItem] = []

    # Buffer for grouping multi-line medication blocks (e.g., Line 1: Drug Name, Line 2: SL, Line 3: Usage)
    current_block: List[Dict[str, Any]] = []

    def flush_block():
        if not current_block:
            return
        avg_conf = sum(item.get("confidence", 1.0) for item in current_block) / len(current_block)
        med = parse_medication_block([item["text"] for item in current_block], confidence=avg_conf)
        if med:
            med.bbox = _merge_bboxes(current_block)
            med.field_confidences = {"overall": round(float(avg_conf), 4)}
            medications.append(med)
        current_block.clear()

    # Accent-stripped footer keywords so OCR diacritic errors (e.g. "Cộng khoàn") still terminate cleanly
    stop_keywords = (
        "cong khoan",
        "loi dan",
        "ngay hen",
        "benh nhan ky",
        "bac si dieu tri",
        "bac sy dieu tri",
        "tai kham",
        "ky ten",
        "ky, ghi ro ho ten",
        "ky ghi ro ho ten",
    )

    in_footer = False
    for item in lines:
        text = str(item.get("text", "")).strip()
        conf = float(item.get("confidence", 1.0))
        if not text:
            continue
        raw_lines.append(text)
        lower = text.lower()
        lower_ascii = _strip_accents(lower)

        if in_footer:    
            continue

        # Check if footer section reached (tolerant to PaddleOCR vowel-dropping like "Cng khon", "Li dn")
        if any(kw in lower_ascii for kw in stop_keywords) or _FOOTER_FUZZY_RE.search(lower_ascii):
            flush_block()  
            in_footer = True
            continue

        if "đơn thuốc" in lower and not prescription_code:
            code_match = re.search(r"([A-Z0-9]+(?:\.[A-Z0-9]+)+)", text)
            if code_match:
                prescription_code = code_match.group(1)
            continue

        if ("bệnh viện" in lower or "phòng khám" in lower) and not facility_name:
            facility_name = text
            continue

        if "chẩn đoán" in lower or "chấn đoán" in lower:
            diagnosis = re.sub(r"^.*?ch[ẩấ]n đoán\s*[:\-]?\s*", "", text, flags=re.IGNORECASE).strip()
            continue

        # If a line starts with a medication index (1., 1), 2.), 2., etc.)
        if LINE_PREFIX_PATTERN.match(text):
            flush_block()
            current_block.append({"text": text, "confidence": conf, "bbox": item.get("bbox")})
        elif _looks_like_unindexed_medication_header(text, current_block):
            flush_block()
            current_block.append({"text": text, "confidence": conf, "bbox": item.get("bbox")})
        elif current_block:
            if sum(ch.isalnum() for ch in text) < 2 or _DATE_OR_RATIO_PATTERN.match(text):
                continue
            # Continue accumulating details (e.g. SL: 20 Viên, Ghi chú, Sáng 1 viên)
            current_block.append({"text": text, "confidence": conf, "bbox": item.get("bbox")})


    flush_block()

    return PrescriptionData(
        prescription_code=prescription_code,
        facility_name=facility_name,
        diagnosis=diagnosis,
        raw_text="\n".join(raw_lines),
        medications=medications,
    )


def should_fallback_to_vlm(
    parsed: PrescriptionData,
    min_avg_confidence: float = 0.65,
) -> Optional[str]:
    """Evaluate local printed OCR output and return a fallback reason if VLM is needed, else None."""
    meds = parsed.medications or []
    if not meds:
        return "empty_medications"

    avg_conf = sum(float(m.confidence) for m in meds) / len(meds)
    if avg_conf < min_avg_confidence:
        return f"low_confidence:{avg_conf:.3f}"

    anomalies = detect_structural_anomalies(meds, raw_text=parsed.raw_text or "")
    if anomalies:
        return f"structural_anomaly:{anomalies[0]}"

    missing_qty = sum(1 for m in meds if m.quantity is None)
    if missing_qty >= max(1, (len(meds) + 1) // 2):
        return f"incomplete_fields:missing_qty_{missing_qty}/{len(meds)}"

    return None


def should_try_text_llm_first(
    fallback_reason: Optional[str],
    raw_text: str,
    avg_ocr_line_conf: float,
) -> bool:
    """Return True when OCR text is readable enough for cheap Tier-2 Text-LLM parsing before Image VLM."""
    if not fallback_reason:
        return False
    if not getattr(settings, "OCR_ENABLE_TEXT_LLM_FALLBACK", True):
        return False
    min_chars = int(getattr(settings, "OCR_TEXT_LLM_MIN_RAW_CHARS", 30))
    min_conf = float(getattr(settings, "OCR_TEXT_LLM_MIN_OCR_CONFIDENCE", 0.75))
    if len((raw_text or "").strip()) < min_chars or avg_ocr_line_conf < min_conf:
        return False
    return (
        fallback_reason == "empty_medications"
        or fallback_reason.startswith("structural_anomaly:")
        or fallback_reason.startswith("incomplete_fields:")
    )


_T = TypeVar("_T")
_OCR_EXEC_LOCK = threading.Lock()
_OCR_EXECUTOR: Optional[ThreadPoolExecutor] = None


def _get_ocr_executor() -> ThreadPoolExecutor:
    """Return a single persistent dedicated thread so Paddle/oneDNN thread-local state stays consistent."""
    global _OCR_EXECUTOR
    with _OCR_EXEC_LOCK:
        if _OCR_EXECUTOR is None:
            _OCR_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr-exec")
        return _OCR_EXECUTOR


def _reset_ocr_executor() -> None:
    global _OCR_EXECUTOR
    with _OCR_EXEC_LOCK:
        if _OCR_EXECUTOR is not None:
            _OCR_EXECUTOR.shutdown(wait=False, cancel_futures=True)
            _OCR_EXECUTOR = None


def run_on_ocr_thread(fn: Callable[[], _T], timeout_seconds: float = 0.0) -> _T:
    """Run fn on the persistent OCR thread with an optional non-blocking wall-clock timeout."""
    pool = _get_ocr_executor()
    future = pool.submit(fn)
    try:
        return future.result(timeout=timeout_seconds if timeout_seconds > 0 else None)
    except FuturesTimeoutError as exc:
        future.cancel()
        _reset_ocr_executor()
        raise TimeoutError(f"Local OCR exceeded {timeout_seconds:.1f}s timeout") from exc


def _run_with_timeout(fn: Callable[[], _T], timeout_seconds: float) -> _T:
    """Execute fn on the persistent OCR thread with a non-blocking wall-clock timeout."""
    if timeout_seconds <= 0:
        return fn()
    return run_on_ocr_thread(fn, timeout_seconds=timeout_seconds)


_PII_LINE_ASCII_KEYWORDS = (
    "ho ten",
    "ho va ten",
    "ten benh nhan",
    "nguoi benh",
    "ma so nguoi benh",
    "dia chi",
    "dien thoai",
    "sdt",
    "so the",
    "the bao hiem",
    "bao hiem y te",
    "bhyt",
    "cccd",
    "cmnd",
    "ngay sinh",
    "can nang",
    "chieu cao",
    "huyet ap",
    "mach",
    "than nhiet",
)
_BHYT_CARD_RE = re.compile(r"\b[A-Z]{2}\s*\d[\d\s\-]{8,}\b")
_PHONE_RE = re.compile(r"\b0\d{8,10}\b")


def _redact_pii_for_text_llm(raw_text: str) -> str:
    """Strip patient PII lines and card/phone identifiers before sending raw_text to external Text-LLM."""
    kept: List[str] = []
    for line in (raw_text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        ascii_low = _strip_accents(stripped).lower()
        if any(kw in ascii_low for kw in _PII_LINE_ASCII_KEYWORDS):
            continue
        cleaned = _BHYT_CARD_RE.sub("[REDACTED]", stripped)
        cleaned = _PHONE_RE.sub("[REDACTED]", cleaned)
        kept.append(cleaned)
    return "\n".join(kept)


def _filter_grounded_medications(meds: List[MedicationItem], raw_text: str) -> List[MedicationItem]:
    """Keep only Text-LLM medications grounded in raw_text to prevent hallucinated drugs."""
    if not meds or not raw_text:
        return meds
    raw_fold = _strip_accents(raw_text).lower()
    raw_tokens = re.findall(r"[a-z0-9]{3,}", raw_fold)
    grounded: List[MedicationItem] = []
    for med in meds:
        name_fold = _strip_accents(med.drug_name).lower()
        name_tokens = [tok for tok in re.findall(r"[a-z]{3,}", name_fold) if tok not in {"tab", "cap", "vien"}]
        if not name_tokens:
            grounded.append(med)
            continue
        matched = False
        for tok in name_tokens:
            if tok in raw_fold:
                matched = True
                break
            if any(SequenceMatcher(None, tok, rt).ratio() >= 0.78 for rt in raw_tokens):
                matched = True
                break
        if matched:
            grounded.append(med)
        else:
            logger.warning("Dropping ungrounded Text-LLM medication not found in raw_text: %r", med.drug_name)
    return grounded


def _run_text_llm_extraction(raw_text: str, use_mock: bool = False) -> Tuple[PrescriptionData, float]:
    t0 = time.perf_counter()
    redacted_text = _redact_pii_for_text_llm(raw_text) or raw_text
    engine = TextLlmParserEngine(use_mock=use_mock)
    raw_dict = engine.parse_raw_text(redacted_text)
    parsed = PrescriptionData.model_validate(raw_dict)
    parsed.raw_text = raw_text
    parsed.medications = _filter_grounded_medications(parsed.medications, raw_text)
    used = engine.last_used_model or engine.model_name
    parsed.model_name = f"PaddleOCR+{used}"
    parsed.model_version = used
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return parsed, elapsed_ms


def _run_vlm_extraction(
    image_source: Union[str, Path, Any],
    preprocess: bool = True,
    use_mock: bool = False,
) -> Tuple[PrescriptionData, float]:
    t0 = time.perf_counter()
    # M2-11: giữ ảnh RGB màu cho Gemini VLM, chỉ resize (không chuyển xám/blur)
    img = resize_image(load_image(image_source)) if preprocess else image_source
    vlm_engine = VisionModelEngine(use_mock=use_mock)
    raw_dict = vlm_engine.analyze_image(img)
    parsed = PrescriptionData.model_validate(raw_dict)
    used = vlm_engine.last_used_model or vlm_engine.model_name
    parsed.model_name = used
    parsed.model_version = used
    vlm_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return parsed, vlm_ms


def extract_prescription(
    image_source: Union[str, Path, Any],
    mode: Optional[str] = None,
    preprocess: bool = True,
    use_mock: bool = False,
    allow_fallback: Optional[bool] = None,
) -> PrescriptionData:
    """End-to-end M2 -> M3 -> M4 pipeline returning validated PrescriptionData.

    Modes:
      - 'printed': local PaddleOCR + VietOCR + parser (falls back only if Paddle unavailable or allow_fallback=True)
      - 'hybrid': local printed OCR primary + automatic VLM fallback on hard cases with quota guard
      - 'vlm': direct Gemini Vision extraction
    """
    mode = (mode or settings.OCR_MODE).lower()
    if mode not in {"printed", "hybrid", "vlm"}:
        raise ValueError(f"Unsupported extraction mode: '{mode}'. Choose 'vlm', 'printed', or 'hybrid'.")

    if allow_fallback is None:
        allow_fallback = bool(getattr(settings, "OCR_ENABLE_VLM_FALLBACK", True)) if mode == "hybrid" else False

    api_key = _resolve_gemini_api_key()
    has_vlm_key = bool(api_key and api_key != "your_gemini_api_key_here")

    if mode in {"printed", "hybrid"} and not use_mock and not HAS_PADDLE:
        if has_vlm_key:
            parsed, vlm_ms = _run_vlm_extraction(image_source, preprocess=preprocess, use_mock=False)
            parsed.fallback_triggered = True
            parsed.fallback_reason = "paddle_unavailable"
            parsed.stage_timings_ms = {"vlm": vlm_ms, "total": vlm_ms}
            return parsed

    if mode == "vlm":
        parsed, vlm_ms = _run_vlm_extraction(image_source, preprocess=preprocess, use_mock=use_mock)
        parsed.stage_timings_ms = {"vlm": vlm_ms, "total": vlm_ms}
        return parsed

    # Local printed pipeline (for both 'printed' and 'hybrid' primary pass)
    t_total = time.perf_counter()
    timings: Dict[str, float] = {}
    parsed_local: Optional[PrescriptionData] = None
    local_exc: Optional[Exception] = None
    avg_ocr_line_conf: float = 0.0
    try:
        t0 = time.perf_counter()
        img = preprocess_image(image_source) if preprocess else image_source
        timings["preprocess"] = round((time.perf_counter() - t0) * 1000.0, 2)

        t1 = time.perf_counter()
        ocr_engine = PrintedOCREngine(
            lang=settings.OCR_LANG,
            device=settings.OCR_PADDLE_DEVICE,
            use_mock=use_mock,
            det_model_name=getattr(settings, "OCR_DET_MODEL", None) if not settings.OCR_PADDLE_DEVICE.startswith("gpu") else None,
            rec_model_name=getattr(settings, "OCR_REC_MODEL", None) if not settings.OCR_PADDLE_DEVICE.startswith("gpu") else None,
            cpu_threads=getattr(settings, "OCR_CPU_THREADS", None),
        )
        local_timeout = float(getattr(settings, "OCR_LOCAL_TIMEOUT_SECONDS", 25.0))
        if use_mock or local_timeout <= 0:
            lines = ocr_engine.extract_lines(img)
        else:
            lines = _run_with_timeout(lambda: ocr_engine.extract_lines(img), timeout_seconds=local_timeout)
        if lines:
            avg_ocr_line_conf = sum(float(ln.get("confidence", 0.0)) for ln in lines) / len(lines)
        timings["ocr"] = round((time.perf_counter() - t1) * 1000.0, 2)
        sub_timings = getattr(ocr_engine, "last_timings_ms", None)
        if isinstance(sub_timings, dict):
            timings.update(sub_timings)

        t2 = time.perf_counter()
        parsed_local = parse_ocr_lines_to_prescription(lines)
        parsed_local.model_name = "PaddleOCR"
        parsed_local.model_version = "3.3.0"
        timings["parse"] = round((time.perf_counter() - t2) * 1000.0, 2)
    except Exception as exc:
        local_exc = exc
        logger.warning("Local OCR engine error (%s): %s", type(exc).__name__, exc)
        if not (allow_fallback and not use_mock and has_vlm_key):
            raise

    fallback_reason: Optional[str] = None
    if local_exc is not None:
        fallback_reason = f"engine_error:{type(local_exc).__name__}"
    elif allow_fallback and not use_mock and parsed_local is not None:
        min_conf = float(getattr(settings, "OCR_FALLBACK_MIN_CONFIDENCE", 0.65))
        fallback_reason = should_fallback_to_vlm(parsed_local, min_avg_confidence=min_conf)

    if fallback_reason and allow_fallback and not use_mock and has_vlm_key:
        # Tier 2: Try cheap Text-LLM parser first when OCR raw_text is crisp (layout/table mismatch)
        if parsed_local is not None and should_try_text_llm_first(
            fallback_reason, parsed_local.raw_text, avg_ocr_line_conf
        ):
            try:
                parsed_text_llm, text_llm_ms = _run_text_llm_extraction(parsed_local.raw_text, use_mock=False)
                timings["text_llm"] = text_llm_ms
                if parsed_text_llm.medications and not detect_structural_anomalies(
                    parsed_text_llm.medications, parsed_text_llm.raw_text
                ):
                    timings["total"] = round((time.perf_counter() - t_total) * 1000.0, 2)
                    parsed_text_llm.fallback_triggered = True
                    parsed_text_llm.fallback_reason = f"text_llm:{fallback_reason}"
                    parsed_text_llm.stage_timings_ms = timings
                    return parsed_text_llm
                logger.info(
                    "Text-LLM fallback returned empty/anomalous result (%s), escalating to Image VLM.",
                    fallback_reason,
                )
            except Exception as text_exc:
                logger.warning(
                    "Text-LLM fallback failed (%s), escalating to Image VLM: %s",
                    fallback_reason,
                    text_exc,
                )

        # Tier 3: Escalate to Image VLM (blurry/handwritten/low-conf or Tier-2 failed)
        try:
            parsed_vlm, vlm_ms = _run_vlm_extraction(image_source, preprocess=preprocess, use_mock=False)
            timings["vlm"] = vlm_ms
            timings["total"] = round((time.perf_counter() - t_total) * 1000.0, 2)
            parsed_vlm.fallback_triggered = True
            parsed_vlm.fallback_reason = fallback_reason
            parsed_vlm.stage_timings_ms = timings
            return parsed_vlm
        except VlmQuotaExceededError as quota_exc:
            logger.warning("VLM fallback skipped due to quota guard (%s): %s", fallback_reason, quota_exc)
            if parsed_local is not None:
                timings["total"] = round((time.perf_counter() - t_total) * 1000.0, 2)
                parsed_local.fallback_triggered = False
                parsed_local.fallback_reason = f"vlm_quota_skipped:{fallback_reason}"
                parsed_local.stage_timings_ms = timings
                return parsed_local
            raise
        except Exception as vlm_exc:
            logger.warning("VLM fallback failed (%s), degrading to local OCR: %s", fallback_reason, vlm_exc)
            if parsed_local is not None:
                timings["total"] = round((time.perf_counter() - t_total) * 1000.0, 2)
                parsed_local.fallback_triggered = False
                parsed_local.fallback_reason = f"vlm_failed_degraded:{fallback_reason}"
                parsed_local.stage_timings_ms = timings
                return parsed_local
            raise

    assert parsed_local is not None
    timings["total"] = round((time.perf_counter() - t_total) * 1000.0, 2)
    parsed_local.stage_timings_ms = timings
    return parsed_local