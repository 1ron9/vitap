"""M4. Information Extraction Module (Convert OCR/VLM outputs into structured PrescriptionData)."""

import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from .ocr import HAS_PADDLE, PrintedOCREngine
from .preprocessing import preprocess_image_array
from .schemas import MedicationItem, PrescriptionData
from .vision_model import VisionModelEngine, _resolve_gemini_api_key
from app.core.config import settings

_UNIT_PAT = r"(?:mg|g|gr|mcg|ug|µg|ml|l|iu|ui|%)"
STRENGTH_PATTERN = re.compile(
    rf"(?<!\d)(\d+(?:[.,]\d+)?\s*{_UNIT_PAT}(?!\w)"
    rf"(?:(?:\s*[\+/]\s*\d+(?:[.,]\d+)?\s*{_UNIT_PAT}?(?!\w))|(?:\s*,\s*\d+(?:[.,]\d+)?\s*{_UNIT_PAT}(?!\w)))*)",
    re.IGNORECASE,
)
QTY_UNIT_PATTERN = re.compile(
    r"(?:số lượng|so luong|sl|x|:)?\s*(\d+)\s*(viên|hộp|gói|ống|lọ|chai|tuýp|vỉ)\b",
    re.IGNORECASE,
)
QTY_UNIT_ASCII_PATTERN = re.compile(
    r"(?:so luong|sl|x|:)?\s*(\d+)\s*(vie+n|hop|goi|ong|lo|chai|tuyp|vi)\b",
    re.IGNORECASE,
)
_CANONICAL_UNIT_MAP: Dict[str, str] = {
    "vien": "Viên",
    "hop": "Hộp",
    "goi": "Gói",
    "ong": "Ống",
    "lo": "Lọ",
    "chai": "Chai",
    "tuyp": "Tuýp",
    "vi": "Vỉ",
}
_FULLWIDTH_PUNCT_TABLE = str.maketrans({
    "（": "(",
    "）": ")",
    "：": ":",
    "；": ";",
    "，": ",",
})
DOSAGE_SCHEDULE_KEYWORDS = ("sáng", "trưa", "chiều", "chiu", "tối", "uống", "ngày", "lần", "trước", "sau", "ghi chú")
DOSAGE_SCHEDULE_ASCII_KEYWORDS = ("sang", "sng", "trua", "chieu", "chiu", "toi", "uong", "ngay", "lan", "truoc", "truroc", "sau", "ghi chu")
LINE_PREFIX_PATTERN = re.compile(r"^\s*\d+\s*(?:[\.\)\-]\s*|\s+(?=[A-Za-zÀ-ỹ]{3,}))")
EXPLICIT_QTY_PREFIX_PATTERN = re.compile(r"^\s*(?:số lượng|so luong|sl)\s*[:\.]?\s*\d", re.IGNORECASE)
# OCR sometimes glues the row index to an upper-case drug name: '2VIPREDNI 16MG 16mg'.
GLUED_INDEX_PATTERN = re.compile(r"^\s*\d{1,2}(?=[A-ZĐ][A-ZĐÀ-Ỹ]{3,}\b)")
_DOUBLED_MULTIDIGIT_STRENGTH_RE = re.compile(
    rf"([A-Za-zÀ-ỹ])(\d{{2,4}})\2(\s*{_UNIT_PAT}(?!\w))",
    re.IGNORECASE,
)
_DOUBLED_SINGLEDIGIT_STRENGTH_RE = re.compile(
    rf"([A-ZĐ]{{4,}})([2-9])\2(\s*{_UNIT_PAT}(?!\w))",
    re.IGNORECASE,
)
_TRAILING_O_STRENGTH_RE = re.compile(rf"\b([1-9])[Oo](\s*{_UNIT_PAT}(?!\w))", re.IGNORECASE)
_LEADING_O_DECIMAL_STRENGTH_RE = re.compile(
    rf"(?<![A-Za-zÀ-ỹ])[Oo]([.,]\d+\s*{_UNIT_PAT}(?!\w))",
    re.IGNORECASE,
)
_MISSING_COMMA_GRAM_RE = re.compile(r"(?<!\d)0([1-9]\s*(?:g|gr)(?!\w))", re.IGNORECASE)


def _normalize_ocr_punctuation(text: str) -> str:
    return (text or "").translate(_FULLWIDTH_PUNCT_TABLE)


def _normalize_ocr_strength_glitches(text: str) -> str:
    """Repair unambiguous OCR character/spacing glitches in medication & strength tokens."""
    s = _normalize_ocr_punctuation(text)
    s = _DOUBLED_MULTIDIGIT_STRENGTH_RE.sub(r"\1 \2 \2\3", s)
    s = _DOUBLED_SINGLEDIGIT_STRENGTH_RE.sub(r"\1 \2 \2\3", s)
    s = _TRAILING_O_STRENGTH_RE.sub(r"\g<1>0\2", s)
    s = _LEADING_O_DECIMAL_STRENGTH_RE.sub(r"0\1", s)
    s = _MISSING_COMMA_GRAM_RE.sub(r"0,\1", s)
    return s


def _is_glued_index_line(text: str) -> bool:
    """True for '2VIPREDNI 16MG 16mg' (index + UPPER-CASE name + strength), not for '3TC 150mg'."""
    norm = _normalize_ocr_strength_glitches(text)
    return bool(GLUED_INDEX_PATTERN.match(norm)) and bool(STRENGTH_PATTERN.search(norm))


def _starts_medication_row(text: str) -> bool:
    norm = _normalize_ocr_punctuation(text)
    return bool(LINE_PREFIX_PATTERN.match(norm)) or _is_glued_index_line(norm)

# The stock PaddleOCR `lang="vi"` recognizer (latin PP-OCRv5 dictionary) cannot emit the
# Vietnamese "Latin Extended Additional" block U+1EA0–U+1EF9 (ạ ả ấ ầ ẩ ẫ ậ ... ố ồ ộ ệ ờ ừ ỳ ...).
# Those glyphs are silently dropped, e.g. "Tối" -> "Ti", "Chiều" -> "Chiu", "Uống" -> "Ung",
# "Cộng khoản" -> "Cng khon". The helpers below keep parsing robust to that defect; they are
# no-ops on correctly recognized text.
_DROPPED_BLOCK = (0x1EA0, 0x1EF9)
_VOWELS = set("aeiouy")

# Dosing vocabulary restored inside instruction fragments (dropped form -> canonical form).
# Only unambiguous dropped forms are listed (e.g. "Bữa" -> "Ba" is skipped because "ba" = three).
_DOSING_VOCAB = ("uống", "tối", "chiều", "trước", "thuốc", "nước", "ngậm", "muỗng")

# Footer / header markers that terminate a medication block, matched on consonant skeletons
# so both correct and diacritic-dropped OCR output are recognized.
STOP_PHRASES = ("cộng khoản", "lời dặn", "ngày hẹn", "bệnh nhân ký", "bác sĩ điều trị", "tái khám")
DIAGNOSIS_PHRASES = ("chẩn đoán", "chấn đoán")
NOTE_LABEL_PHRASE = "ghi chú"


def _drop_extended_vietnamese(text: str) -> str:
    """Simulate the PaddleOCR latin dictionary defect by removing U+1EA0–U+1EF9 glyphs."""
    lo, hi = _DROPPED_BLOCK
    return "".join(ch for ch in text if not (lo <= ord(ch) <= hi))


def _strip_diacritics(text: str) -> str:
    text = (text or "").replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _skeleton_tokens(text: str) -> List[str]:
    """Lowercase, diacritic-free consonant skeleton per word (vowels removed, empty words dropped)."""
    plain = _strip_diacritics(text).lower()
    words = re.findall(r"[a-z0-9]+", plain)
    skeleton = ["".join(ch for ch in w if ch not in _VOWELS) for w in words]
    return [s for s in skeleton if s]


def _contains_token_run(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    n = len(needle)
    if n == 0 or n > len(haystack):
        return False
    return any(list(haystack[i : i + n]) == list(needle) for i in range(len(haystack) - n + 1))


_STOP_SKELETONS = tuple(_skeleton_tokens(p) for p in STOP_PHRASES)
_DIAGNOSIS_SKELETONS = tuple(_skeleton_tokens(p) for p in DIAGNOSIS_PHRASES)
_NOTE_LABEL_SKELETON = _skeleton_tokens(NOTE_LABEL_PHRASE)


def _matches_any_phrase(text: str, phrases: Sequence[str], skeletons: Sequence[Sequence[str]]) -> bool:
    lower = text.lower()
    if any(p in lower for p in phrases):
        return True
    tokens = _skeleton_tokens(text)
    return any(_contains_token_run(tokens, sk) for sk in skeletons)


def _is_footer_line(text: str) -> bool:
    return _matches_any_phrase(text, STOP_PHRASES, _STOP_SKELETONS)


def _is_diagnosis_line(text: str) -> bool:
    return _matches_any_phrase(text, DIAGNOSIS_PHRASES, _DIAGNOSIS_SKELETONS)


# Canonical Vietnamese dosing & unit words restored when OCR either drops U+1EA0-U+1EF9 glyphs
# ('Ti' -> 'Tối') or substitutes Pinyin/Latin diacritics ('Viēn'/'Vién'/'Vien' -> 'Viên',
# 'Chièu' -> 'Chiều', 'Tói' -> 'Tối', 'Uóng' -> 'Uống', 'truóc'/'truróc' -> 'trước', 'ǎn' -> 'ăn').
_ASCII_DOSING_CANONICAL: Dict[str, str] = {
    "uong": "uống",
    "ung": "uống",
    "sang": "sáng",
    "sng": "sáng",
    "trua": "trưa",
    "chieu": "chiều",
    "chiu": "chiều",
    "toi": "tối",
    "ti": "tối",
    "truoc": "trước",
    "truroc": "trước",
    "truc": "trước",
    "thuoc": "thuốc",
    "thuc": "thuốc",
    "nuoc": "nước",
    "nuc": "nước",
    "ngam": "ngậm",
    "ngm": "ngậm",
    "muong": "muỗng",
    "mung": "muỗng",
    "vien": "viên",
}
_WORD_TOKEN_RE = re.compile(r"[A-Za-zÀ-ỹĀ-žǍ-ǔ]+")


def _apply_token_case(token: str, canonical: str) -> str:
    if token.isupper() and len(token) > 1:
        return canonical.upper()
    if token[0].isupper():
        return canonical[0].upper() + canonical[1:]
    return canonical


def restore_dropped_dosing_words(text: str) -> str:
    """Restore dosing/unit words corrupted by dropped Vietnamese glyphs or Pinyin accents."""
    if not text:
        return text

    def _sub(match: "re.Match[str]") -> str:
        token = match.group(0)
        if token.lower() == "ǎn":
            return _apply_token_case(token, "ăn")
        ascii_low = _strip_diacritics(token).lower()
        canonical = _ASCII_DOSING_CANONICAL.get(ascii_low)
        if canonical is None:
            return token
        return _apply_token_case(token, canonical)

    restored = _WORD_TOKEN_RE.sub(_sub, _normalize_ocr_punctuation(text))
    return re.sub(r"^(Uống|uống)\s+:\s*", r"\1: ", restored)


def _extract_qty_and_unit(text: str) -> Optional[tuple[int, str]]:
    """Extract `(quantity, canonical_unit)` resilient to OCR diacritic/Pinyin variations."""
    m = QTY_UNIT_PATTERN.search(text)
    if m:
        ascii_unit = _strip_diacritics(m.group(2)).lower()
        return int(m.group(1)), _CANONICAL_UNIT_MAP.get(ascii_unit, m.group(2).capitalize())
    ascii_text = _strip_diacritics(_normalize_ocr_punctuation(text))
    m_ascii = QTY_UNIT_ASCII_PATTERN.search(ascii_text)
    if m_ascii:
        unit_key = m_ascii.group(2).lower()
        if unit_key.startswith("vie"):
            unit_key = "vien"
        return int(m_ascii.group(1)), _CANONICAL_UNIT_MAP.get(unit_key, unit_key.capitalize())
    return None


def _is_explicit_quantity_part(part: str) -> bool:
    plain = _strip_diacritics(_normalize_ocr_punctuation(part))
    return bool(EXPLICIT_QTY_PREFIX_PATTERN.match(plain))


def _is_pure_quantity_part(part: str) -> bool:
    plain = _strip_diacritics(_normalize_ocr_punctuation(part)).lower().strip()
    if "so luong" in plain or plain.startswith("sl:") or plain.startswith("sl "):
        return True
    padded = f" {re.sub(r'[^a-z0-9]+', ' ', plain)} "
    if any(f" {kw} " in padded for kw in DOSAGE_SCHEDULE_ASCII_KEYWORDS):
        return False
    return _extract_qty_and_unit(part) is not None


def _split_note_label(part: str) -> Optional[str]:
    """Return the note body if `part` is a 'Ghi chú ...:' style label/header, else None.

    'Ghi chú Uống sau khi ăn:' -> 'Uống sau khi ăn'; 'Ghi chú Uống:' -> 'Uống'; 'Ghi chú' -> ''.
    Header fragments ending with ':' and containing no digit (OCR split of the same label,
    e.g. 'Uống trước khi ăn :') are treated as notes as well.
    """
    stripped = part.strip()
    tokens = _skeleton_tokens(stripped)
    words = stripped.split()
    if len(tokens) >= 2 and tokens[:2] == _NOTE_LABEL_SKELETON and len(words) >= 2:
        body = " ".join(words[2:])
        return body.strip(" :;-")
    if stripped.endswith(":") and not re.search(r"\d", stripped):
        return stripped.strip(" :;-")
    return None


def _format_instructions(parts: Sequence[str]) -> Optional[str]:
    """Build `instructions` as '<note>: <schedule>' (VAIPE inline style) from block fragments.

    - 'Ghi chú' labels are removed; a bare route note ('Uống') is dropped because it carries no
      extra information, while meal-timing notes ('Uống sau khi ăn') are kept as a prefix.
    - Schedule fragments ('Sáng 1 Viên', 'Tối 2 Viên') are joined with ', ' in reading order.
    """
    notes: List[str] = []
    schedule: List[str] = []
    for raw in parts:
        part = restore_dropped_dosing_words(raw.strip())
        if not part:
            continue
        note = _split_note_label(part)
        if note is None:
            schedule.append(re.sub(r"\s+", " ", part).strip(" ;,"))
            continue
        note = re.sub(r"\s+", " ", note).strip()
        if note and _strip_diacritics(note).lower() != "uong":
            notes.append(note)

    schedule = [s for s in schedule if s]
    note_text = "; ".join(notes)
    schedule_text = ", ".join(schedule)
    if note_text and schedule_text:
        return f"{note_text}: {schedule_text}"
    return note_text or schedule_text or None


def parse_medication_line(text: str, confidence: float = 1.0) -> Optional[MedicationItem]:
    """Parse a single Vietnamese medication line into a structured MedicationItem."""
    norm_text = _normalize_ocr_punctuation(text)
    cleaned = LINE_PREFIX_PATTERN.sub("", norm_text).strip()
    if _is_glued_index_line(cleaned):
        cleaned = GLUED_INDEX_PATTERN.sub("", cleaned, count=1).strip()
    if not cleaned:
        return None

    parts = [p.strip() for p in re.split(r"\s+-\s+", cleaned) if p.strip()]
    drug_part = _normalize_ocr_strength_glitches(parts[0])
    cleaned_for_strength = _normalize_ocr_strength_glitches(cleaned)

    strength = None
    strength_match = STRENGTH_PATTERN.search(drug_part) or STRENGTH_PATTERN.search(cleaned_for_strength)
    if strength_match:
        strength = re.sub(r"\s+", "", strength_match.group(1))

    quantity = None
    unit = None
    qty_idx = next((i for i, p in enumerate(parts) if i > 0 and _is_pure_quantity_part(p)), None)
    qty_source = parts[qty_idx] if qty_idx is not None else cleaned
    qty_parsed = _extract_qty_and_unit(qty_source)
    if qty_parsed is not None:
        quantity, unit = qty_parsed

    # Extract instructions inside parentheses or after dash. Parentheses in the drug segment
    # usually carry the brand/alias ('Atorvastatin (Atoris 20mg)'), so only parenthesized groups
    # containing dosing vocabulary ('(uống trước ăn)') are treated as instructions and stripped.
    instructions = None
    instruction_parens: List[str] = []
    for paren_match in re.finditer(r"\(([^)]+)\)", cleaned):
        paren_text = restore_dropped_dosing_words(paren_match.group(1).strip())
        if any(kw in paren_text.lower() for kw in DOSAGE_SCHEDULE_KEYWORDS):
            instruction_parens.append(paren_text)
            drug_part = drug_part.replace(paren_match.group(0), " ")
    if instruction_parens:
        instructions = "; ".join(instruction_parens)

    if strength_match:
        drug_part = STRENGTH_PATTERN.sub("", drug_part)
    drug_part = re.sub(r"\(\s+", "(", drug_part)
    drug_part = re.sub(r"\s+\)", ")", drug_part)
    drug_part = re.sub(r"\(\s*\)", "", drug_part)
    drug_name = re.sub(r"\s+", " ", drug_part).strip(" -:,+")

    if not instructions and len(parts) > 1:
        # Only the single part used for quantity (and explicit 'SL:'/'Số lượng' parts) are
        # excluded; other quantity-looking fragments such as 'Tối 2 Viên' are dosing schedule.
        extra_parts = [
            p
            for i, p in enumerate(parts)
            if i > 0 and i != qty_idx and not _is_explicit_quantity_part(p)
        ]
        if extra_parts:
            instructions = _format_instructions(extra_parts)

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
            medications.append(med)
        current_block.clear()

    for item in lines:
        text = str(item.get("text", "")).strip()
        conf = float(item.get("confidence", 1.0))
        if not text:
            continue
        raw_lines.append(text)
        lower = text.lower()

        # Check if footer section reached (robust to OCR-dropped Vietnamese glyphs)
        if _is_footer_line(text):
            flush_block()
            continue

        if "đơn thuốc" in lower and not prescription_code:
            code_match = re.search(r"([A-Z0-9]+(?:\.[A-Z0-9]+)+)", text)
            if code_match:
                prescription_code = code_match.group(1)
            continue

        if ("bệnh viện" in lower or "phòng khám" in lower) and not facility_name:
            facility_name = text
            continue

        if not current_block and _is_diagnosis_line(text):
            if ":" in text:
                diagnosis = text.split(":", 1)[1].strip()
            else:
                diagnosis = re.sub(r"^.*?ch[ẩấ]?n đoán\s*[\-]?\s*", "", text, flags=re.IGNORECASE).strip()
            continue

        # If a line starts with a medication index (1., 1), 2., 2), '2VIPREDNI', etc.)
        if _starts_medication_row(text):
            flush_block()
            current_block.append({"text": text, "confidence": conf})
        elif current_block:
            # Continue accumulating details (e.g. SL: 20 Viên, Ghi chú, Sáng 1 viên)
            current_block.append({"text": text, "confidence": conf})
        elif STRENGTH_PATTERN.search(_normalize_ocr_strength_glitches(text)) or _extract_qty_and_unit(text) is not None:
            med = parse_medication_line(text, confidence=conf)
            if med:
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
    max_side = getattr(settings, "OCR_MAX_SIDE", 1280)
    img = preprocess_image_array(image_source, max_side=max_side) if preprocess else image_source

    if mode == "printed" and not use_mock and not HAS_PADDLE:
        api_key = _resolve_gemini_api_key()
        if api_key and api_key != "your_gemini_api_key_here":
            mode = "vlm"

    if mode == "printed":
        ocr_engine = PrintedOCREngine(
            lang=settings.OCR_LANG,
            device=settings.OCR_PADDLE_DEVICE,
            use_mock=use_mock,
        )
        lines = ocr_engine.extract_lines(img)
        return parse_ocr_lines_to_prescription(lines)

    if mode == "vlm":
        vlm_engine = VisionModelEngine(use_mock=use_mock)
        raw_dict = vlm_engine.analyze_image(img)
        return PrescriptionData.model_validate(raw_dict)

    raise ValueError(f"Unsupported extraction mode: '{mode}'. Choose 'vlm' or 'printed'.")
