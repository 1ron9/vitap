"""VAIPE OCR Benchmark Pipeline for VitaP Module M2.

Measures:
  1. 5-Field Exact Match (strict & normalized):
     - drug_name
     - strength
     - quantity
     - unit
     - instructions
     + full 5-field medication exact match, precision/recall/F1 on medication count
  2. CER (Character Error Rate) & WER (Word Error Rate):
     - Full prescription text (raw_text)
     - Drug names & usage instructions
  3. Fallback Rate & Breakdown:
     - printed (PaddleOCR) vs vlm_fallback (Gemini) vs vlm_direct vs mock vs failed
     - Fallback trigger reason taxonomy + p50/p95 latency
  4. Optional End-to-End Entity Resolution & LASA Audit (when drug catalog is provided)

Drop-in module: backend/app/services/ocr/vaipe_benchmark.py
"""

from __future__ import annotations

import csv
import json
import math
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

try:
    from backend.app.modules.medication.entity_resolver import (
        DrugCandidateRecord,
        DrugCatalogIndex,
        DrugEntityResolver,
    )
    from backend.app.services.fuzzy_matcher import (
        clean_drug_name,
        compare_strengths,
        normalize_drug_core_name,
        parse_strength_values,
        strip_strength_from_name,
        strip_vietnamese_diacritics,
    )
    from backend.app.services.ocr.threshold_config import (
        BenchmarkConfig,
        M2ThresholdSettings,
    )
except ImportError:  # pragma: no cover
    from app.modules.medication.entity_resolver import (  # type: ignore
        DrugCandidateRecord,
        DrugCatalogIndex,
        DrugEntityResolver,
    )
    from app.services.fuzzy_matcher import (  # type: ignore
        clean_drug_name,
        compare_strengths,
        normalize_drug_core_name,
        parse_strength_values,
        strip_strength_from_name,
        strip_vietnamese_diacritics,
    )
    from app.services.ocr.threshold_config import (  # type: ignore
        BenchmarkConfig,
        M2ThresholdSettings,
    )


FIVE_FIELDS: Tuple[str, ...] = (
    "drug_name",
    "strength",
    "quantity",
    "unit",
    "instructions",
)

LEADING_INDEX_RE = re.compile(r"^\s*\d+\s*[\)\.\-:]\s*")
QTY_SL_RE = re.compile(
    r"(?:sl\s*[:\.]?\s*)?(?P<qty>\d+)\s*(?P<unit>[^\d\s]+(?:\s+[^\d\s]+)?)?",
    flags=re.IGNORECASE,
)
STRENGTH_EXTRACT_RE = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:mg|mcg|ug|µg|g|gr|ml|l|iu|ui|%)(?:\s*[\+,/]\s*\d+(?:[.,]\d+)?\s*(?:mg|mcg|ug|µg|g|gr|ml|l|iu|ui|%))*",
    flags=re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# 1. Data structures for VAIPE ground truth & normalized predictions
# ---------------------------------------------------------------------------


@dataclass
class MedicationFields:
    """Canonical 5-field representation matching `MedicationItem` in schemas.py."""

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
    """Parsed ground-truth prescription from a VAIPE JSON annotation file."""

    sample_id: str
    image_path: Optional[str]
    json_path: str
    diagnosis: str
    date: str
    raw_text: str
    medications: List[MedicationFields] = field(default_factory=list)


@dataclass
class OcrPredictionRecord:
    """Normalized prediction output from VitaP OCR pipeline (or offline JSON)."""

    sample_id: str
    raw_text: str
    medications: List[MedicationFields]
    requested_mode: str = "printed"
    actual_mode: str = "printed"  # printed | vlm | mock | failed
    fallback_triggered: bool = False
    fallback_reason: Optional[str] = None
    latency_ms: float = 0.0
    avg_confidence: float = 1.0
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# 2. VAIPE JSON Ground-Truth Parser
# ---------------------------------------------------------------------------


def _box_center_y(box: Sequence[float]) -> float:
    return (float(box[1]) + float(box[3])) / 2.0


def _box_height(box: Sequence[float]) -> float:
    return max(1.0, float(box[3]) - float(box[1]))


def _sort_boxes_reading_order(boxes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sort bounding boxes top-to-bottom into horizontal lines, then left-to-right by x1.

    Avoids fixed `round(y1 / 20)` bucket-boundary tearing when two boxes on the same printed
    line differ by a few pixels (e.g. y1=867 vs y1=870).
    """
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
    """Split VAIPE `drugname` label into (drug_name, strength).

    Examples:
      '1) RENAPRIL 5MG 5mg' -> ('RENAPRIL', '5mg')
      '2) NOVOXIM-500 0,5g' -> ('NOVOXIM-500', '0,5g')
      '3) HOẠT HUYẾT DƯỠNG NÃO 150mg+20mg' -> ('HOẠT HUYẾT DƯỠNG NÃO', '150mg+20mg')
    """
    cleaned = LEADING_INDEX_RE.sub("", raw_text.strip())
    strength_matches = STRENGTH_EXTRACT_RE.findall(cleaned)
    strength_str = ""
    if strength_matches:
        # Deduplicate repeated strengths like '5MG 5mg'
        seen_canon: List[Tuple[float, str]] = []
        chosen: List[str] = []
        for sm in strength_matches:
            canon = parse_strength_values(sm)
            if canon and canon not in [seen_canon]:
                # Compare canonical lists to skip exact repeats
                if not any(canon == parse_strength_values(prev) for prev in chosen):
                    chosen.append(sm.strip())
        strength_str = ", ".join(chosen) if chosen else strength_matches[0].strip()

    name_without_strength = strip_strength_from_name(cleaned)
    # Preserve hyphenated product codes like 'NOVOXIM-500' when '500' has no unit
    name_preserved = STRENGTH_EXTRACT_RE.sub(" ", cleaned)
    name_preserved = re.sub(r"\(\s+", "(", name_preserved)
    name_preserved = re.sub(r"\s+\)", ")", name_preserved)
    name_preserved = re.sub(r"\(\s*\)", "", name_preserved)
    name_preserved = re.sub(r"\s+", " ", name_preserved).strip(" ,;:+/-")
    drug_name = name_preserved or name_without_strength or cleaned
    return drug_name, strength_str


def _parse_vaipe_quantity_and_unit(raw_text: str) -> Tuple[Optional[int], str]:
    """Parse VAIPE `quantity` label such as 'SL: 28 Viên' -> (28, 'Viên')."""
    if not raw_text:
        return None, ""
    m = QTY_SL_RE.search(raw_text.strip())
    if not m:
        return None, ""
    qty = int(m.group("qty"))
    unit = (m.group("unit") or "").strip()
    return qty, unit


def parse_vaipe_ground_truth(
    json_path: str | Path,
    image_path: Optional[str | Path] = None,
) -> VaipePrescriptionGT:
    """Parse a VAIPE prescription annotation JSON into structured 5-field ground truth.

    Handles real VAIPE spatial layout quirks:
      - `drugname` boxes define medication rows ordered top-to-bottom.
      - `quantity` boxes are aligned to the nearest `drugname` row by Y-center.
      - `usage` boxes belonging to a drug sit vertically between that drug's Y-top
        and the next drug's Y-top, and are sorted left-to-right by X1 (`box[0]`)
        so multi-part schedules (e.g. 'Sáng 2 Viên' + 'Tối 2 Viên') keep reading order.
    """
    jp = Path(json_path)
    items: List[Dict[str, Any]] = json.loads(jp.read_text(encoding="utf-8"))

    # Sort all boxes in natural reading order (row-ish top-to-bottom, then left-to-right)
    sorted_all = sorted(items, key=lambda it: (it["box"][1], it["box"][0]))
    raw_text = "\n".join(str(it.get("text", "")).strip() for it in sorted_all if it.get("text"))

    diagnose_parts = [
        str(it["text"]).strip()
        for it in sorted_all
        if it.get("label") == "diagnose" and it.get("text")
    ]
    date_parts = [
        str(it["text"]).strip()
        for it in sorted_all
        if it.get("label") == "date" and it.get("text")
    ]

    drug_boxes = sorted(
        [it for it in items if it.get("label") == "drugname"],
        key=lambda it: it["box"][1],
    )
    qty_boxes = [it for it in items if it.get("label") == "quantity"]
    usage_boxes = [it for it in items if it.get("label") == "usage"]

    # Match each quantity box to the drug row band [row_top, next_row_top).
    # In VAIPE prescriptions, `quantity` sits either on the right of the `drugname` line
    # or on the line immediately below `drugname` (left-aligned next to `usage`).
    qty_by_drug_idx: Dict[int, Dict[str, Any]] = {}
    for qb in qty_boxes:
        if not drug_boxes:
            break
        qcy = _box_center_y(qb["box"])
        best_idx: Optional[int] = None
        for i, db in enumerate(drug_boxes):
            row_top = float(db["box"][1]) - 12.0
            next_row_top = (
                float(drug_boxes[i + 1]["box"][1]) - 12.0
                if i + 1 < len(drug_boxes)
                else float("inf")
            )
            if row_top <= qcy < next_row_top:
                best_idx = i
                break
        if best_idx is None:
            best_idx = min(
                range(len(drug_boxes)),
                key=lambda i: abs(_box_center_y(drug_boxes[i]["box"]) - qcy),
            )
        if best_idx not in qty_by_drug_idx or abs(
            _box_center_y(drug_boxes[best_idx]["box"]) - qcy
        ) < abs(
            _box_center_y(drug_boxes[best_idx]["box"])
            - _box_center_y(qty_by_drug_idx[best_idx]["box"])
        ):
            qty_by_drug_idx[best_idx] = qb

    # Match each usage box to the drug row directly above it
    usage_by_drug_idx: Dict[int, List[Dict[str, Any]]] = {i: [] for i in range(len(drug_boxes))}
    for ub in usage_boxes:
        ucy = _box_center_y(ub["box"])
        assigned_idx: Optional[int] = None
        for i, db in enumerate(drug_boxes):
            row_top = float(db["box"][1]) - 5.0
            next_row_top = (
                float(drug_boxes[i + 1]["box"][1]) - 5.0
                if i + 1 < len(drug_boxes)
                else float("inf")
            )
            if row_top <= ucy < next_row_top:
                assigned_idx = i
                break
        if assigned_idx is not None:
            usage_by_drug_idx[assigned_idx].append(ub)

    medications: List[MedicationFields] = []
    for idx, db in enumerate(drug_boxes):
        raw_drug_text = str(db.get("text", "")).strip()
        drug_name, strength = _split_vaipe_drugname_and_strength(raw_drug_text)

        qb = qty_by_drug_idx.get(idx)
        qty, unit = _parse_vaipe_quantity_and_unit(str(qb["text"]) if qb else "")

        # Sort usage fragments into horizontal lines and left-to-right by x1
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
        sample_id=jp.stem,
        image_path=str(image_path) if image_path else None,
        json_path=str(jp),
        diagnosis=" ".join(diagnose_parts),
        date=" ".join(date_parts),
        raw_text=raw_text,
        medications=medications,
    )


# ---------------------------------------------------------------------------
# 3. CER / WER Metrics (Levenshtein edit distance)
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


def _normalize_text_for_error_rate(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def compute_cer(reference: str, hypothesis: str) -> Tuple[float, int, int]:
    """Compute Character Error Rate = edit_distance(ref_chars, hyp_chars) / len(ref_chars)."""
    ref = _normalize_text_for_error_rate(reference)
    hyp = _normalize_text_for_error_rate(hypothesis)
    if not ref:
        return (0.0 if not hyp else 1.0), len(hyp), 0
    edits = _levenshtein_seq(list(ref), list(hyp))
    return edits / len(ref), edits, len(ref)


def compute_wer(reference: str, hypothesis: str) -> Tuple[float, int, int]:
    """Compute Word Error Rate = edit_distance(ref_words, hyp_words) / len(ref_words)."""
    ref_words = _normalize_text_for_error_rate(reference).split()
    hyp_words = _normalize_text_for_error_rate(hypothesis).split()
    if not ref_words:
        return (0.0 if not hyp_words else 1.0), len(hyp_words), 0
    edits = _levenshtein_seq(ref_words, hyp_words)
    return edits / len(ref_words), edits, len(ref_words)


# ---------------------------------------------------------------------------
# 4. 5-Field Exact Match & Medication Alignment
# ---------------------------------------------------------------------------


def _norm_field_text(text: str, strip_diacritics: bool = False) -> str:
    s = (text or "").strip()
    if strip_diacritics:
        s = strip_vietnamese_diacritics(s)
    s = s.lower()
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _field_exact_match(
    field_name: str,
    gt_val: Any,
    pred_val: Any,
    cfg: BenchmarkConfig,
    strict: bool = False,
) -> bool:
    if field_name == "quantity":
        if gt_val is None and pred_val is None:
            return True
        if gt_val is None or pred_val is None:
            return False
        try:
            return abs(int(gt_val) - int(pred_val)) <= (0 if strict else cfg.quantity_tolerance)
        except (TypeError, ValueError):
            return False

    gt_s = str(gt_val or "").strip()
    pred_s = str(pred_val or "").strip()

    if field_name == "strength":
        if not gt_s and not pred_s:
            return True
        if strict:
            return _norm_field_text(gt_s) == _norm_field_text(pred_s)
        if cfg.normalize_strength_units:
            cmp_res = compare_strengths(pred_s, gt_s)
            if cmp_res != "UNKNOWN":
                return cmp_res == "MATCH"
        return _norm_field_text(gt_s) == _norm_field_text(pred_s)

    if strict:
        return _norm_field_text(gt_s, strip_diacritics=False) == _norm_field_text(
            pred_s, strip_diacritics=False
        )

    if field_name == "drug_name":
        g_norm = _norm_field_text(gt_s, strip_diacritics=cfg.normalize_diacritics_for_relaxed)
        p_norm = _norm_field_text(pred_s, strip_diacritics=cfg.normalize_diacritics_for_relaxed)
        if g_norm == p_norm:
            return True
        g_core = normalize_drug_core_name(gt_s)
        p_core = normalize_drug_core_name(pred_s)
        if g_core == p_core:
            return True
        # Relaxed mode treats missing space before a trailing strength/code digit ('KAVASDIN5' vs 'KAVASDIN 5') as equivalent
        return re.sub(r"([a-z])(\d)", r"\1 \2", g_core) == re.sub(r"([a-z])(\d)", r"\1 \2", p_core)

    if field_name == "instructions":
        # Normalized mode compares the dosing schedule only. VAIPE labels the administration
        # note ('Ghi chú Uống sau khi ăn:') as `other` for most rows but keeps it inside `usage`
        # for a few ('Uống trước khi ăn: Sáng 1 Viên'), so a leading '<note>:' is ignored on both
        # sides. Strict mode above still requires the full text.
        gt_s = _strip_instruction_note_prefix(gt_s)
        pred_s = _strip_instruction_note_prefix(pred_s)

    return _norm_field_text(
        gt_s, strip_diacritics=cfg.normalize_diacritics_for_relaxed
    ) == _norm_field_text(
        pred_s, strip_diacritics=cfg.normalize_diacritics_for_relaxed
    )


_INSTRUCTION_NOTE_PREFIX_RE = re.compile(r"^\s*[^:\d]{1,48}:\s*(?=\S)")


def _strip_instruction_note_prefix(text: str) -> str:
    """Drop a leading digit-free '<note>:' prefix ('Uống sau khi ăn: Sáng 1 Viên' -> 'Sáng 1 Viên')."""
    return _INSTRUCTION_NOTE_PREFIX_RE.sub("", text or "", count=1)


def align_medications(
    gt_meds: Sequence[MedicationFields],
    pred_meds: Sequence[MedicationFields],
    min_score: float = 0.35,
) -> Tuple[List[Tuple[int, int, float]], List[int], List[int]]:
    """Greedy maximum-similarity bipartite alignment between GT and predicted drugs."""
    scored_pairs: List[Tuple[float, int, int]] = []
    for gi, gm in enumerate(gt_meds):
        g_clean = clean_drug_name(gm.drug_name, strip_diacritics=True)
        for pi, pm in enumerate(pred_meds):
            p_clean = clean_drug_name(pm.drug_name, strip_diacritics=True)
            if not g_clean or not p_clean:
                sim = 0.0
            else:
                edits = _levenshtein_seq(list(g_clean), list(p_clean))
                sim = 1.0 - edits / max(len(g_clean), len(p_clean))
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
# 5. Per-Sample & Aggregate Evaluation
# ---------------------------------------------------------------------------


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


def evaluate_sample(
    gt: VaipePrescriptionGT,
    pred: OcrPredictionRecord,
    settings: M2ThresholdSettings,
    resolver: Optional[DrugEntityResolver] = None,
    catalog: Optional[Union[Sequence[DrugCandidateRecord], DrugCatalogIndex]] = None,
) -> SampleEvalResult:
    cfg = settings.benchmark
    matched, _, _ = align_medications(
        gt.medications, pred.medications, min_score=cfg.alignment_min_score
    )

    strict_hits = {f: 0 for f in FIVE_FIELDS}
    norm_hits = {f: 0 for f in FIVE_FIELDS}
    all5_strict = 0
    all5_norm = 0

    gt_drug_text_parts: List[str] = []
    pred_drug_text_parts: List[str] = []

    for gi, pi, _ in matched:
        gm = gt.medications[gi]
        pm = pred.medications[pi]
        gt_drug_text_parts.append(gm.drug_name)
        pred_drug_text_parts.append(pm.drug_name)

        row_strict_ok = True
        row_norm_ok = True
        for fname in FIVE_FIELDS:
            g_val = getattr(gm, fname)
            p_val = getattr(pm, fname)
            s_ok = _field_exact_match(fname, g_val, p_val, cfg, strict=True)
            n_ok = _field_exact_match(fname, g_val, p_val, cfg, strict=False)
            if s_ok:
                strict_hits[fname] += 1
            else:
                row_strict_ok = False
            if n_ok:
                norm_hits[fname] += 1
            else:
                row_norm_ok = False

        if row_strict_ok:
            all5_strict += 1
        if row_norm_ok:
            all5_norm += 1

    # Include unmatched GT drugs in drug-name CER/WER denominator
    matched_gt_set = {gi for gi, _, _ in matched}
    for gi, gm in enumerate(gt.medications):
        if gi not in matched_gt_set:
            gt_drug_text_parts.append(gm.drug_name)
            pred_drug_text_parts.append("")

    cer_full, cer_edits, cer_chars = compute_cer(gt.raw_text, pred.raw_text)
    wer_full, wer_edits, wer_words = compute_wer(gt.raw_text, pred.raw_text)
    cer_drugs, _, _ = compute_cer(" ".join(gt_drug_text_parts), " ".join(pred_drug_text_parts))
    wer_drugs, _, _ = compute_wer(" ".join(gt_drug_text_parts), " ".join(pred_drug_text_parts))

    lasa_warnings = 0
    er_matched = 0
    er_ambiguous = 0
    er_unresolved = 0
    if resolver is not None and catalog:
        for pm in pred.medications:
            outcome = resolver.resolve(pm.drug_name, pm.strength, catalog)
            if outcome.lasa.is_lasa_risk:
                lasa_warnings += 1
            if outcome.resolution_status == "MATCHED":
                er_matched += 1
            elif outcome.resolution_status == "AMBIGUOUS":
                er_ambiguous += 1
            else:
                er_unresolved += 1

    return SampleEvalResult(
        sample_id=gt.sample_id,
        gt_med_count=len(gt.medications),
        pred_med_count=len(pred.medications),
        aligned_med_count=len(matched),
        field_exact_strict=strict_hits,
        field_exact_norm=norm_hits,
        all5_exact_strict=all5_strict,
        all5_exact_norm=all5_norm,
        cer_full=round(cer_full, 4),
        wer_full=round(wer_full, 4),
        cer_drug_names=round(cer_drugs, 4),
        wer_drug_names=round(wer_drugs, 4),
        cer_edits=cer_edits,
        cer_ref_chars=cer_chars,
        wer_edits=wer_edits,
        wer_ref_words=wer_words,
        requested_mode=pred.requested_mode,
        actual_mode=pred.actual_mode,
        fallback_triggered=pred.fallback_triggered,
        fallback_reason=pred.fallback_reason,
        latency_ms=round(pred.latency_ms, 2),
        avg_confidence=round(pred.avg_confidence, 4),
        lasa_warnings=lasa_warnings,
        er_matched=er_matched,
        er_ambiguous=er_ambiguous,
        er_unresolved=er_unresolved,
        error=pred.error,
    )


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(float(ordered[int(k)]), 2)
    return round(float(ordered[f] * (c - k) + ordered[c] * (k - f)), 2)


def aggregate_benchmark_results(results: Sequence[SampleEvalResult]) -> Dict[str, Any]:
    """Compute corpus-level summary metrics across all evaluated VAIPE prescriptions."""
    n = len(results)
    if n == 0:
        return {"total_samples": 0}

    total_gt_meds = sum(r.gt_med_count for r in results)
    total_pred_meds = sum(r.pred_med_count for r in results)
    total_aligned = sum(r.aligned_med_count for r in results)

    denom_meds = total_gt_meds or 1
    exact_strict_rate = {
        f: round(sum(r.field_exact_strict[f] for r in results) / denom_meds, 4)
        for f in FIVE_FIELDS
    }
    exact_norm_rate = {
        f: round(sum(r.field_exact_norm[f] for r in results) / denom_meds, 4)
        for f in FIVE_FIELDS
    }

    med_precision = total_aligned / total_pred_meds if total_pred_meds else 0.0
    med_recall = total_aligned / total_gt_meds if total_gt_meds else 0.0
    med_f1 = (
        (2 * med_precision * med_recall) / (med_precision + med_recall)
        if (med_precision + med_recall) > 0
        else 0.0
    )

    total_cer_edits = sum(r.cer_edits for r in results)
    total_cer_chars = sum(r.cer_ref_chars for r in results)
    total_wer_edits = sum(r.wer_edits for r in results)
    total_wer_words = sum(r.wer_ref_words for r in results)

    fallback_count = sum(1 for r in results if r.fallback_triggered)
    mode_counts: Dict[str, int] = {}
    fallback_reasons: Dict[str, int] = {}
    for r in results:
        mode_counts[r.actual_mode] = mode_counts.get(r.actual_mode, 0) + 1
        if r.fallback_triggered:
            key = r.fallback_reason or "unknown"
            fallback_reasons[key] = fallback_reasons.get(key, 0) + 1

    latencies = [r.latency_ms for r in results]
    total_er = sum(r.er_matched + r.er_ambiguous + r.er_unresolved for r in results)

    return {
        "total_samples": n,
        "medication_detection": {
            "total_gt_medications": total_gt_meds,
            "total_pred_medications": total_pred_meds,
            "aligned_medications": total_aligned,
            "precision": round(med_precision, 4),
            "recall": round(med_recall, 4),
            "f1": round(med_f1, 4),
        },
        "five_field_exact_match": {
            "strict": exact_strict_rate,
            "normalized": exact_norm_rate,
            "all_5_fields_strict": round(
                sum(r.all5_exact_strict for r in results) / denom_meds, 4
            ),
            "all_5_fields_normalized": round(
                sum(r.all5_exact_norm for r in results) / denom_meds, 4
            ),
        },
        "text_error_rates": {
            "cer_micro": round(total_cer_edits / total_cer_chars, 4) if total_cer_chars else 0.0,
            "cer_macro": round(sum(r.cer_full for r in results) / n, 4),
            "wer_micro": round(total_wer_edits / total_wer_words, 4) if total_wer_words else 0.0,
            "wer_macro": round(sum(r.wer_full for r in results) / n, 4),
            "cer_drug_names_macro": round(sum(r.cer_drug_names for r in results) / n, 4),
            "wer_drug_names_macro": round(sum(r.wer_drug_names for r in results) / n, 4),
        },
        "fallback": {
            "fallback_count": fallback_count,
            "fallback_rate": round(fallback_count / n, 4),
            "actual_mode_distribution": mode_counts,
            "fallback_reason_breakdown": fallback_reasons,
            "error_count": sum(1 for r in results if r.error),
        },
        "latency_ms": {
            "mean": round(sum(latencies) / n, 2),
            "p50": _percentile(latencies, 50),
            "p95": _percentile(latencies, 95),
            "max": round(max(latencies), 2),
        },
        "entity_resolution_and_lasa": {
            "evaluated_items": total_er,
            "matched": sum(r.er_matched for r in results),
            "ambiguous": sum(r.er_ambiguous for r in results),
            "unresolved": sum(r.er_unresolved for r in results),
            "lasa_warnings": sum(r.lasa_warnings for r in results),
        },
    }


# ---------------------------------------------------------------------------
# 6. Pipeline Adapter with Quality-Based Fallback Tracking
# ---------------------------------------------------------------------------


def run_ocr_with_fallback_tracking(
    image_path: str | Path,
    sample_id: str,
    settings: M2ThresholdSettings,
    requested_mode: str = "printed",
    use_mock: bool = False,
    extract_fn: Optional[Callable[..., Any]] = None,
    allow_fallback: bool = True,
) -> OcrPredictionRecord:
    """Invoke VitaP's `extract_prescription` with explicit fallback instrumentation.

    Triggers VLM fallback when `requested_mode == 'printed'`, `allow_fallback=True`,
    and any configured condition fires:
      - `paddle_unavailable` (HAS_PADDLE=False)
      - `engine_error` (exception during PaddleOCR extraction)
      - `empty_medications` (len(medications) < min_medications_required)
      - `low_confidence` (avg_confidence < min_avg_ocr_confidence)
    """
    fb_cfg = settings.ocr_fallback
    t0 = time.perf_counter()

    custom_extract_fn = extract_fn is not None
    has_paddle = True
    preprocess_fn: Optional[Callable[..., Any]] = None
    if extract_fn is None:
        try:
            from backend.app.services.ocr.extraction import HAS_PADDLE as _hp, extract_prescription as _ext  # type: ignore
            from backend.app.services.ocr.preprocessing import preprocess_image_array as _prep  # type: ignore
        except ImportError:
            from app.services.ocr.extraction import HAS_PADDLE as _hp, extract_prescription as _ext  # type: ignore
            from app.services.ocr.preprocessing import preprocess_image_array as _prep  # type: ignore
        extract_fn = _ext
        has_paddle = bool(_hp)
        preprocess_fn = _prep

    def _to_med_list(presc: Any) -> List[MedicationFields]:
        meds: List[MedicationFields] = []
        for m in getattr(presc, "medications", []) or []:
            meds.append(
                MedicationFields(
                    drug_name=str(getattr(m, "drug_name", "") or ""),
                    strength=str(getattr(m, "strength", "") or ""),
                    quantity=getattr(m, "quantity", None),
                    unit=str(getattr(m, "unit", "") or ""),
                    instructions=str(getattr(m, "instructions", "") or ""),
                    confidence=float(getattr(m, "confidence", 1.0) or 0.0),
                )
            )
        return meds

    fallback_triggered = False
    fallback_reason: Optional[str] = None
    actual_mode = "mock" if use_mock else requested_mode
    presc = None
    error_msg: Optional[str] = None

    # Preprocess image once when running the real OCR pipeline so fallback never re-runs preprocessing
    prepared_source: Any = str(image_path)
    do_preprocess = True
    if not custom_extract_fn and preprocess_fn is not None:
        try:
            prepared_source = preprocess_fn(str(image_path))
            do_preprocess = False
        except Exception as prep_exc:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return OcrPredictionRecord(
                sample_id=sample_id,
                raw_text="",
                medications=[],
                requested_mode=requested_mode,
                actual_mode="failed",
                fallback_triggered=False,
                fallback_reason=None,
                latency_ms=latency_ms,
                avg_confidence=0.0,
                error=f"{type(prep_exc).__name__}: {prep_exc}",
            )

    # Detect missing PaddleOCR upfront instead of letting extract_prescription silently call VLM twice
    if not custom_extract_fn and requested_mode == "printed" and not use_mock and not has_paddle:
        if allow_fallback and fb_cfg.fallback_on_paddle_unavailable:
            fallback_triggered = True
            fallback_reason = "paddle_unavailable"
        else:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return OcrPredictionRecord(
                sample_id=sample_id,
                raw_text="",
                medications=[],
                requested_mode=requested_mode,
                actual_mode="failed",
                fallback_triggered=False,
                fallback_reason=None,
                latency_ms=latency_ms,
                avg_confidence=0.0,
                error="RuntimeError: PaddleOCR is unavailable and VLM fallback is disabled.",
            )
    else:
        try:
            presc = extract_fn(
                image_source=prepared_source,
                mode=requested_mode,
                preprocess=do_preprocess,
                use_mock=use_mock,
            )
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            if (
                allow_fallback
                and requested_mode == "printed"
                and not use_mock
                and fb_cfg.fallback_on_engine_error
            ):
                fallback_triggered = True
                fallback_reason = "engine_error"

        if allow_fallback and not use_mock and requested_mode == "printed" and presc is not None:
            meds_initial = _to_med_list(presc)
            avg_conf_initial = (
                sum(m.confidence for m in meds_initial) / len(meds_initial)
                if meds_initial
                else 0.0
            )
            if (
                fb_cfg.fallback_on_empty_medications
                and len(meds_initial) < fb_cfg.min_medications_required
            ):
                fallback_triggered = True
                fallback_reason = "empty_medications"
            elif (
                fb_cfg.fallback_on_low_confidence
                and avg_conf_initial < fb_cfg.min_avg_ocr_confidence
            ):
                fallback_triggered = True
                fallback_reason = f"low_confidence:{avg_conf_initial:.3f}"

    if fallback_triggered and allow_fallback and not use_mock:
        try:
            presc_vlm = extract_fn(
                image_source=prepared_source,
                mode="vlm",
                preprocess=do_preprocess,
                use_mock=False,
            )
            presc = presc_vlm
            actual_mode = "vlm"
            error_msg = None
        except Exception as vlm_exc:
            actual_mode = "failed"
            error_msg = f"fallback_vlm_failed: {type(vlm_exc).__name__}: {vlm_exc}"

    latency_ms = (time.perf_counter() - t0) * 1000.0
    if presc is None:
        return OcrPredictionRecord(
            sample_id=sample_id,
            raw_text="",
            medications=[],
            requested_mode=requested_mode,
            actual_mode="failed",
            fallback_triggered=fallback_triggered,
            fallback_reason=fallback_reason,
            latency_ms=latency_ms,
            avg_confidence=0.0,
            error=error_msg,
        )

    meds = _to_med_list(presc)
    avg_conf = sum(m.confidence for m in meds) / len(meds) if meds else 0.0
    return OcrPredictionRecord(
        sample_id=sample_id,
        raw_text=str(getattr(presc, "raw_text", "") or ""),
        medications=meds,
        requested_mode=requested_mode,
        actual_mode=actual_mode,
        fallback_triggered=fallback_triggered,
        fallback_reason=fallback_reason,
        latency_ms=latency_ms,
        avg_confidence=avg_conf,
        error=error_msg,
    )


def reparse_prediction_from_raw_text(pred: OcrPredictionRecord) -> OcrPredictionRecord:
    """Re-run the current printed-OCR parser on a saved prediction's `raw_text`.

    `raw_text` of a `printed` prediction is exactly the newline-joined PaddleOCR lines that
    were fed into `parse_ocr_lines_to_prescription`, so parser fixes can be re-evaluated
    offline without re-running OCR. Per-line confidences are not persisted, therefore each
    line reuses the record's `avg_confidence`. Non-printed records are returned unchanged.
    """
    if pred.actual_mode != "printed" or not pred.raw_text:
        return pred
    try:
        from backend.app.services.ocr.extraction import parse_ocr_lines_to_prescription  # type: ignore
    except ImportError:
        from app.services.ocr.extraction import parse_ocr_lines_to_prescription  # type: ignore

    line_conf = float(pred.avg_confidence or 1.0)
    lines = [
        {"text": ln, "confidence": line_conf}
        for ln in pred.raw_text.split("\n")
        if ln.strip()
    ]
    presc = parse_ocr_lines_to_prescription(lines)
    meds = [
        MedicationFields(
            drug_name=str(m.drug_name or ""),
            strength=str(m.strength or ""),
            quantity=m.quantity,
            unit=str(m.unit or ""),
            instructions=str(m.instructions or ""),
            confidence=float(m.confidence),
        )
        for m in presc.medications
    ]
    return OcrPredictionRecord(
        sample_id=pred.sample_id,
        raw_text=pred.raw_text,
        medications=meds,
        requested_mode=pred.requested_mode,
        actual_mode=pred.actual_mode,
        fallback_triggered=pred.fallback_triggered,
        fallback_reason=pred.fallback_reason,
        latency_ms=pred.latency_ms,
        avg_confidence=pred.avg_confidence,
        error=pred.error,
    )


def save_predictions_json(
    predictions: Sequence[OcrPredictionRecord],
    output_path: str | Path,
) -> str:
    """Persist OCR predictions so catalog/threshold benchmarks can re-run instantaneously offline."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {"predictions": [asdict(p) for p in predictions]}
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(out)


def export_benchmark_reports(
    summary: Dict[str, Any],
    sample_results: Sequence[SampleEvalResult],
    output_dir: str | Path,
) -> Dict[str, str]:
    """Write summary.json, per_sample_report.csv, and error_analysis.md."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    summary_path = out / "summary.json"
    summary_path.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    csv_path = out / "per_sample_report.csv"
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
        "requested_mode",
        "actual_mode",
        "fallback_triggered",
        "fallback_reason",
        "latency_ms",
        "avg_confidence",
        "lasa_warnings",
        "er_matched",
        "er_ambiguous",
        "er_unresolved",
        "error",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in sample_results:
            row = asdict(r)
            writer.writerow({k: row.get(k) for k in fieldnames})

    md_path = out / "error_analysis.md"
    ff = summary.get("five_field_exact_match", {})
    ter = summary.get("text_error_rates", {})
    fb = summary.get("fallback", {})
    lat = summary.get("latency_ms", {})
    lines = [
        "# Báo cáo Benchmark OCR VAIPE (Module M2)",
        "",
        f"- **Tổng số đơn thuốc đánh giá:** {summary.get('total_samples', 0)}",
        f"- **Exact Match cả 5 trường (Strict / Normalized):** "
        f"{ff.get('all_5_fields_strict', 0)*100:.2f}% / {ff.get('all_5_fields_normalized', 0)*100:.2f}%",
        f"- **CER (Micro / Macro):** {ter.get('cer_micro', 0)*100:.2f}% / {ter.get('cer_macro', 0)*100:.2f}%",
        f"- **WER (Micro / Macro):** {ter.get('wer_micro', 0)*100:.2f}% / {ter.get('wer_macro', 0)*100:.2f}%",
        f"- **Tỷ lệ Fallback:** {fb.get('fallback_rate', 0)*100:.2f}% ({fb.get('fallback_count', 0)}/{summary.get('total_samples', 0)})",
        f"- **Độ trễ (Mean / P50 / P95):** {lat.get('mean', 0)} ms / {lat.get('p50', 0)} ms / {lat.get('p95', 0)} ms",
        "",
        "## Exact Match theo từng trường (5 trường)",
        "",
        "| Trường | Exact Match (Strict) | Exact Match (Normalized) |",
        "| :--- | ---: | ---: |",
    ]
    for fname in FIVE_FIELDS:
        s_val = ff.get("strict", {}).get(fname, 0.0) * 100
        n_val = ff.get("normalized", {}).get(fname, 0.0) * 100
        lines.append(f"| `{fname}` | {s_val:.2f}% | {n_val:.2f}% |")

    worst = sorted(sample_results, key=lambda r: r.cer_full, reverse=True)[:10]
    if worst:
        lines.extend(
            [
                "",
                "## Top mẫu có CER cao nhất",
                "",
                "| Sample ID | GT Meds | Pred Meds | All-5 Norm | CER | WER | Mode | Fallback |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
            ]
        )
        for w in worst:
            lines.append(
                f"| `{w.sample_id}` | {w.gt_med_count} | {w.pred_med_count} | "
                f"{w.all5_exact_norm}/{w.gt_med_count} | {w.cer_full*100:.2f}% | "
                f"{w.wer_full*100:.2f}% | {w.actual_mode} | {w.fallback_reason or '-'} |"
            )

    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "summary_json": str(summary_path),
        "per_sample_csv": str(csv_path),
        "error_analysis_md": str(md_path),
    }
