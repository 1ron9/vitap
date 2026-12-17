#!/usr/bin/env python3
"""CLI runner for VitaP Module M2 — VAIPE OCR Benchmark Pipeline (feat/m2-integration).

Self-contained benchmark runner compatible with `feat/m2-integration`'s OCR & medication stack
(`app.services.ocr.extraction`, `app.services.ocr.ocr`, `app.services.ocr.vision_model`,
`app.services.fuzzy_matcher`).

Measures:
  1. Medication detection Precision / Recall / F1
  2. 5-Field Exact Match (Strict & Normalized): drug_name, strength, quantity, unit, instructions
  3. CER / WER (Micro & Macro on full text + Macro on drug names)
  4. Fallback Rate, Mode Distribution & Latency (Mean / P50 / P95 / Max)
  5. Optional Entity Resolution & LASA Audit (when --catalog is provided)

Exports:
  - summary.json          (strict JSON, no NaN/Infinity)
  - error_analysis.md     (Vietnamese Markdown report + error analysis tables for PA04)
  - per_sample_report.csv (per-sample metrics)
  - ocr_predictions.json  (saved predictions for fast offline re-evaluation / reparsing)

Usage examples:
  # 1. Run against VAIPE split folders (image/ + label/) in printed mode
  python scripts/benchmark_vaipe_ocr.py \
      --images-dir data/ocr_benchmark/image \
      --labels-dir data/ocr_benchmark/label \
      --mode printed \
      --output-dir artifacts/vaipe_benchmark

  # 2. Pure printed OCR without Gemini VLM fallback + drug catalog LASA audit
  python scripts/benchmark_vaipe_ocr.py \
      --images-dir data/ocr_benchmark/image \
      --labels-dir data/ocr_benchmark/label \
      --mode printed \
      --no-fallback \
      --catalog data/drugs_catalog.json \
      --output-dir artifacts/vaipe_benchmark

  # 3. Re-evaluate saved predictions JSON offline (or reparse raw_text with current parser)
  python scripts/benchmark_vaipe_ocr.py \
      --labels-dir data/ocr_benchmark/label \
      --predictions-json artifacts/vaipe_benchmark/ocr_predictions.json \
      --reparse-raw-text \
      --output-dir artifacts/vaipe_benchmark_reparsed
"""

from __future__ import annotations

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import unicodedata

# Ensure repository root and backend/ are importable when executed directly
REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (REPO_ROOT, REPO_ROOT / "backend"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

FIVE_FIELDS: Tuple[str, ...] = (
    "drug_name",
    "strength",
    "quantity",
    "unit",
    "instructions",
)
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".bmp", ".webp")

LEADING_INDEX_RE = re.compile(r"^\s*\d+\s*[\)\.\-:]\s*")
QTY_SL_RE = re.compile(
    r"(?:số\s*lượng|sl\s*[:\.]?\s*)?(?P<qty>\d+)\s*(?P<unit>[^\d\s]+(?:\s+[^\d\s]+)?)?",
    flags=re.IGNORECASE,
)
# NOTE: units must not be followed by a letter, otherwise "2 gói" / "1 lọ" / "5 lần" / "150 Granule"
# would be parsed as strengths "2 g" / "1 l" / "150 G" (`(?![^\W\d_])` == "not followed by a letter").
_STRENGTH_UNIT = r"(?:mg|mcg|ug|µg|gam|gr|g|ml|l|iu|ui|mmol|%)(?![^\W\d_])"
STRENGTH_EXTRACT_RE = re.compile(
    rf"\d+(?:[.,]\d+)?\s*{_STRENGTH_UNIT}"
    rf"(?:\s*[\+,/]\s*\d+(?:[.,]\d+)?\s*{_STRENGTH_UNIT})*",
    flags=re.IGNORECASE,
)
SINGLE_STRENGTH_TOKEN_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(mg|mcg|ug|µg|gam|gr|g|ml|l|iu|ui|mmol|%)(?![^\W\d_])",
    flags=re.IGNORECASE,
)
INSTRUCTION_NOTE_PREFIX_RE = re.compile(
    r"^\s*(?!(?:sáng|sang|trưa|trua|chiều|chieu|chiu|tối|toi|ti)\s*:)[^:\d]{1,48}:\s*",
    flags=re.IGNORECASE,
)
# Route/meal notes ("Uống", "Uống sau khi ăn,", "Ghi chú") are labelled `other` in VAIPE, never `usage`,
# so they must be ignored in the normalized instructions comparison (applied on diacritic-folded text).
INSTRUCTION_LEADING_NOTE_RE = re.compile(
    r"^\s*(?:ghi\s*chu\b[\s:;,\-]*)?(?:(?:uong|ung)\b[\s:;,\-]*)?(?:(?:truoc|truc|sau|trong)\s+(?:khi\s+)?an\b\s*)?[:,;.\-]*\s*",
    flags=re.IGNORECASE,
)
PACK_COUNT_RE = re.compile(r"\b\d+\s*'\s*s\b", flags=re.IGNORECASE)  # e.g. "TAB 60'S" (pack size)
RETRY_DELAY_RE = re.compile(r"retry in (\d+(?:\.\d+)?)s", flags=re.IGNORECASE)
TRANSIENT_ERROR_MARKERS = (
    "429", "503", "500 internal", "quota", "resourceexhausted", "resource exhausted",
    "unavailable", "high demand", "deadline", "timed out", "timeout", "rate limit",
)


# ---------------------------------------------------------------------------
# 1. Normalization & Similarity Utilities (self-contained)
# ---------------------------------------------------------------------------


def fold_vietnamese(text: str) -> str:
    """Lowercase and strip Vietnamese diacritics (including đ -> d)."""
    normalized = unicodedata.normalize("NFKD", (text or "").lower().replace("đ", "d"))
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def clean_name_for_match(text: str, strip_diacritics: bool = True) -> str:
    s = fold_vietnamese(text) if strip_diacritics else (text or "").lower()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_drug_core_name(text: str) -> str:
    """Strip strength tokens & punctuation to compare core brand/generic names."""
    s = STRENGTH_EXTRACT_RE.sub(" ", text or "")
    s = fold_vietnamese(s)
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_strength_canonical(text: Optional[str]) -> List[Tuple[float, str]]:
    """Convert strength string into sorted canonical (value, unit) pairs.

    Normalizes mass/volume equivalents:
      - 0.5g / 0,5g -> (500.0, 'mg')
      - 500mcg / 500µg -> (0.5, 'mg')
      - 1l -> (1000.0, 'ml')
      - ui -> iu
    """
    if not text:
        return []
    out: List[Tuple[float, str]] = []
    for num_raw, unit_raw in SINGLE_STRENGTH_TOKEN_RE.findall(text):
        try:
            val = float(num_raw.replace(",", "."))
        except ValueError:
            continue
        unit = unit_raw.lower()
        if unit in ("g", "gr", "gam"):
            val, unit = val * 1000.0, "mg"
        elif unit in ("mcg", "ug", "µg"):
            val, unit = val / 1000.0, "mg"
        elif unit == "l":
            val, unit = val * 1000.0, "ml"
        elif unit == "ui":
            unit = "iu"
        out.append((round(val, 6), unit))
    return sorted(out)


def compare_strengths(pred_strength: Optional[str], gt_strength: Optional[str]) -> str:
    """Return 'MATCH', 'CONFLICT', or 'UNKNOWN'."""
    p_vals = parse_strength_canonical(pred_strength)
    g_vals = parse_strength_canonical(gt_strength)
    if not p_vals or not g_vals:
        return "UNKNOWN"
    return "MATCH" if p_vals == g_vals else "CONFLICT"


def _fmt_num(val: float) -> str:
    return ("%.6f" % val).rstrip("0").rstrip(".")


def _strength_number_tokens(*strengths: Optional[str]) -> set:
    """All numeric spellings of the given strengths, raw and canonical (0,5g -> {'0.5', '500'})."""
    nums: set = set()
    for s in strengths:
        for num_raw, _unit in SINGLE_STRENGTH_TOKEN_RE.findall(s or ""):
            try:
                nums.add(_fmt_num(float(num_raw.replace(",", "."))))
            except ValueError:
                continue
        for val, _unit in parse_strength_canonical(s):
            nums.add(_fmt_num(val))
    return nums


def drug_name_key(text: str, strip_numbers: Optional[set] = None) -> str:
    """Space-insensitive, diacritic-folded drug-name key without strength / pack-size tokens.

    Bare numeric tokens equal to the medication strength are dropped, so a brand suffix such as
    "MEGLUCON 1000" (strength 1000mg) and "MEGLUCON" (strength 1000mg) compare equal, and
    "SAVILOSARTAN 50" == "SAVI LOSARTAN 50".
    """
    s = PACK_COUNT_RE.sub(" ", text or "")
    s = STRENGTH_EXTRACT_RE.sub(" ", s)
    s = fold_vietnamese(s)
    s = re.sub(r"(\d)[.,](\d)", r"\1.\2", s)
    tokens = re.findall(r"\d+(?:\.\d+)?|[^\W\d_]+", s)
    if strip_numbers:
        kept = []
        for tok in tokens:
            if tok[0].isdigit():
                try:
                    if _fmt_num(float(tok)) in strip_numbers:
                        continue
                except ValueError:
                    pass
            kept.append(tok)
        tokens = kept
    return "".join(tokens)


def canonical_generic_key(generic_text: Optional[str]) -> str:
    """Order-invariant active-ingredient key ('Caffeine + Acetaminophen' == 'Acetaminophen + Caffeine')."""
    raw = STRENGTH_EXTRACT_RE.sub(" ", generic_text or "")
    parts: List[str] = []
    for chunk in re.split(r"[\+,/;]", raw):
        c = clean_name_for_match(chunk, strip_diacritics=True)
        if not c:
            continue
        c = re.sub(r"\bparacetamol\b", "acetaminophen", c)
        parts.append(c)
    return " + ".join(sorted(set(parts)))


def _strip_redundant_strength_for_cer(name: str, strength_nums: Optional[set] = None) -> str:
    """Strip strength/pack tokens from drug_name while preserving case & Vietnamese diacritics for CER/WER."""
    s = PACK_COUNT_RE.sub(" ", name or "")
    s = STRENGTH_EXTRACT_RE.sub(" ", s)
    if strength_nums:
        kept: List[str] = []
        for tok in re.split(r"(\s+|[\-\(\),])", s):
            cand = tok.strip().replace(",", ".")
            if cand and re.fullmatch(r"\d+(?:\.\d+)?", cand):
                try:
                    if _fmt_num(float(cand)) in strength_nums:
                        continue
                except ValueError:
                    pass
            kept.append(tok)
        s = "".join(kept)
    s = re.sub(r"\(\s*\)", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -:,+/")
    return s or (name or "").strip()


def is_transient_error(exc: BaseException) -> bool:
    msg = f"{type(exc).__name__} {exc}".lower()
    return any(marker in msg for marker in TRANSIENT_ERROR_MARKERS)


def safe_float(val: float, digits: int = 4) -> Optional[float]:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), digits)


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(ordered[lo])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo))


def compute_name_similarity(a: str, b: str) -> float:
    """Use backend calculate_similarity when available, else SequenceMatcher."""
    try:
        from app.services.fuzzy_matcher import calculate_similarity

        return float(calculate_similarity(a, b))
    except Exception:
        na, nb = fold_vietnamese(a), fold_vietnamese(b)
        if not na or not nb:
            return 0.0
        return float(SequenceMatcher(None, na, nb).ratio())


# ---------------------------------------------------------------------------
# 2. Data Structures
# ---------------------------------------------------------------------------


@dataclass
class MedicationFields:
    drug_name: str
    strength: str = ""
    quantity: Optional[int] = None
    unit: str = ""
    instructions: str = ""
    confidence: float = 1.0
    mapping_id: Optional[int] = None
    raw_drug_line: str = ""


@dataclass
class VaipePrescriptionGT:
    sample_id: str
    image_path: Optional[str]
    json_path: str
    diagnosis: str
    date: str
    raw_text: str
    medications: List[MedicationFields] = field(default_factory=list)


@dataclass
class OcrPredictionRecord:
    sample_id: str
    raw_text: str
    medications: List[MedicationFields]
    requested_mode: str = "printed"
    actual_mode: str = "printed"  # printed | vlm | vlm_fallback | mock | failed
    fallback_triggered: bool = False
    fallback_reason: Optional[str] = None
    latency_ms: float = 0.0
    avg_confidence: float = 1.0
    error: Optional[str] = None
    model_name: Optional[str] = None  # PaddleOCR / actual Gemini model used (VLM cascades across models)
    attempts: int = 1


@dataclass
class FieldMismatchExample:
    sample_id: str
    field_name: str
    gt_drug_name: str
    gt_value: str
    pred_value: str


@dataclass
class SampleEvalResult:
    sample_id: str
    gt_med_count: int
    pred_med_count: int
    aligned_med_count: int
    field_exact_strict: Dict[str, int]
    field_exact_norm: Dict[str, int]
    all5_exact_strict: int
    all5_exact_norm: int
    cer_full: float
    wer_full: float
    cer_drug_names: float
    wer_drug_names: float
    cer_edits: int
    cer_ref_chars: int
    wer_edits: int
    wer_ref_words: int
    requested_mode: str
    actual_mode: str
    fallback_triggered: bool
    fallback_reason: Optional[str]
    latency_ms: float
    avg_confidence: float
    lasa_warnings: int = 0
    er_matched: int = 0
    er_ambiguous: int = 0
    er_unresolved: int = 0
    error: Optional[str] = None
    model_name: Optional[str] = None
    mismatch_examples: List[FieldMismatchExample] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 3. VAIPE Ground-Truth Parser
# ---------------------------------------------------------------------------


def _box_center_y(box: Sequence[float]) -> float:
    return (float(box[1]) + float(box[3])) / 2.0


def _box_height(box: Sequence[float]) -> float:
    return max(1.0, float(box[3]) - float(box[1]))


def _sort_boxes_reading_order(boxes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if len(boxes) <= 1:
        return list(boxes)
    by_cy = sorted(boxes, key=lambda it: (_box_center_y(it["box"]), float(it["box"][0])))
    lines: List[List[Dict[str, Any]]] = []
    for item in by_cy:
        cy = _box_center_y(item["box"])
        h = _box_height(item["box"])
        if not lines:
            lines.append([item])
            continue
        cur_line = lines[-1]
        line_cy = sum(_box_center_y(x["box"]) for x in cur_line) / len(cur_line)
        line_h = sum(_box_height(x["box"]) for x in cur_line) / len(cur_line)
        tol = max(14.0, 0.5 * max(h, line_h))
        if abs(cy - line_cy) <= tol:
            cur_line.append(item)
        else:
            lines.append([item])
    ordered: List[Dict[str, Any]] = []
    for ln in lines:
        ordered.extend(sorted(ln, key=lambda it: float(it["box"][0])))
    return ordered


def _split_vaipe_drugname_and_strength(raw_text: str) -> Tuple[str, str]:
    cleaned = LEADING_INDEX_RE.sub("", raw_text.strip())
    strength_matches = STRENGTH_EXTRACT_RE.findall(cleaned)
    strength_str = ""
    if strength_matches:
        chosen: List[str] = []
        for sm in strength_matches:
            canon = parse_strength_canonical(sm)
            if canon and not any(canon == parse_strength_canonical(prev) for prev in chosen):
                chosen.append(sm.strip())
        strength_str = ", ".join(chosen) if chosen else strength_matches[0].strip()

    name_preserved = STRENGTH_EXTRACT_RE.sub(" ", cleaned)
    name_preserved = re.sub(r"\(\s+", "(", name_preserved)
    name_preserved = re.sub(r"\s+\)", ")", name_preserved)
    name_preserved = re.sub(r"\(\s*\)", "", name_preserved)
    name_preserved = re.sub(r"\s+", " ", name_preserved).strip(" ,;:+/-")
    return name_preserved or cleaned, strength_str


def _parse_vaipe_quantity_and_unit(raw_text: str) -> Tuple[Optional[int], str]:
    if not raw_text:
        return None, ""
    m = QTY_SL_RE.search(raw_text.strip())
    if not m:
        return None, ""
    return int(m.group("qty")), (m.group("unit") or "").strip()


def parse_vaipe_ground_truth(json_path: Path, image_path: Optional[Path] = None) -> VaipePrescriptionGT:
    items: List[Dict[str, Any]] = json.loads(json_path.read_text(encoding="utf-8"))
    # Reference text for CER/WER must follow the same visual reading order (line-grouped, left->right)
    # as OCR output; sorting by box top only scrambles boxes of the same visual line.
    reading_order = _sort_boxes_reading_order([it for it in items if it.get("text") and it.get("box")])
    raw_text = "\n".join(str(it.get("text", "")).strip() for it in reading_order)

    diagnose_parts = [str(it["text"]).strip() for it in reading_order if it.get("label") == "diagnose" and it.get("text")]
    date_parts = [str(it["text"]).strip() for it in reading_order if it.get("label") == "date" and it.get("text")]

    drug_boxes = sorted([it for it in items if it.get("label") == "drugname"], key=lambda it: it["box"][1])
    qty_boxes = [it for it in items if it.get("label") == "quantity"]
    usage_boxes = [it for it in items if it.get("label") == "usage"]

    qty_by_drug_idx: Dict[int, Dict[str, Any]] = {}
    for qb in qty_boxes:
        if not drug_boxes:
            break
        qcy = _box_center_y(qb["box"])
        best_idx: Optional[int] = None
        for i, db in enumerate(drug_boxes):
            row_top = float(db["box"][1]) - 12.0
            next_row_top = float(drug_boxes[i + 1]["box"][1]) - 12.0 if i + 1 < len(drug_boxes) else float("inf")
            if row_top <= qcy < next_row_top:
                best_idx = i
                break
        if best_idx is None:
            best_idx = min(range(len(drug_boxes)), key=lambda i: abs(_box_center_y(drug_boxes[i]["box"]) - qcy))
        if best_idx not in qty_by_drug_idx or abs(_box_center_y(drug_boxes[best_idx]["box"]) - qcy) < abs(
            _box_center_y(drug_boxes[best_idx]["box"]) - _box_center_y(qty_by_drug_idx[best_idx]["box"])
        ):
            qty_by_drug_idx[best_idx] = qb

    usage_by_drug_idx: Dict[int, List[Dict[str, Any]]] = {i: [] for i in range(len(drug_boxes))}
    for ub in usage_boxes:
        ucy = _box_center_y(ub["box"])
        for i, db in enumerate(drug_boxes):
            row_top = float(db["box"][1]) - 5.0
            next_row_top = float(drug_boxes[i + 1]["box"][1]) - 5.0 if i + 1 < len(drug_boxes) else float("inf")
            if row_top <= ucy < next_row_top:
                usage_by_drug_idx[i].append(ub)
                break

    medications: List[MedicationFields] = []
    for idx, db in enumerate(drug_boxes):
        raw_drug_text = str(db.get("text", "")).strip()
        drug_name, strength = _split_vaipe_drugname_and_strength(raw_drug_text)
        qb = qty_by_drug_idx.get(idx)
        qty, unit = _parse_vaipe_quantity_and_unit(str(qb["text"]) if qb else "")
        ubs = _sort_boxes_reading_order(usage_by_drug_idx.get(idx, []))
        instructions = ", ".join(str(u["text"]).strip() for u in ubs if u.get("text"))
        medications.append(
            MedicationFields(
                drug_name=drug_name,
                strength=strength,
                quantity=qty,
                unit=unit,
                instructions=instructions,
                confidence=1.0,
                mapping_id=db.get("mapping"),
                raw_drug_line=raw_drug_text,
            )
        )

    return VaipePrescriptionGT(
        sample_id=json_path.stem,
        image_path=str(image_path) if image_path else None,
        json_path=str(json_path),
        diagnosis=" ".join(diagnose_parts),
        date=" ".join(date_parts),
        raw_text=raw_text,
        medications=medications,
    )


# ---------------------------------------------------------------------------
# 4. OCR Execution Wrapper (feat/m2-integration native)
# ---------------------------------------------------------------------------


def _prescription_to_med_fields(parsed: Any) -> Tuple[List[MedicationFields], float]:
    meds: List[MedicationFields] = []
    confs: List[float] = []
    for m in getattr(parsed, "medications", []) or []:
        c = float(m.confidence) if m.confidence is not None else 1.0
        confs.append(c)
        meds.append(
            MedicationFields(
                drug_name=str(m.drug_name or ""),
                strength=str(m.strength or ""),
                quantity=int(m.quantity) if m.quantity is not None else None,
                unit=str(m.unit or ""),
                instructions=str(m.instructions or ""),
                confidence=round(c, 4),
            )
        )
    avg_conf = sum(confs) / len(confs) if confs else 0.0
    return meds, round(avg_conf, 4)


def run_ocr_on_image(
    image_path: Path,
    sample_id: str,
    requested_mode: str = "printed",
    use_mock: bool = False,
    allow_fallback: bool = True,
    min_avg_confidence: float = 0.65,
    max_retries: int = 2,
    retry_backoff_s: float = 20.0,
) -> OcrPredictionRecord:
    """Run feat/m2-integration OCR pipeline with explicit fallback, retry & latency tracking.

    - Transient API errors (429 quota / 503 overload / timeouts) are retried with linear backoff
      instead of being silently scored as an empty prescription.
    - Backoff sleep time is excluded from `latency_ms` (it is a benchmark artefact, not pipeline latency).
    - The model actually used is recorded (Gemini VLM cascades across several models on 429/404).
    """
    t0 = time.perf_counter()
    state = {"sleep_s": 0.0, "attempts": 0}

    def _latency_ms() -> float:
        return round(max(0.0, time.perf_counter() - t0 - state["sleep_s"]) * 1000.0, 2)

    def _extract(mode: str, preprocess: bool, mock: bool = False) -> Any:
        last_exc: Optional[BaseException] = None
        for attempt in range(max(0, max_retries) + 1):
            state["attempts"] += 1
            try:
                return extract_prescription(image_path, mode=mode, preprocess=preprocess, use_mock=mock)
            except Exception as exc:  # noqa: BLE001 - re-raised below when not transient
                last_exc = exc
                if attempt >= max_retries or not is_transient_error(exc):
                    raise
                hinted = RETRY_DELAY_RE.search(str(exc))
                wait_s = min(60.0, float(hinted.group(1)) + 1.5) if hinted else retry_backoff_s * (attempt + 1)
                state["sleep_s"] += wait_s
                time.sleep(wait_s)
        raise RuntimeError(str(last_exc))  # pragma: no cover

    def _record(parsed: Any, req_mode: str, act_mode: str, **extra: Any) -> OcrPredictionRecord:
        meds, avg_conf = _prescription_to_med_fields(parsed)
        return OcrPredictionRecord(
            sample_id=sample_id,
            raw_text=str(getattr(parsed, "raw_text", "") or ""),
            medications=meds,
            requested_mode=req_mode,
            actual_mode=act_mode,
            latency_ms=_latency_ms(),
            avg_confidence=avg_conf,
            model_name=getattr(parsed, "model_name", None),
            attempts=state["attempts"],
            **extra,
        )

    def _failed(req_mode: str, error: str, **extra: Any) -> OcrPredictionRecord:
        return OcrPredictionRecord(
            sample_id=sample_id,
            raw_text="",
            medications=[],
            requested_mode=req_mode,
            actual_mode="failed",
            latency_ms=_latency_ms(),
            avg_confidence=0.0,
            error=error,
            attempts=state["attempts"],
            **extra,
        )

    try:
        from app.services.ocr.extraction import extract_prescription
        from app.services.ocr.ocr import HAS_PADDLE
        from app.services.ocr.vision_model import _resolve_gemini_api_key
    except Exception as exc:
        return _failed(requested_mode, f"import_error: {exc}")

    def _has_gemini_key() -> bool:
        key = _resolve_gemini_api_key()
        return bool(key and key != "your_gemini_api_key_here")

    if use_mock:
        try:
            return _record(_extract("printed", preprocess=False, mock=True), "mock", "mock")
        except Exception as exc:
            return _failed("mock", str(exc))

    if requested_mode == "vlm":
        try:
            return _record(_extract("vlm", preprocess=True), "vlm", "vlm")
        except Exception as exc:
            return _failed("vlm", str(exc))

    # Printed mode with optional fallback tracking
    fallback_reason: Optional[str] = None
    if not HAS_PADDLE:
        if not allow_fallback or not _has_gemini_key():
            return _failed("printed", "paddleocr_unavailable")
        fallback_reason = "paddle_unavailable"
    else:
        try:
            parsed = _extract("printed", preprocess=True)
            meds, avg_conf = _prescription_to_med_fields(parsed)
            if not allow_fallback or not _has_gemini_key():
                return _record(parsed, "printed", "printed")
            if not meds:
                fallback_reason = "empty_medications"
            elif avg_conf < min_avg_confidence:
                fallback_reason = f"low_confidence({avg_conf:.2f}<{min_avg_confidence:.2f})"
            else:
                return _record(parsed, "printed", "printed")
        except Exception as exc:
            if not allow_fallback or not _has_gemini_key():
                return _failed("printed", str(exc))
            fallback_reason = f"printed_error:{type(exc).__name__}"

    # Fallback to Gemini VLM
    try:
        return _record(
            _extract("vlm", preprocess=True),
            "printed",
            "vlm_fallback",
            fallback_triggered=True,
            fallback_reason=fallback_reason,
        )
    except Exception as exc:
        return _failed(
            "printed",
            f"vlm_fallback_failed: {exc}",
            fallback_triggered=True,
            fallback_reason=fallback_reason,
        )


def reparse_prediction_from_raw_text(pred: OcrPredictionRecord) -> OcrPredictionRecord:
    """Re-run current feat/m2-integration line parser on saved raw_text without re-running OCR.

    Only PaddleOCR (printed/mock) records are reparsed: VLM medications come from Gemini's structured
    JSON, and its free-form raw_text is not the line stream the printed parser was designed for.
    Failed records stay failed (their raw_text is empty).
    """
    if pred.actual_mode not in ("printed", "mock"):
        return pred
    from app.services.ocr.extraction import parse_ocr_lines_to_prescription

    lines = [
        {"text": ln.strip(), "confidence": pred.avg_confidence or 1.0}
        for ln in (pred.raw_text or "").splitlines()
        if ln.strip()
    ]
    parsed = parse_ocr_lines_to_prescription(lines)
    meds, avg_conf = _prescription_to_med_fields(parsed)
    return OcrPredictionRecord(
        sample_id=pred.sample_id,
        raw_text=pred.raw_text,
        medications=meds,
        requested_mode=pred.requested_mode,
        actual_mode=pred.actual_mode,
        fallback_triggered=pred.fallback_triggered,
        fallback_reason=pred.fallback_reason,
        latency_ms=pred.latency_ms,
        avg_confidence=avg_conf or pred.avg_confidence,
        error=pred.error,
        model_name=pred.model_name,
        attempts=pred.attempts,
    )


# ---------------------------------------------------------------------------
# 5. CER / WER & 5-Field Exact Match Evaluation
# ---------------------------------------------------------------------------


def _levenshtein_seq(ref: Sequence[Any], hyp: Sequence[Any]) -> int:
    n, m = len(ref), len(hyp)
    if n == 0:
        return m
    if m == 0:
        return n
    prev = list(range(m + 1))
    curr = [0] * (m + 1)
    for i in range(1, n + 1):
        curr[0] = i
        r_item = ref[i - 1]
        for j in range(1, m + 1):
            cost = 0 if r_item == hyp[j - 1] else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev, curr = curr, prev
    return prev[m]


def compute_cer(reference: str, hypothesis: str) -> Tuple[float, int, int]:
    ref = re.sub(r"\s+", " ", (reference or "").strip())
    hyp = re.sub(r"\s+", " ", (hypothesis or "").strip())
    if not ref:
        return (0.0 if not hyp else 1.0), len(hyp), 0
    edits = _levenshtein_seq(list(ref), list(hyp))
    return edits / len(ref), edits, len(ref)


def compute_wer(reference: str, hypothesis: str) -> Tuple[float, int, int]:
    ref_words = re.sub(r"\s+", " ", (reference or "").strip()).split()
    hyp_words = re.sub(r"\s+", " ", (hypothesis or "").strip()).split()
    if not ref_words:
        return (0.0 if not hyp_words else 1.0), len(hyp_words), 0
    edits = _levenshtein_seq(ref_words, hyp_words)
    return edits / len(ref_words), edits, len(ref_words)


def _norm_field_text(text: str, strip_diacritics: bool = False) -> str:
    s = fold_vietnamese(text) if strip_diacritics else (text or "").lower()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_instructions(text: str) -> str:
    """Normalized instructions: drop note prefix ("Ghi chú Uống:") and route/meal notes ("Uống sau khi ăn,")."""
    s = INSTRUCTION_NOTE_PREFIX_RE.sub("", text or "", count=1)
    s = fold_vietnamese(s)
    s = INSTRUCTION_LEADING_NOTE_RE.sub("", s, count=1)
    return _norm_field_text(s, strip_diacritics=True)


def _field_exact_match(
    field_name: str,
    gt_val: Any,
    pred_val: Any,
    strict: bool = False,
    gt_strength: Optional[str] = None,
    pred_strength: Optional[str] = None,
) -> bool:
    if field_name == "quantity":
        if gt_val is None and pred_val is None:
            return True
        if gt_val is None or pred_val is None:
            return False
        try:
            return int(gt_val) == int(pred_val)
        except (TypeError, ValueError):
            return False

    gt_s = str(gt_val or "").strip()
    pred_s = str(pred_val or "").strip()

    if field_name == "strength":
        if not gt_s and not pred_s:
            return True
        if strict:
            return _norm_field_text(gt_s) == _norm_field_text(pred_s)
        cmp_res = compare_strengths(pred_s, gt_s)
        if cmp_res != "UNKNOWN":
            return cmp_res == "MATCH"
        return _norm_field_text(gt_s) == _norm_field_text(pred_s)

    if strict:
        return _norm_field_text(gt_s, strip_diacritics=False) == _norm_field_text(pred_s, strip_diacritics=False)

    if field_name == "drug_name":
        if _norm_field_text(gt_s, strip_diacritics=True) == _norm_field_text(pred_s, strip_diacritics=True):
            return True
        strip_nums = _strength_number_tokens(gt_strength, pred_strength)
        g_key = drug_name_key(gt_s, strip_nums)
        p_key = drug_name_key(pred_s, strip_nums)
        return bool(g_key) and g_key == p_key

    if field_name == "instructions":
        return _norm_instructions(gt_s) == _norm_instructions(pred_s)

    return _norm_field_text(gt_s, strip_diacritics=True) == _norm_field_text(pred_s, strip_diacritics=True)


def _name_similarity_for_alignment(
    gt_name: str,
    pred_name: str,
    gt_strength: Optional[str] = None,
    pred_strength: Optional[str] = None,
) -> float:
    """Levenshtein ratio on strength-stripped, space-insensitive names ("STACETAM" ~ "STACETAM 800MG")."""
    strip_nums = _strength_number_tokens(gt_strength, pred_strength)
    best = 0.0
    for nums in (None, strip_nums if strip_nums else None):
        g_key = drug_name_key(gt_name, nums)
        p_key = drug_name_key(pred_name, nums)
        if not g_key or not p_key:
            continue
        edits = _levenshtein_seq(list(g_key), list(p_key))
        best = max(best, 1.0 - edits / max(len(g_key), len(p_key)))
    return best


def align_medications(
    gt_meds: Sequence[MedicationFields],
    pred_meds: Sequence[MedicationFields],
    min_score: float = 0.35,
) -> Tuple[List[Tuple[int, int, float]], List[int], List[int]]:
    scored_pairs: List[Tuple[float, int, int]] = []
    for gi, gm in enumerate(gt_meds):
        for pi, pm in enumerate(pred_meds):
            sim = _name_similarity_for_alignment(gm.drug_name, pm.drug_name, gm.strength, pm.strength)
            if sim >= min_score:
                scored_pairs.append((sim, gi, pi))

    scored_pairs.sort(key=lambda x: x[0], reverse=True)
    used_gt: set[int] = set()
    used_pred: set[int] = set()
    matched: List[Tuple[int, int, float]] = []
    for sim, gi, pi in scored_pairs:
        if gi not in used_gt and pi not in used_pred:
            used_gt.add(gi)
            used_pred.add(pi)
            matched.append((gi, pi, round(sim, 4)))
    unmatched_gt = [i for i in range(len(gt_meds)) if i not in used_gt]
    unmatched_pred = [i for i in range(len(pred_meds)) if i not in used_pred]
    return matched, unmatched_gt, unmatched_pred


# ---------------------------------------------------------------------------
# 6. Lightweight In-Memory Entity Resolution & LASA Audit (matching service.py)
# ---------------------------------------------------------------------------


class LightweightCatalogAudit:
    """Indexed entity resolver with canonical strength & LASA safety audit.

    Fixes three catalog-audit bugs that inflated AMBIGUOUS / LASA warnings on 37k+ drug catalogs:
      1. Canonical unit-aware strength comparison (`0,5g == 500mg`, `10 == 10,0`, order-invariant combinations,
         fallback to strength embedded in `brand_name` when `strength` column is `--`/empty).
      2. Deterministic tie-breaking: among equal-similarity candidates, prefers `strength == MATCH` over
         `UNKNOWN` over `CONFLICT`, and prefers matching both brand & generic over generic-only matches.
      3. Order-invariant compound generic comparison (`Acetaminophen + Caffeine == Caffeine + Acetaminophen`),
         scanning `candidates[1:]` for the highest-scoring distinct-generic LASA rival, and blocking
         unverified `--` strength rows when known same-generic entries conflict with the queried strength.
    """

    def __init__(
        self,
        rows: Sequence[Dict[str, Any]],
        match_threshold: float = 0.85,
        ambiguous_threshold: float = 0.60,
        min_top2_margin: float = 0.05,
        override_first_char_threshold: float = 0.99,
        strength_match_bonus: float = 0.03,
        strength_mismatch_penalty: float = 0.12,
    ) -> None:
        self.match_threshold = match_threshold
        self.ambiguous_threshold = ambiguous_threshold
        self.min_top2_margin = min_top2_margin
        self.override_first_char_threshold = override_first_char_threshold
        self.strength_match_bonus = strength_match_bonus
        self.strength_mismatch_penalty = strength_mismatch_penalty
        self.drugs: List[Dict[str, Any]] = []
        self._token_index: Dict[str, List[int]] = {}
        self._cache: Dict[Tuple[str, str], Tuple[str, bool]] = {}
        for idx, r in enumerate(rows):
            brand = str(r.get("brand_name") or r.get("name") or "").strip()
            generic = str(r.get("generic_name") or "").strip()
            strength = str(r.get("strength") or "").strip()
            eff_strength = strength if parse_strength_canonical(strength) else (brand if parse_strength_canonical(brand) else "")
            drug_id = str(r.get("drug_id") or r.get("id") or idx)
            entry = {
                "drug_id": drug_id,
                "brand_name": brand,
                "generic_name": generic,
                "strength": strength,
                "effective_strength": eff_strength,
                "brand_fold": fold_vietnamese(brand),
                "generic_fold": fold_vietnamese(generic),
                "generic_key": canonical_generic_key(generic) or fold_vietnamese(brand),
            }
            self.drugs.append(entry)
            for tok in self._index_tokens(f"{entry['brand_fold']} {entry['generic_fold']}"):
                self._token_index.setdefault(tok[:4], []).append(idx)

    @staticmethod
    def _index_tokens(folded: str) -> set:
        return set(re.findall(r"[^\W\d_][^\W_]{2,}", folded))

    def resolve(self, raw_name: str, raw_strength: Optional[str]) -> Tuple[str, bool]:
        """Return (resolution_status, lasa_warning_triggered)."""
        key = ((raw_name or "").strip(), (raw_strength or "").strip())
        if key not in self._cache:
            self._cache[key] = self._resolve_uncached(*key)
        return self._cache[key]

    def _resolve_uncached(self, raw_name: str, raw_strength: str) -> Tuple[str, bool]:
        q_fold = fold_vietnamese(raw_name)
        if not q_fold.strip():
            return "UNRESOLVED_DRUG", False
        cand_indices: set = set()
        for tok in self._index_tokens(q_fold):
            cand_indices.update(self._token_index.get(tok[:4], ()))
        if not cand_indices:
            return "UNRESOLVED_DRUG", False

        base_names = [raw_name]
        # VAIPE prescriptions often format lines as "Generic (Brand)"; try both parts as variants.
        for paren_m in re.finditer(r"\(([^()]+)\)", raw_name):
            inner = paren_m.group(1).strip()
            outer = (raw_name[: paren_m.start()] + " " + raw_name[paren_m.end() :]).strip(" ,;:-")
            for part in (outer, inner):
                if part and part not in base_names:
                    base_names.append(part)

        variants: List[str] = []
        for bn in base_names:
            if bn not in variants:
                variants.append(bn)
            if raw_strength:
                compact = raw_strength.replace(" ", "")
                num_prefix = "".join(ch for ch in compact if ch.isdigit() or ch in ".,/")
                for v in (f"{bn} {raw_strength}", f"{bn} {compact}", f"{bn} {num_prefix}" if num_prefix else ""):
                    v = v.strip()
                    if v and v not in variants:
                        variants.append(v)
        variant_folds = [fold_vietnamese(v) for v in variants]
        variant_firsts = [next((ch for ch in vf if ch.isalnum()), "") for vf in variant_folds]
        has_query_strength = bool(parse_strength_canonical(raw_strength))

        # (eff_score, str_rank, base_score, secondary_score, first_ok, str_status, drug)
        scored: List[Tuple[float, int, float, float, bool, str, Dict[str, Any]]] = []
        for idx in sorted(cand_indices):
            d = self.drugs[idx]
            best_pair: Optional[Tuple[float, float, str, str]] = None
            for qv, q_first in zip(variant_folds, variant_firsts):
                s_b = compute_name_similarity(qv, d["brand_fold"]) if d["brand_fold"] else 0.0
                s_g = compute_name_similarity(qv, d["generic_fold"]) if d["generic_fold"] else 0.0
                sc = max(s_b, s_g)
                sec = min(s_b, s_g)
                tgt = d["brand_fold"] if s_b >= s_g else d["generic_fold"]
                if best_pair is None or (sc, sec) > (best_pair[0], best_pair[1]):
                    best_pair = (sc, sec, tgt, q_first)
            if best_pair is None:
                continue
            base_score, sec_score, target, q_first = best_pair
            t_first = next((ch for ch in target if ch.isalnum()), "")
            first_ok = bool(q_first and t_first and q_first == t_first)
            str_status = compare_strengths(raw_strength, d["effective_strength"])
            eff_score = base_score
            if str_status == "MATCH":
                eff_score = min(1.0, base_score + self.strength_match_bonus)
                str_rank = 2
            elif str_status == "CONFLICT":
                eff_score = max(0.0, base_score - self.strength_mismatch_penalty)
                str_rank = 0
            else:
                str_rank = 1

            if max(base_score, eff_score) >= self.ambiguous_threshold:
                scored.append((round(eff_score, 4), str_rank, round(base_score, 4), round(sec_score, 4), first_ok, str_status, d))

        if not scored:
            return "UNRESOLVED_DRUG", False

        scored.sort(key=lambda it: (it[0], it[1], it[2], it[3]), reverse=True)
        top_eff, _top_rank, top_base, _top_sec, top_first_ok, top_str_status, top_drug = scored[0]
        if top_eff < self.ambiguous_threshold and top_base < self.ambiguous_threshold:
            return "UNRESOLVED_DRUG", False

        top_str_conflict = top_str_status == "CONFLICT"
        if has_query_strength and top_str_status == "UNKNOWN":
            same_gen_statuses = [it[5] for it in scored[1:] if it[6]["generic_key"] == top_drug["generic_key"]]
            if "CONFLICT" in same_gen_statuses and "MATCH" not in same_gen_statuses:
                top_str_conflict = True

        top2_distinct_eff: Optional[float] = None
        for cand in scored[1:]:
            if cand[6]["generic_key"] != top_drug["generic_key"]:
                top2_distinct_eff = cand[0]
                break

        ambiguous_tie = top2_distinct_eff is not None and (top_eff - top2_distinct_eff) < self.min_top2_margin
        lasa_warn = bool(ambiguous_tie or top_str_conflict or (top_eff >= self.match_threshold and not top_first_ok))
        if (
            top_eff >= self.match_threshold
            and (top_base >= self.override_first_char_threshold or top_first_ok)
            and not top_str_conflict
            and not ambiguous_tie
        ):
            return "MATCHED", lasa_warn
        return "AMBIGUOUS", lasa_warn


# ---------------------------------------------------------------------------
# 7. Per-Sample Evaluation, Aggregation & Reporting (JSON + MD + CSV)
# ---------------------------------------------------------------------------


def evaluate_sample(
    gt: VaipePrescriptionGT,
    pred: OcrPredictionRecord,
    catalog_audit: Optional[LightweightCatalogAudit] = None,
    alignment_min_score: float = 0.35,
) -> SampleEvalResult:
    matched, unmatched_gt, unmatched_pred = align_medications(
        gt.medications,
        pred.medications,
        min_score=alignment_min_score,
    )
    strict_hits = {f: 0 for f in FIVE_FIELDS}
    norm_hits = {f: 0 for f in FIVE_FIELDS}
    all5_strict = 0
    all5_norm = 0
    mismatch_examples: List[FieldMismatchExample] = []

    gt_drug_parts: List[str] = []
    pred_drug_parts: List[str] = []

    for gi, pi, _ in sorted(matched, key=lambda it: it[0]):
        gm = gt.medications[gi]
        pm = pred.medications[pi]
        str_nums = _strength_number_tokens(gm.strength, pm.strength)
        gt_drug_parts.append(_strip_redundant_strength_for_cer(gm.drug_name, str_nums))
        pred_drug_parts.append(_strip_redundant_strength_for_cer(pm.drug_name, str_nums))

        row_strict = True
        row_norm = True
        for fname in FIVE_FIELDS:
            g_val = getattr(gm, fname)
            p_val = getattr(pm, fname)
            if _field_exact_match(
                fname, g_val, p_val, strict=True, gt_strength=gm.strength, pred_strength=pm.strength
            ):
                strict_hits[fname] += 1
            else:
                row_strict = False
            if _field_exact_match(
                fname, g_val, p_val, strict=False, gt_strength=gm.strength, pred_strength=pm.strength
            ):
                norm_hits[fname] += 1
            else:
                row_norm = False
                mismatch_examples.append(
                    FieldMismatchExample(
                        sample_id=gt.sample_id,
                        field_name=fname,
                        gt_drug_name=gm.drug_name,
                        gt_value=str(g_val if g_val is not None else ""),
                        pred_value=str(p_val if p_val is not None else ""),
                    )
                )
        if row_strict:
            all5_strict += 1
        if row_norm:
            all5_norm += 1

    for gi in unmatched_gt:
        gm = gt.medications[gi]
        gt_drug_parts.append(_strip_redundant_strength_for_cer(gm.drug_name, _strength_number_tokens(gm.strength)))
    for pi in unmatched_pred:
        pm = pred.medications[pi]
        pred_drug_parts.append(_strip_redundant_strength_for_cer(pm.drug_name, _strength_number_tokens(pm.strength)))

    cer_full, cer_edits, cer_chars = compute_cer(gt.raw_text, pred.raw_text)
    wer_full, wer_edits, wer_words = compute_wer(gt.raw_text, pred.raw_text)
    cer_drugs, _, _ = compute_cer(" ".join(gt_drug_parts), " ".join(pred_drug_parts))
    wer_drugs, _, _ = compute_wer(" ".join(gt_drug_parts), " ".join(pred_drug_parts))

    lasa_warnings = 0
    er_matched = 0
    er_ambiguous = 0
    er_unresolved = 0
    if catalog_audit is not None:
        for pm in pred.medications:
            status, lasa_warn = catalog_audit.resolve(pm.drug_name, pm.strength)
            if status == "MATCHED":
                er_matched += 1
            elif status == "AMBIGUOUS":
                er_ambiguous += 1
            else:
                er_unresolved += 1
            if lasa_warn:
                lasa_warnings += 1

    return SampleEvalResult(
        sample_id=gt.sample_id,
        gt_med_count=len(gt.medications),
        pred_med_count=len(pred.medications),
        aligned_med_count=len(matched),
        field_exact_strict=strict_hits,
        field_exact_norm=norm_hits,
        all5_exact_strict=all5_strict,
        all5_exact_norm=all5_norm,
        cer_full=cer_full,
        wer_full=wer_full,
        cer_drug_names=cer_drugs,
        wer_drug_names=wer_drugs,
        cer_edits=cer_edits,
        cer_ref_chars=cer_chars,
        wer_edits=wer_edits,
        wer_ref_words=wer_words,
        requested_mode=pred.requested_mode,
        actual_mode=pred.actual_mode,
        fallback_triggered=pred.fallback_triggered,
        fallback_reason=pred.fallback_reason,
        latency_ms=pred.latency_ms,
        avg_confidence=pred.avg_confidence,
        lasa_warnings=lasa_warnings,
        er_matched=er_matched,
        er_ambiguous=er_ambiguous,
        er_unresolved=er_unresolved,
        error=pred.error,
        model_name=pred.model_name,
        mismatch_examples=mismatch_examples,
    )


def _compute_detection_and_fields(subset: Sequence[SampleEvalResult]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    sub_gt = sum(r.gt_med_count for r in subset)
    sub_pred = sum(r.pred_med_count for r in subset)
    sub_aligned = sum(r.aligned_med_count for r in subset)
    prec = sub_aligned / sub_pred if sub_pred else 0.0
    rec = sub_aligned / sub_gt if sub_gt else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    denom = sub_gt or 1
    det = {
        "total_gt_medications": sub_gt,
        "total_pred_medications": sub_pred,
        "aligned_medications": sub_aligned,
        "missing_medications": max(0, sub_gt - sub_aligned),
        "extra_medications": max(0, sub_pred - sub_aligned),
        "precision": safe_float(prec),
        "recall": safe_float(rec),
        "f1": safe_float(f1),
    }
    fields = {
        "strict": {f: safe_float(sum(r.field_exact_strict[f] for r in subset) / denom) for f in FIVE_FIELDS},
        "normalized": {f: safe_float(sum(r.field_exact_norm[f] for r in subset) / denom) for f in FIVE_FIELDS},
        "all_5_fields_strict": safe_float(sum(r.all5_exact_strict for r in subset) / denom),
        "all_5_fields_normalized": safe_float(sum(r.all5_exact_norm for r in subset) / denom),
    }
    return det, fields


def aggregate_benchmark_results(results: Sequence[SampleEvalResult]) -> Dict[str, Any]:
    n = len(results)
    ok_results = [r for r in results if r.actual_mode != "failed"]
    failed_results = [r for r in results if r.actual_mode == "failed"]
    eval_pool = ok_results if ok_results else list(results)
    n_eval = len(eval_pool)

    med_detection, five_field = _compute_detection_and_fields(results)
    ok_med_detection, ok_five_field = _compute_detection_and_fields(eval_pool)

    # Compute CER/WER & latency over succeeded OCR runs (when any exist) so HTTP 429/503 API
    # rejectionsneither masquerade as 100% character error nor pull P50 latency down via 500ms fast-fails.
    tot_cer_edits = sum(r.cer_edits for r in eval_pool)
    tot_cer_chars = sum(r.cer_ref_chars for r in eval_pool)
    tot_wer_edits = sum(r.wer_edits for r in eval_pool)
    tot_wer_words = sum(r.wer_ref_words for r in eval_pool)

    cer_micro = tot_cer_edits / tot_cer_chars if tot_cer_chars else 0.0
    cer_macro = sum(r.cer_full for r in eval_pool) / n_eval if n_eval else 0.0
    wer_micro = tot_wer_edits / tot_wer_words if tot_wer_words else 0.0
    wer_macro = sum(r.wer_full for r in eval_pool) / n_eval if n_eval else 0.0
    cer_drugs_macro = sum(r.cer_drug_names for r in eval_pool) / n_eval if n_eval else 0.0
    wer_drugs_macro = sum(r.wer_drug_names for r in eval_pool) / n_eval if n_eval else 0.0

    fb_count = sum(1 for r in results if r.fallback_triggered)
    mode_dist: Dict[str, int] = {}
    fb_reasons: Dict[str, int] = {}
    model_dist: Dict[str, int] = {}
    for r in results:
        mode_dist[r.actual_mode] = mode_dist.get(r.actual_mode, 0) + 1
        if r.fallback_reason:
            fb_reasons[r.fallback_reason] = fb_reasons.get(r.fallback_reason, 0) + 1
        if r.model_name:
            model_dist[r.model_name] = model_dist.get(r.model_name, 0) + 1

    latencies = [r.latency_ms for r in eval_pool if r.latency_ms >= 0]
    field_error_counts = {f: 0 for f in FIVE_FIELDS}
    for r in results:
        for ex in r.mismatch_examples:
            field_error_counts[ex.field_name] = field_error_counts.get(ex.field_name, 0) + 1

    failed_gt_meds = sum(r.gt_med_count for r in failed_results)
    ok_missed_meds = ok_med_detection["missing_medications"] if ok_results else med_detection["missing_medications"]

    er_total = sum(r.er_matched + r.er_ambiguous + r.er_unresolved for r in results)
    payload: Dict[str, Any] = {
        "total_samples": n,
        "succeeded_samples": len(ok_results),
        "failed_samples": len(failed_results),
        "medication_detection": med_detection,
        "five_field_exact_match": five_field,
        "text_error_rates": {
            "cer_micro": safe_float(cer_micro),
            "cer_macro": safe_float(cer_macro),
            "wer_micro": safe_float(wer_micro),
            "wer_macro": safe_float(wer_macro),
            "cer_drug_names_macro": safe_float(cer_drugs_macro),
            "wer_drug_names_macro": safe_float(wer_drugs_macro),
        },
        "fallback": {
            "fallback_count": fb_count,
            "fallback_rate": safe_float(fb_count / n if n else 0.0),
            "actual_mode_distribution": mode_dist,
            "fallback_reason_breakdown": fb_reasons,
            "model_distribution": model_dist,
            "error_count": sum(1 for r in results if r.error),
        },
        "latency_ms": {
            "mean": safe_float(sum(latencies) / len(latencies) if latencies else 0.0, 2),
            "p50": safe_float(percentile(latencies, 50), 2),
            "p95": safe_float(percentile(latencies, 95), 2),
            "max": safe_float(max(latencies) if latencies else 0.0, 2),
        },
        "error_taxonomy": {
            "missed_medications": med_detection["missing_medications"],
            "missed_medications_in_succeeded_samples": ok_missed_meds,
            "gt_medications_in_failed_samples": failed_gt_meds,
            "hallucinated_extra_medications": med_detection["extra_medications"],
            "normalized_field_mismatches": field_error_counts,
            "ocr_runtime_errors": sum(1 for r in results if r.error),
        },
        "entity_resolution_and_lasa": {
            "evaluated_items": er_total,
            "matched": sum(r.er_matched for r in results),
            "ambiguous": sum(r.er_ambiguous for r in results),
            "unresolved": sum(r.er_unresolved for r in results),
            "lasa_warnings": sum(r.lasa_warnings for r in results),
        },
    }
    if failed_results and ok_results:
        payload["succeeded_only"] = {
            "sample_count": len(ok_results),
            "medication_detection": ok_med_detection,
            "five_field_exact_match": ok_five_field,
        }
    return payload


def _md_escape(text: str, max_len: int = 48) -> str:
    s = (text or "").replace("|", "\\|").replace("\n", " ").strip()
    if len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s or "*(trống)*"


def build_error_analysis_markdown(summary: Dict[str, Any], results: Sequence[SampleEvalResult]) -> str:
    md = summary["medication_detection"]
    ff = summary["five_field_exact_match"]
    ter = summary["text_error_rates"]
    fb = summary["fallback"]
    lat = summary["latency_ms"]
    tax = summary["error_taxonomy"]
    er = summary["entity_resolution_and_lasa"]

    lines: List[str] = [
        "# Báo cáo Benchmark OCR VAIPE & Phân tích lỗi (Module M2)",
        "",
        f"- **Tổng số đơn thuốc đánh giá:** {summary['total_samples']} "
        f"(thành công: {summary.get('succeeded_samples', summary['total_samples'])}, "
        f"lỗi runtime/API: {summary.get('failed_samples', 0)})",
        f"- **Phát hiện dòng thuốc (Precision / Recall / F1):** "
        f"{(md['precision'] or 0)*100:.2f}% / {(md['recall'] or 0)*100:.2f}% / {(md['f1'] or 0)*100:.2f}% "
        f"({md['aligned_medications']}/{md['total_gt_medications']} thuốc GT, {md['total_pred_medications']} thuốc dự đoán)",
        f"- **Exact Match cả 5 trường (Strict / Normalized):** "
        f"{(ff['all_5_fields_strict'] or 0)*100:.2f}% / {(ff['all_5_fields_normalized'] or 0)*100:.2f}%",
        f"- **CER trên mẫu thành công (Micro / Macro / Tên thuốc):** "
        f"{(ter['cer_micro'] or 0)*100:.2f}% / {(ter['cer_macro'] or 0)*100:.2f}% / {(ter['cer_drug_names_macro'] or 0)*100:.2f}%",
        f"- **WER trên mẫu thành công (Micro / Macro / Tên thuốc):** "
        f"{(ter['wer_micro'] or 0)*100:.2f}% / {(ter['wer_macro'] or 0)*100:.2f}% / {(ter['wer_drug_names_macro'] or 0)*100:.2f}%",
        f"- **Tỷ lệ Fallback:** {(fb['fallback_rate'] or 0)*100:.2f}% ({fb['fallback_count']}/{summary['total_samples']})",
        f"- **Độ trễ trên mẫu thành công (Mean / P50 / P95 / Max):** "
        f"{lat['mean']:.2f} ms / {lat['p50']:.2f} ms / {lat['p95']:.2f} ms / {lat['max']:.2f} ms",
    ]
    if "succeeded_only" in summary:
        so = summary["succeeded_only"]
        smd = so["medication_detection"]
        sff = so["five_field_exact_match"]
        lines.append(
            f"- **Chỉ tính {so['sample_count']} mẫu OCR thành công (loại lỗi API 429/503):** "
            f"Recall={((smd['recall'] or 0)*100):.2f}% ({smd['aligned_medications']}/{smd['total_gt_medications']}), "
            f"All-5 Strict={((sff['all_5_fields_strict'] or 0)*100):.2f}%, "
            f"All-5 Normalized={((sff['all_5_fields_normalized'] or 0)*100):.2f}%"
        )
    if er["evaluated_items"] > 0:
        lines.append(
            f"- **Entity Resolution & LASA Audit:** {er['evaluated_items']} thuốc "
            f"(MATCHED={er['matched']}, AMBIGUOUS={er['ambiguous']}, "
            f"UNRESOLVED={er['unresolved']}, LASA_WARN={er['lasa_warnings']})"
        )

    lines.extend([
        "",
        "## 1. Exact Match theo từng trường (5 trường)",
        "",
        "| Trường | Exact Match (Strict) | Exact Match (Normalized) | Số lỗi (Normalized) |",
        "| :--- | ---: | ---: | ---: |",
    ])
    for fname in FIVE_FIELDS:
        s_pct = (ff["strict"].get(fname) or 0.0) * 100.0
        n_pct = (ff["normalized"].get(fname) or 0.0) * 100.0
        err_cnt = tax["normalized_field_mismatches"].get(fname, 0)
        lines.append(f"| `{fname}` | {s_pct:.2f}% | {n_pct:.2f}% | {err_cnt} |")

    lines.extend([
        "",
        "## 2. Phân loại lỗi tổng hợp (Error Taxonomy)",
        "",
        "| Loại lỗi | Số lượng | Ghi chú |",
        "| :--- | ---: | :--- |",
        f"| Bỏ sót dòng thuốc (Missed GT - mẫu OCR thành công) | {tax.get('missed_medications_in_succeeded_samples', tax['missed_medications'])} | Có trong GT nhưng OCR/Parser không trích xuất được |",
        f"| Thuốc thuộc mẫu lỗi Runtime/API (429/503/Engine) | {tax.get('gt_medications_in_failed_samples', 0)} | Không đánh giá được do request OCR thất bại |",
        f"| Dư dòng thuốc (Extra Pred) | {tax['hallucinated_extra_medications']} | Parser tách nhầm dòng ghi chú/header thành thuốc |",
        f"| Sai `drug_name` (Normalized) | {tax['normalized_field_mismatches'].get('drug_name', 0)} | Mất dấu/nhầm ký tự OCR hoặc tách sai tên thuốc |",
        f"| Sai `strength` (Normalized) | {tax['normalized_field_mismatches'].get('strength', 0)} | Thiếu hoặc nhầm hàm lượng (`mg`/`g`/`mcg`) |",
        f"| Sai `quantity` (Normalized) | {tax['normalized_field_mismatches'].get('quantity', 0)} | Nhầm số lượng phát thuốc với liều uống |",
        f"| Sai `unit` (Normalized) | {tax['normalized_field_mismatches'].get('unit', 0)} | Mất dấu tiếng Việt (`Viên`/`Viēn`) hoặc không nhận diện đơn vị |",
        f"| Sai `instructions` (Normalized) | {tax['normalized_field_mismatches'].get('instructions', 0)} | Sai/thiếu lịch uống (`Sáng`/`Chiều`/`Tối`) |",
        f"| Lỗi thực thi OCR (Runtime Error) | {tax['ocr_runtime_errors']} | Lỗi đọc ảnh, engine hoặc API |",
        "",
        "## 3. Top 10 mẫu có CER cao nhất",
        "",
        "| Sample ID | GT Meds | Pred Meds | All-5 Norm | CER | WER | Mode | Fallback |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
    ])
    ok_for_cer = [r for r in results if r.actual_mode != "failed"]
    cer_source = ok_for_cer if ok_for_cer else list(results)
    top_cer = sorted(cer_source, key=lambda r: (r.cer_full, -r.all5_exact_norm), reverse=True)[:10]
    for r in top_cer:
        fb_label = r.fallback_reason or ("yes" if r.fallback_triggered else "-")
        lines.append(
            f"| `{r.sample_id}` | {r.gt_med_count} | {r.pred_med_count} | "
            f"{r.all5_exact_norm}/{r.gt_med_count} | {r.cer_full*100:.2f}% | "
            f"{r.wer_full*100:.2f}% | {r.actual_mode} | {_md_escape(fb_label, 28)} |"
        )

    all_mismatches: List[FieldMismatchExample] = []
    for r in results:
        all_mismatches.extend(r.mismatch_examples)

    lines.extend([
        "",
        "## 4. Ví dụ sai lệch cụ thể theo trường (Normalized Mismatches)",
        "",
    ])
    if not all_mismatches:
        lines.append("Không ghi nhận sai lệch nào trên các dòng thuốc đã căn chỉnh (aligned).")
    else:
        lines.extend([
            "| Sample ID | Trường | Tên thuốc (GT) | Giá trị GT | Giá trị dự đoán |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ])
        for ex in all_mismatches[:25]:
            lines.append(
                f"| `{ex.sample_id}` | `{ex.field_name}` | {_md_escape(ex.gt_drug_name, 30)} | "
                f"{_md_escape(ex.gt_value, 36)} | {_md_escape(ex.pred_value, 36)} |"
            )
    lines.append("")
    return "\n".join(lines)


def export_benchmark_reports(
    summary: Dict[str, Any],
    results: Sequence[SampleEvalResult],
    output_dir: Path,
) -> Dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)

    summary_path = output_dir / "summary.json"
    summary_path.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )

    md_path = output_dir / "error_analysis.md"
    md_path.write_text(build_error_analysis_markdown(summary, results), encoding="utf-8")

    csv_path = output_dir / "per_sample_report.csv"
    fieldnames = [
        "sample_id",
        "gt_med_count",
        "pred_med_count",
        "aligned_med_count",
        "all5_exact_strict",
        "all5_exact_norm",
        "cer_full",
        "wer_full",
        "cer_drug_names",
        "wer_drug_names",
        "actual_mode",
        "fallback_triggered",
        "fallback_reason",
        "latency_ms",
        "avg_confidence",
        "er_matched",
        "er_ambiguous",
        "er_unresolved",
        "lasa_warnings",
        "error",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            writer.writerow({
                "sample_id": r.sample_id,
                "gt_med_count": r.gt_med_count,
                "pred_med_count": r.pred_med_count,
                "aligned_med_count": r.aligned_med_count,
                "all5_exact_strict": r.all5_exact_strict,
                "all5_exact_norm": r.all5_exact_norm,
                "cer_full": round(r.cer_full, 4),
                "wer_full": round(r.wer_full, 4),
                "cer_drug_names": round(r.cer_drug_names, 4),
                "wer_drug_names": round(r.wer_drug_names, 4),
                "actual_mode": r.actual_mode,
                "fallback_triggered": r.fallback_triggered,
                "fallback_reason": r.fallback_reason or "",
                "latency_ms": round(r.latency_ms, 2),
                "avg_confidence": round(r.avg_confidence, 4),
                "er_matched": r.er_matched,
                "er_ambiguous": r.er_ambiguous,
                "er_unresolved": r.er_unresolved,
                "lasa_warnings": r.lasa_warnings,
                "error": r.error or "",
            })

    return {
        "summary_json": str(summary_path),
        "error_analysis_md": str(md_path),
        "per_sample_csv": str(csv_path),
    }


def save_predictions_json(predictions: Sequence[OcrPredictionRecord], out_path: Path) -> str:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = [asdict(p) for p in predictions]
    out_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )
    return str(out_path)


def load_offline_predictions(path: Path) -> Dict[str, OcrPredictionRecord]:
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else raw.get("predictions", [])
    records: Dict[str, OcrPredictionRecord] = {}
    for entry in items:
        sid = str(entry["sample_id"])
        meds = [
            MedicationFields(
                drug_name=str(m.get("drug_name", "")),
                strength=str(m.get("strength", "")),
                quantity=m.get("quantity"),
                unit=str(m.get("unit", "")),
                instructions=str(m.get("instructions", "")),
                confidence=float(m.get("confidence", 1.0)),
            )
            for m in entry.get("medications", [])
        ]
        records[sid] = OcrPredictionRecord(
            sample_id=sid,
            raw_text=str(entry.get("raw_text", "")),
            medications=meds,
            requested_mode=str(entry.get("requested_mode", "printed")),
            actual_mode=str(entry.get("actual_mode", "printed")),
            fallback_triggered=bool(entry.get("fallback_triggered", False)),
            fallback_reason=entry.get("fallback_reason"),
            latency_ms=float(entry.get("latency_ms", 0.0)),
            avg_confidence=float(entry.get("avg_confidence", 1.0)),
            error=entry.get("error"),
            model_name=entry.get("model_name"),
            attempts=int(entry.get("attempts", 1)),
        )
    return records


def discover_vaipe_pairs(
    data_dir: Optional[Path],
    images_dir: Optional[Path],
    labels_dir: Optional[Path],
    limit: Optional[int] = None,
) -> List[Tuple[Path, Optional[Path]]]:
    lbl_root = labels_dir or data_dir
    img_root = images_dir or data_dir
    if lbl_root is None or not lbl_root.exists():
        raise FileNotFoundError(f"Labels directory not found: {lbl_root}")

    pairs: List[Tuple[Path, Optional[Path]]] = []
    for jf in sorted(lbl_root.glob("*.json")):
        matched_img: Optional[Path] = None
        if img_root and img_root.exists():
            for ext in IMAGE_EXTENSIONS:
                cand = img_root / f"{jf.stem}{ext}"
                if cand.exists():
                    matched_img = cand
                    break
        pairs.append((jf, matched_img))
        if limit is not None and len(pairs) >= limit:
            break
    return pairs


def print_console_summary(summary: Dict[str, Any]) -> None:
    ff = summary["five_field_exact_match"]
    ter = summary["text_error_rates"]
    fb = summary["fallback"]
    lat = summary["latency_ms"]
    md = summary["medication_detection"]
    er = summary["entity_resolution_and_lasa"]

    print("\n================ VAIPE OCR BENCHMARK SUMMARY ================")
    print(
        f"Total samples        : {summary['total_samples']} "
        f"(succeeded={summary.get('succeeded_samples', summary['total_samples'])}, "
        f"failed={summary.get('failed_samples', 0)})"
    )
    print(f"Medication P / R / F1: {md['precision']:.4f} / {md['recall']:.4f} / {md['f1']:.4f}")
    print(
        f"All-5 Exact (Strict) : {(ff['all_5_fields_strict'] or 0)*100:.2f}% | "
        f"Normalized: {(ff['all_5_fields_normalized'] or 0)*100:.2f}%"
    )
    if "succeeded_only" in summary:
        so = summary["succeeded_only"]
        smd = so["medication_detection"]
        sff = so["five_field_exact_match"]
        print(
            f"Succeeded-only ({so['sample_count']:>3d}) : "
            f"Recall={smd['recall']:.4f} | "
            f"All-5 Strict={(sff['all_5_fields_strict'] or 0)*100:.2f}% | "
            f"Normalized={(sff['all_5_fields_normalized'] or 0)*100:.2f}%"
        )
    print("Per-field Exact Match (Strict / Normalized):")
    for fname in FIVE_FIELDS:
        s_v = (ff["strict"].get(fname) or 0.0) * 100
        n_v = (ff["normalized"].get(fname) or 0.0) * 100
        print(f"  - {fname:<14s}: {s_v:6.2f}% / {n_v:6.2f}%")
    print(f"CER (Micro / Macro)  : {(ter['cer_micro'] or 0)*100:.2f}% / {(ter['cer_macro'] or 0)*100:.2f}%")
    print(f"WER (Micro / Macro)  : {(ter['wer_micro'] or 0)*100:.2f}% / {(ter['wer_macro'] or 0)*100:.2f}%")
    print(
        f"Fallback Rate        : {(fb['fallback_rate'] or 0)*100:.2f}% "
        f"({fb['fallback_count']}/{summary['total_samples']}) | Modes: {fb['actual_mode_distribution']}"
    )
    print(f"Latency (Mean/P50/95): {lat['mean']:.1f} ms / {lat['p50']:.1f} ms / {lat['p95']:.1f} ms")
    if er["evaluated_items"] > 0:
        print(
            f"Entity Resolution    : {er['evaluated_items']} items "
            f"(MATCHED={er['matched']}, AMBIGUOUS={er['ambiguous']}, "
            f"UNRESOLVED={er['unresolved']}, LASA_WARN={er['lasa_warnings']})"
        )
    print("=============================================================\n")


def load_threshold_config(path: Optional[Path]) -> Dict[str, Any]:
    """Load nested (`config/ocr_lasa_thresholds.json`) or flat threshold JSON."""
    if path is None:
        return {}
    if not path.exists():
        raise FileNotFoundError(f"Threshold config file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run VitaP M2 OCR Benchmark Pipeline on VAIPE prescription test set (feat/m2-integration)."
    )
    parser.add_argument("--data-dir", type=Path, default=None, help="Directory with VAIPE .json and .png pairs.")
    parser.add_argument("--images-dir", type=Path, default=None, help="Separate VAIPE images directory.")
    parser.add_argument("--labels-dir", type=Path, default=None, help="Separate VAIPE JSON labels directory.")
    parser.add_argument("--mode", choices=["printed", "vlm", "mock"], default="printed", help="OCR execution mode.")
    parser.add_argument("--no-fallback", action="store_true", help="Disable Gemini VLM fallback when --mode printed.")
    parser.add_argument("--min-confidence", type=float, default=None, help="Min avg confidence before VLM fallback.")
    parser.add_argument("--config", type=Path, default=None, help="Optional threshold JSON config (e.g. config/ocr_lasa_thresholds.json).")
    parser.add_argument("--max-retries", type=int, default=2, help="Max retries on transient VLM/OCR errors (429/503).")
    parser.add_argument("--catalog", type=Path, default=None, help="Optional drug catalog JSON for ER + LASA audit.")
    parser.add_argument("--predictions-json", type=Path, default=None, help="Evaluate pre-computed predictions JSON offline.")
    parser.add_argument(
        "--reparse-raw-text",
        action="store_true",
        help="With --predictions-json: re-run current feat/m2-integration parser on saved raw_text.",
    )
    parser.add_argument("--save-predictions", type=Path, default=None, help="Optional path to save OCR predictions JSON.")
    parser.add_argument("--workers", type=int, default=1, help="Parallel worker threads (default: 1).")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of VAIPE samples.")
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/vaipe_benchmark"), help="Output report folder.")
    parser.add_argument(
        "--force-overwrite",
        action="store_true",
        help="Allow overwriting existing valid reports even if 100%% of samples fail.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.data_dir is None and args.labels_dir is None:
        raise SystemExit("Error: provide --data-dir or --labels-dir.")

    cfg = load_threshold_config(args.config)
    fb_cfg = cfg.get("ocr_fallback", {}) if isinstance(cfg.get("ocr_fallback"), dict) else {}
    er_cfg = cfg.get("entity_resolution", {}) if isinstance(cfg.get("entity_resolution"), dict) else cfg
    bm_cfg = cfg.get("benchmark", {}) if isinstance(cfg.get("benchmark"), dict) else {}
    min_confidence = (
        float(args.min_confidence)
        if args.min_confidence is not None
        else float(fb_cfg.get("min_avg_ocr_confidence", 0.65))
    )
    alignment_min_score = float(bm_cfg.get("alignment_min_score", 0.35))

    catalog_audit: Optional[LightweightCatalogAudit] = None
    if args.catalog is not None:
        t0 = time.perf_counter()
        raw_cat = json.loads(args.catalog.read_text(encoding="utf-8"))
        rows = raw_cat if isinstance(raw_cat, list) else raw_cat.get("drugs", [])
        catalog_audit = LightweightCatalogAudit(
            rows,
            match_threshold=float(er_cfg.get("match_threshold", 0.85)),
            ambiguous_threshold=float(er_cfg.get("ambiguous_threshold", 0.60)),
            min_top2_margin=float(er_cfg.get("min_top2_margin", 0.05)),
            override_first_char_threshold=float(er_cfg.get("override_first_char_threshold", 0.99)),
            strength_match_bonus=float(er_cfg.get("strength_match_bonus", 0.03)),
            strength_mismatch_penalty=float(er_cfg.get("strength_mismatch_penalty", 0.12)),
        )
        print(f"Indexed {len(catalog_audit.drugs):,} catalog drugs from {args.catalog} in {time.perf_counter() - t0:.2f}s")

    offline_preds = load_offline_predictions(args.predictions_json) if args.predictions_json else None
    if args.reparse_raw_text:
        if offline_preds is None:
            raise SystemExit("Error: --reparse-raw-text requires --predictions-json.")
        offline_preds = {sid: reparse_prediction_from_raw_text(p) for sid, p in offline_preds.items()}

    pairs = discover_vaipe_pairs(args.data_dir, args.images_dir, args.labels_dir, limit=args.limit)
    if not pairs:
        raise SystemExit("No VAIPE JSON label files found.")

    total = len(pairs)
    t_start = time.perf_counter()

    def _process_one(pair: Tuple[Path, Optional[Path]]) -> Tuple[OcrPredictionRecord, SampleEvalResult]:
        json_path, image_path = pair
        gt = parse_vaipe_ground_truth(json_path, image_path=image_path)
        if offline_preds is not None:
            pred = offline_preds.get(
                gt.sample_id,
                OcrPredictionRecord(
                    sample_id=gt.sample_id,
                    raw_text="",
                    medications=[],
                    requested_mode=args.mode,
                    actual_mode="failed",
                    error="missing_in_predictions_json",
                ),
            )
        elif image_path is None:
            pred = OcrPredictionRecord(
                sample_id=gt.sample_id,
                raw_text="",
                medications=[],
                requested_mode=args.mode,
                actual_mode="failed",
                error="image_file_not_found",
            )
        else:
            pred = run_ocr_on_image(
                image_path=image_path,
                sample_id=gt.sample_id,
                requested_mode="printed" if args.mode == "mock" else args.mode,
                use_mock=(args.mode == "mock"),
                allow_fallback=(not args.no_fallback),
                min_avg_confidence=min_confidence,
                max_retries=args.max_retries,
            )
        return pred, evaluate_sample(
            gt,
            pred,
            catalog_audit=catalog_audit,
            alignment_min_score=alignment_min_score,
        )

    sample_results: List[SampleEvalResult] = []
    collected_preds: List[OcrPredictionRecord] = []

    if args.workers > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for done_idx, (pred, res) in enumerate(pool.map(_process_one, pairs), start=1):
                collected_preds.append(pred)
                sample_results.append(res)
                if done_idx % 10 == 0 or done_idx == total:
                    elapsed = time.perf_counter() - t_start
                    eta = (total - done_idx) / max(done_idx / max(elapsed, 1e-6), 1e-6)
                    print(f"[{done_idx}/{total}] elapsed={elapsed:.1f}s | eta={eta:.1f}s")
    else:
        for done_idx, pair in enumerate(pairs, start=1):
            pred, res = _process_one(pair)
            collected_preds.append(pred)
            sample_results.append(res)
            if total >= 20 and (done_idx % 10 == 0 or done_idx == total):
                elapsed = time.perf_counter() - t_start
                eta = (total - done_idx) / max(done_idx / max(elapsed, 1e-6), 1e-6)
                print(f"[{done_idx}/{total}] elapsed={elapsed:.1f}s | eta={eta:.1f}s")

    summary = aggregate_benchmark_results(sample_results)
    all_failed = bool(sample_results) and all(r.actual_mode == "failed" for r in sample_results)
    existing_preds_path = args.output_dir / "ocr_predictions.json"
    has_existing_valid_preds = False
    if existing_preds_path.exists():
        try:
            prev_recs = load_offline_predictions(existing_preds_path)
            has_existing_valid_preds = any(p.actual_mode != "failed" for p in prev_recs.values())
        except Exception:
            has_existing_valid_preds = False

    target_output_dir = args.output_dir
    if all_failed and has_existing_valid_preds and not args.force_overwrite:
        target_output_dir = args.output_dir / "failed_last_run"
        first_err = next((r.error for r in sample_results if r.error), "unknown_error")
        print(
            f"\n[WARNING] All {len(sample_results)} samples failed ({first_err}). "
            f"Preserving existing valid artifacts in {args.output_dir} and writing failed run to {target_output_dir} "
            f"(pass --force-overwrite to override)."
        )

    exported = export_benchmark_reports(summary, sample_results, target_output_dir)
    if offline_preds is None or args.save_predictions is not None or args.reparse_raw_text:
        pred_out = args.save_predictions or (target_output_dir / "ocr_predictions.json")
        if not (all_failed and pred_out == existing_preds_path and has_existing_valid_preds and not args.force_overwrite):
            exported["predictions_json"] = save_predictions_json(collected_preds, pred_out)

    print_console_summary(summary)
    print("Exported reports:")
    for k, v in exported.items():
        print(f"  - {k}: {v}")
    return 2 if all_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())