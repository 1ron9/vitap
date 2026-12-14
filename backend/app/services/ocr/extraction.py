"""M4. Information Extraction Module (Convert OCR/VLM outputs into structured PrescriptionData)."""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from .ocr import HAS_PADDLE, PrintedOCREngine
from .preprocessing import load_image, preprocess_image, resize_image
from .schemas import MedicationItem, PrescriptionData
from .vision_model import VisionModelEngine, _resolve_gemini_api_key
from app.core.config import settings

_UNIT = r"(?:(?:mg|g|mcg|µg|ug|ml|iu|ui|mmol)(?!\w)|%)"
STRENGTH_PATTERN = re.compile(
    rf"\b(\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)?\s*{_UNIT}(?:\s*[\+/]\s*\d+(?:[.,]\d+)?\s*{_UNIT}?)*)",
    re.IGNORECASE,
)
QTY_UNIT_PATTERN = re.compile(
    r"(?:số lượng|sl|x|:)?\s*(\d+)\s*(viên|hộp|gói|ống|lọ|chai|tuýp|vỉ)\b",
    re.IGNORECASE,
)
DOSAGE_SCHEDULE_KEYWORDS = (
    "sáng", "trưa", "chiều", "chiu", "tối", "uống", "ung", "ngày", "lần", "trước", "trưc", "trực", "sau", "ghi chú",
)
LINE_PREFIX_PATTERN = re.compile(r"^\s*(?:[1-9]|[1-2]\d)\s*[\.\)]\s*")


def _match_case(template: str, replacement: str) -> str:
    if template.isupper():
        return replacement.upper()
    if template[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def _normalize_vi_ocr_instructions(text: str) -> str:
    """Repair deterministic Vietnamese dosage tokens dropped by PaddleOCR's latin dict (missing U+1E00..U+1EFF)."""
    out = re.sub(r"\bung\b", lambda m: _match_case(m.group(0), "uống"), text, flags=re.IGNORECASE)
    out = re.sub(r"\bchiu\b", lambda m: _match_case(m.group(0), "chiều"), out, flags=re.IGNORECASE)
    out = re.sub(
        r"\btr[ưự]c(?=\s+(?:khi\s+)?ăn\b)",
        lambda m: _match_case(m.group(0), "trước"),
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"(?<=\d\s)ln\b", lambda m: _match_case(m.group(0), "lần"), out, flags=re.IGNORECASE)
    out = re.sub(r"\bngy\b", lambda m: _match_case(m.group(0), "ngày"), out, flags=re.IGNORECASE)
    return out

def _is_pure_quantity_part(part: str) -> bool:
    low = part.lower()
    if "số lượng" in low or low.startswith("sl:") or low.startswith("sl "):
        return True
    if any(kw in low for kw in DOSAGE_SCHEDULE_KEYWORDS):
        return False
    return bool(QTY_UNIT_PATTERN.search(part))


def parse_medication_line(text: str, confidence: float = 1.0) -> Optional[MedicationItem]:
    """Parse a single Vietnamese medication line into a structured MedicationItem."""
    cleaned = LINE_PREFIX_PATTERN.sub("", text).strip()
    if not cleaned:
        return None

    parts = [p.strip() for p in re.split(r"(?:\s*-\s+|\s+-\s*)", cleaned)
            if p.strip()]
    drug_part = parts[0]

    strength = None
    strength_match = STRENGTH_PATTERN.search(drug_part) or STRENGTH_PATTERN.search(cleaned)
    if strength_match:
        strength = re.sub(r"\s+", "", strength_match.group(1))

    quantity = None
    unit = None
    qty_source = next((p for p in parts if _is_pure_quantity_part(p)), None)
    if qty_source is None:
        low_cleaned = cleaned.lower()
        if(
            "số lượng" in low_cleaned
            or "sl:" in low_cleaned
            or "sl " in low_cleaned
            or not any(kw in low_cleaned for kw in DOSAGE_SCHEDULE_KEYWORDS)
        ):
            qty_source = cleaned
    if qty_source:
        qty_match = QTY_UNIT_PATTERN.search(qty_source)
        if qty_match:
            qty_val = int(qty_match.group(1))
            if qty_val >= 1:
                quantity = qty_val
                unit = qty_match.group(2).capitalize()

    # Extract instructions inside parentheses or after dash
    instructions_parts: List[str] = []
    for paren_match in re.finditer(r"\(([^)]+)\)", cleaned):
        content = paren_match.group(1).strip()
        if any(kw in content.lower() for kw in DOSAGE_SCHEDULE_KEYWORDS):
            instructions_parts.append(content)
            drug_part = drug_part.replace(paren_match.group(0), "")

    if strength_match:
        drug_part = STRENGTH_PATTERN.sub("", drug_part)
    drug_name = re.sub(r"\s+", " ", drug_part).strip(" -:,+")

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
        combined_text = " - ".join(item["text"] for item in current_block)
        avg_conf = sum(item.get("confidence", 1.0) for item in current_block) / len(current_block)
        med = parse_medication_line(combined_text, confidence=avg_conf)
        if med:
            med.bbox = _merge_bboxes(current_block)
            med.field_confidences = {"overall": round(float(avg_conf), 4)}
            medications.append(med)
        current_block.clear()

    stop_keywords = ("cộng khoản", "lời dặn", "ngày hẹn", "bệnh nhân ký", "bác sĩ điều trị", "tái khám")

    in_footer = False
    for item in lines:
        text = str(item.get("text", "")).strip()
        conf = float(item.get("confidence", 1.0))
        if not text:
            continue
        raw_lines.append(text)
        lower = text.lower()

        if in_footer:    
            continue

        # Check if footer section reached
        if any(kw in lower for kw in stop_keywords):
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

        # If a line starts with a medication index (1., 1), 2., 2), etc.)
        if LINE_PREFIX_PATTERN.match(text):
            flush_block()
            current_block.append({"text": text, "confidence": conf, "bbox": item.get("bbox")})
        elif current_block:
            # Continue accumulating details (e.g. SL: 20 Viên, Ghi chú, Sáng 1 viên)
            current_block.append({"text": text, "confidence": conf, "bbox": item.get("bbox")})
        elif STRENGTH_PATTERN.search(text) or QTY_UNIT_PATTERN.search(text):
            med = parse_medication_line(text, confidence=conf)
            if med:
                med.bbox = _merge_bboxes([item])
                med.field_confidences = {"overall": round(float(conf), 4)}
                medications.append(med)


    flush_block()

    return PrescriptionData(
        prescription_code=prescription_code,
        facility_name=facility_name,
        diagnosis=diagnosis,
        raw_text="\n".join(raw_lines),
        medications=medications,
    )


def extract_prescription(
    image_source: Union[str, Path, Any],
    mode: Optional[str] = None,
    preprocess: bool = True,
    use_mock: bool = False,
) -> PrescriptionData:
    """End-to-end M2 -> M3 -> M4 pipeline returning validated PrescriptionData."""
    mode = (mode or settings.OCR_MODE).lower()

    if mode == "printed" and not use_mock and not HAS_PADDLE:
        api_key = _resolve_gemini_api_key()
        if api_key and api_key != "your_gemini_api_key_here":
            mode = "vlm"

    if mode == "printed":
        img = preprocess_image(image_source) if preprocess else image_source
        ocr_engine = PrintedOCREngine(
            lang=settings.OCR_LANG,
            device=settings.OCR_PADDLE_DEVICE,
            use_mock=use_mock,
        )
        lines = ocr_engine.extract_lines(img)
        parsed = parse_ocr_lines_to_prescription(lines)
        parsed.model_name = "PaddleOCR"
        parsed.model_version = "3.3.0"
        return parsed

    if mode == "vlm":
        # M2-11: giữ ảnh RGB màu cho Gemini VLM, chỉ resize (không chuyển xám/blur)
        img = resize_image(load_image(image_source)) if preprocess else image_source
        vlm_engine = VisionModelEngine(use_mock=use_mock)
        raw_dict = vlm_engine.analyze_image(img)
        parsed = PrescriptionData.model_validate(raw_dict)
        used = vlm_engine.last_used_model or vlm_engine.model_name
        parsed.model_name = used
        parsed.model_version = used
        return parsed

    raise ValueError(f"Unsupported extraction mode: '{mode}'. Choose 'vlm' or 'printed'.")