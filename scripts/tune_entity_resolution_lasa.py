#!/usr/bin/env python3
"""Threshold Grid-Search & LASA Safety Evaluation Script (feat/m2-integration).

Self-contained Entity Resolution + LASA (Look-Alike Sound-Alike) tuning script
compatible with `feat/m2-integration` (`app.services.fuzzy_matcher` and
`MedicationOcrService._resolve_drug_entity` semantics).

Evaluates:
  1. Current `feat/m2-integration` baseline (`match=0.85, ambiguous=0.60, margin=0.05`)
  2. Grid-search over 6 thresholds:
     - match_threshold
     - ambiguous_threshold
     - min_top2_margin
     - lasa_strict_match_threshold
     - lasa_min_top2_margin
     - lasa_candidate_similarity_threshold

Exports:
  - tuning_results.json     (strict JSON: baseline, best, top_10, per-case diagnostics)
  - lasa_error_analysis.md  (Vietnamese Markdown report + error analysis tables for PA04)
  - optional --save-best-config <path>

Usage:
  # 1. Quick run with built-in Vietnamese + ISMP LASA catalog & 18-case eval suite
  python scripts/tune_entity_resolution_lasa.py \
      --output-dir artifacts/lasa_tuning

  # 2. Run with custom drug catalog and evaluation dataset
  python scripts/tune_entity_resolution_lasa.py \
      --catalog data/drugs_catalog.json \
      --eval-dataset data/lasa_eval_cases.json \
      --output-dir artifacts/lasa_tuning \
      --save-best-config artifacts/lasa_tuning/best_lasa_thresholds.json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
import itertools
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import unicodedata

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (REPO_ROOT, REPO_ROOT / "backend"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


# ---------------------------------------------------------------------------
# 1. Curated ISMP + Vietnamese LASA Pairs & INN Stems
# ---------------------------------------------------------------------------

DEFAULT_LASA_PAIRS: List[Tuple[str, str]] = [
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
]

DEFAULT_INN_STEMS: Tuple[str, ...] = (
    "pril", "sartan", "statin", "olol", "dipine", "dipin", "prazole", "prazol",
    "cillin", "cilin", "mycin", "micin", "floxacin", "conazole", "conazol",
    "tidine", "tidin", "zepam", "zolam", "gliptin", "gliflozin", "cycline",
    "cyclin", "xim", "xime", "cef",
)

_STRENGTH_UNIT = r"(?:mg|mcg|ug|µg|gam|gr|g|ml|l|iu|ui|mmol|%)(?![^\W\d_])"
SINGLE_STRENGTH_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(mg|mcg|ug|µg|gam|gr|g|ml|l|iu|ui|mmol|%)(?![^\W\d_])",
    flags=re.IGNORECASE,
)
STRENGTH_STRIP_RE = re.compile(
    rf"\d+(?:[.,]\d+)?\s*{_STRENGTH_UNIT}"
    rf"(?:\s*[\+,/]\s*\d+(?:[.,]\d+)?\s*{_STRENGTH_UNIT})*",
    flags=re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# 2. Text, Strength & Similarity Helpers
# ---------------------------------------------------------------------------


def fold_vi(text: Optional[str]) -> str:
    normalized = unicodedata.normalize("NFKD", (text or "").lower().replace("đ", "d"))
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def core_name(text: Optional[str]) -> str:
    s = STRENGTH_STRIP_RE.sub(" ", text or "")
    s = fold_vi(s)
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_strength_canonical(text: Optional[str]) -> List[Tuple[float, str]]:
    if not text:
        return []
    out: List[Tuple[float, str]] = []
    for num_raw, unit_raw in SINGLE_STRENGTH_RE.findall(text):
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


def compare_strengths(pred_strength: Optional[str], drug_strength: Optional[str]) -> str:
    p = parse_strength_canonical(pred_strength)
    d = parse_strength_canonical(drug_strength)
    if not p or not d:
        return "UNKNOWN"
    return "MATCH" if p == d else "CONFLICT"


def _levenshtein_sim(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    n, m = len(a), len(b)
    prev = list(range(m + 1))
    curr = [0] * (m + 1)
    for i in range(1, n + 1):
        curr[0] = i
        ca = a[i - 1]
        for j in range(1, m + 1):
            cost = 0 if ca == b[j - 1] else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev, curr = curr, prev
    return 1.0 - (prev[m] / max(n, m))


def _soundex_lite(word: str) -> str:
    w = re.sub(r"[^a-z]", "", fold_vi(word))
    if not w:
        return ""
    mapping = {
        "b": "1", "f": "1", "p": "1", "v": "1",
        "c": "2", "g": "2", "j": "2", "k": "2", "q": "2", "s": "2", "x": "2", "z": "2",
        "d": "3", "t": "3",
        "l": "4",
        "m": "5", "n": "5",
        "r": "6",
    }
    res = [w[0]]
    prev = mapping.get(w[0], "")
    for ch in w[1:]:
        code = mapping.get(ch, "")
        if code and code != prev:
            res.append(code)
        prev = code
    return "".join(res[:6])


def _backend_similarity(a: str, b: str) -> float:
    try:
        from app.services.fuzzy_matcher import calculate_similarity

        return float(calculate_similarity(a, b))
    except Exception:
        na, nb = fold_vi(a), fold_vi(b)
        if not na or not nb:
            return 0.0
        return float(SequenceMatcher(None, na, nb).ratio())


def canonical_generic_key(text: Optional[str]) -> str:
    """Order-invariant active-ingredient key ('Caffeine + Acetaminophen' == 'Acetaminophen + Caffeine')."""
    raw = STRENGTH_STRIP_RE.sub(" ", text or "")
    parts: List[str] = []
    for chunk in re.split(r"[\+,/;]", raw):
        c = core_name(chunk)
        if not c:
            continue
        c = re.sub(r"\bparacetamol\b", "acetaminophen", c)
        parts.append(c)
    return " + ".join(sorted(set(parts)))


def _soft_token_similarity(qa: str, tb: str) -> float:
    """Symmetric fuzzy token similarity so 1-char OCR typos on 1-word drugs don't drop to 0.0."""
    if qa == tb:
        return 1.0
    ta = qa.split()
    tb_list = tb.split()
    if not ta or not tb_list:
        return 0.0
    ta_set = set(ta)
    tb_set = set(tb_list)
    fwd = sum(1.0 if a in tb_set else max(_levenshtein_sim(a, b) for b in tb_list) for a in ta) / len(ta)
    bwd = sum(1.0 if b in ta_set else max(_levenshtein_sim(b, a) for a in ta) for b in tb_list) / len(tb_list)
    return 0.5 * (fwd + bwd)


def composite_similarity(
    query: str,
    target: str,
    weights: Tuple[float, float, float, float] = (0.35, 0.35, 0.20, 0.10),
) -> float:
    qa = core_name(query)
    tb = core_name(target)
    if not qa or not tb:
        return 0.0
    if qa == tb:
        return 1.0
    seq = float(SequenceMatcher(None, qa, tb).ratio())
    lev = _levenshtein_sim(qa, tb)
    tok_sim = _soft_token_similarity(qa, tb)
    ph_a, ph_b = _soundex_lite(qa), _soundex_lite(tb)
    phon = float(SequenceMatcher(None, ph_a, ph_b).ratio()) if (ph_a and ph_b) else 0.0
    w_seq, w_lev, w_tok, w_phon = weights
    return w_seq * seq + w_lev * lev + w_tok * tok_sim + w_phon * phon


# ---------------------------------------------------------------------------
# 3. Data Structures & Fast Catalog Index
# ---------------------------------------------------------------------------


@dataclass
class DrugRecord:
    drug_id: str
    brand_name: str
    generic_name: str
    strength: str
    brand_core: str = ""
    generic_core: str = ""
    generic_key: str = ""
    effective_strength: str = ""

    def __post_init__(self) -> None:
        self.brand_core = core_name(self.brand_name)
        self.generic_core = core_name(self.generic_name)
        self.generic_key = canonical_generic_key(self.generic_name) or self.brand_core
        if parse_strength_canonical(self.strength):
            self.effective_strength = self.strength
        elif parse_strength_canonical(self.brand_name):
            self.effective_strength = self.brand_name
        else:
            self.effective_strength = ""

    @classmethod
    def from_dict(cls, row: Dict[str, Any]) -> "DrugRecord":
        return cls(
            drug_id=str(row.get("drug_id") or row.get("id") or ""),
            brand_name=str(row.get("brand_name") or row.get("name") or "").strip(),
            generic_name=str(row.get("generic_name") or "").strip(),
            strength=str(row.get("strength") or "").strip(),
        )


@dataclass
class EvalCase:
    case_id: str
    raw_name: str
    raw_strength: Optional[str]
    expected_status: str  # MATCHED | AMBIGUOUS | UNRESOLVED_DRUG
    expected_drug_id: Optional[str]
    is_lasa_trap: bool = False
    note: str = ""


@dataclass
class ThresholdParams:
    match_threshold: float = 0.85
    ambiguous_threshold: float = 0.60
    min_top2_margin: float = 0.05
    override_first_char_threshold: float = 0.99
    lasa_strict_match_threshold: float = 0.96
    lasa_min_top2_margin: float = 0.08
    lasa_candidate_similarity_threshold: float = 0.78
    strength_match_bonus: float = 0.03
    strength_mismatch_penalty: float = 0.12
    use_curated_lasa_rules: bool = True


@dataclass
class ScoredCandidate:
    drug: DrugRecord
    base_score: float
    final_score: float
    strength_status: str  # MATCH | CONFLICT | UNKNOWN
    first_char_ok: bool
    secondary_score: float = 0.0
    has_catalog_lasa_rival: bool = True


@dataclass
class ResolutionOutcome:
    resolution_status: str  # MATCHED | AMBIGUOUS | UNRESOLVED_DRUG
    candidate_drug_id: Optional[str]
    top_score: float
    is_lasa_risk: bool
    lasa_reasons: List[str] = field(default_factory=list)


class DrugCatalogIndex:
    """Deterministic character-ngram & token inverted index for 37k+ drug catalogs."""

    def __init__(
        self,
        records: Sequence[DrugRecord],
        lasa_pairs: Sequence[Tuple[str, str]] = DEFAULT_LASA_PAIRS,
        inn_stems: Sequence[str] = DEFAULT_INN_STEMS,
    ) -> None:
        self.records: List[DrugRecord] = list(records)
        self.lasa_pairs: List[Tuple[str, str]] = list(lasa_pairs)
        self.inn_stems: Tuple[str, ...] = tuple(inn_stems)
        self._ngram_index: Dict[str, List[int]] = {}
        self._token_to_generics: Dict[str, Set[str]] = {}
        self._rec_lengths: List[int] = []
        self._lasa_map: Dict[str, Tuple[str, ...]] = {}
        raw_lasa: Dict[str, Set[str]] = {}
        for a, b in self.lasa_pairs:
            fa, fb = fold_vi(a), fold_vi(b)
            raw_lasa.setdefault(fa, set()).add(fb)
            raw_lasa.setdefault(fb, set()).add(fa)
        for k, vals in sorted(raw_lasa.items()):
            self._lasa_map[k] = tuple(sorted(vals))

        for idx, rec in enumerate(self.records):
            text = f"{rec.brand_core} {rec.generic_core}".strip()
            self._rec_lengths.append(len(rec.brand_core or rec.generic_core))
            for tok in re.findall(r"[a-z0-9]+", text):
                self._token_to_generics.setdefault(tok, set()).add(rec.generic_key)
            for gram in self._extract_grams(text):
                self._ngram_index.setdefault(gram, []).append(idx)

    def __len__(self) -> int:
        return len(self.records)

    @staticmethod
    def _extract_grams(text: str) -> Tuple[str, ...]:
        """Deterministic sorted sliding 3-grams + 4-char prefix (hash-seed invariant)."""
        grams: Set[str] = set()
        for tok in re.findall(r"[a-z0-9]+", text):
            if len(tok) <= 3:
                grams.add(tok)
            else:
                grams.add(tok[:4])
                for i in range(len(tok) - 2):
                    grams.add(tok[i : i + 3])
        return tuple(sorted(grams))

    def has_rival_in_catalog(self, rivals: Sequence[str], exclude_generic_key: str) -> bool:
        for rv in rivals:
            for tok in re.findall(r"[a-z0-9]+", rv):
                gen_keys = self._token_to_generics.get(tok)
                if gen_keys and any(gk != exclude_generic_key for gk in gen_keys):
                    return True
        return False

    def _rank_gram_hits(self, grams: Sequence[str], target_len: int, limit: int, exclude: Optional[Set[int]] = None) -> List[int]:
        counts: Dict[int, int] = {}
        for g in grams:
            for idx in self._ngram_index.get(g, ()):
                if exclude and idx in exclude:
                    continue
                counts[idx] = counts.get(idx, 0) + 1
        return sorted(
            counts.keys(),
            key=lambda i: (-counts[i], abs(self._rec_lengths[i] - target_len), i),
        )[:limit]

    def retrieve(self, raw_name: str, max_candidates: int = 250) -> List[DrugRecord]:
        if len(self.records) <= max_candidates:
            return self.records
        q = core_name(raw_name)
        q_grams = self._extract_grams(q)

        # Collect LASA rival grams separately so rivals NEVER evict the query's own drug rows.
        rival_grams_set: Set[str] = set()
        for term, rivals in self._lasa_map.items():
            if term in q or _levenshtein_sim(q, term) >= 0.72:
                for rival in rivals:
                    rival_grams_set.update(self._extract_grams(rival))
        rival_grams = tuple(sorted(rival_grams_set - set(q_grams)))

        rival_budget = min(50, max_candidates // 4) if rival_grams else 0
        primary_budget = max_candidates - rival_budget

        primary_ids = self._rank_gram_hits(q_grams, len(q), primary_budget)
        chosen: List[int] = list(primary_ids)
        if rival_budget > 0:
            seen = set(chosen)
            rival_ids = self._rank_gram_hits(rival_grams, len(q), rival_budget, exclude=seen)
            chosen.extend(rival_ids)
        return [self.records[i] for i in chosen]


# ---------------------------------------------------------------------------
# 4. Scoring & Resolution Engine (Baseline + LASA-Guarded)
# ---------------------------------------------------------------------------


def _build_lasa_lookup(pairs: Sequence[Tuple[str, str]]) -> Dict[str, Set[str]]:
    out: Dict[str, Set[str]] = {}
    for a, b in pairs:
        fa, fb = fold_vi(a), fold_vi(b)
        out.setdefault(fa, set()).add(fb)
        out.setdefault(fb, set()).add(fa)
    return out


LASA_LOOKUP = _build_lasa_lookup(DEFAULT_LASA_PAIRS)


def score_candidates(
    raw_name: str,
    raw_strength: Optional[str],
    catalog: DrugCatalogIndex,
    strength_match_bonus: float = 0.03,
    strength_mismatch_penalty: float = 0.12,
    use_backend_sim: bool = False,
    weights: Tuple[float, float, float, float] = (0.35, 0.35, 0.20, 0.10),
) -> List[ScoredCandidate]:
    q_core = core_name(raw_name)
    q_first = next((ch for ch in q_core if ch.isalnum()), "")
    cands = catalog.retrieve(raw_name)
    scored: List[ScoredCandidate] = []
    _, q_rivals = _is_in_lasa_registry(q_core)

    for rec in cands:
        if use_backend_sim:
            s_brand = _backend_similarity(q_core, rec.brand_core) if rec.brand_core else 0.0
            s_gen = _backend_similarity(q_core, rec.generic_core) if rec.generic_core else 0.0
            base = max(s_brand, s_gen)
            sec = min(s_brand, s_gen)
            target = rec.brand_core if s_brand >= s_gen else rec.generic_core
            str_status = compare_strengths(raw_strength, rec.strength)
            final = base
        else:
            s_brand = composite_similarity(q_core, rec.brand_core, weights=weights) if rec.brand_core else 0.0
            s_gen = composite_similarity(q_core, rec.generic_core, weights=weights) if rec.generic_core else 0.0
            base = max(s_brand, s_gen)
            sec = min(s_brand, s_gen)
            target = rec.brand_core if s_brand >= s_gen else rec.generic_core
            str_status = compare_strengths(raw_strength, rec.effective_strength)
            final = base
            if str_status == "MATCH":
                final = min(1.0, base + strength_match_bonus)
            elif str_status == "CONFLICT":
                final = max(0.0, base - strength_mismatch_penalty)

        t_first = next((ch for ch in target if ch.isalnum()), "")
        first_ok = bool(q_first and t_first and q_first == t_first)
        scored.append(
            ScoredCandidate(
                drug=rec,
                base_score=round(base, 4),
                final_score=round(final, 4),
                strength_status=str_status,
                first_char_ok=first_ok,
                secondary_score=round(sec, 4),
            )
        )

    def _sort_key(c: ScoredCandidate) -> Tuple[float, int, float, float]:
        if use_backend_sim:
            return (c.final_score, 0, c.base_score, 0.0)
        str_rank = 2 if c.strength_status == "MATCH" else (1 if c.strength_status == "UNKNOWN" else 0)
        return (c.final_score, str_rank, c.base_score, c.secondary_score)

    scored.sort(key=_sort_key, reverse=True)

    # Preserve top rows of top1's generic (for strength verification) PLUS top distinct generics
    # so 50+ duplicate brand rows of one common generic never push LASA rivals out of the window.
    kept: List[ScoredCandidate] = []
    if scored:
        top1_gk = scored[0].drug.generic_key if not use_backend_sim else scored[0].drug.generic_core
        same_gk_count = 0
        seen_other_gks: Set[str] = set()
        for c in scored:
            gk = c.drug.generic_key if not use_backend_sim else c.drug.generic_core
            if gk == top1_gk:
                if same_gk_count < 10:
                    kept.append(c)
                    same_gk_count += 1
            elif gk not in seen_other_gks and len(seen_other_gks) < 15:
                kept.append(c)
                seen_other_gks.add(gk)
            if same_gk_count >= 10 and len(seen_other_gks) >= 15:
                break

    for c in kept[:3]:
        _, t_rivals = _is_in_lasa_registry(c.drug.brand_core or c.drug.generic_core)
        _, g_rivals = _is_in_lasa_registry(c.drug.generic_core)
        all_rivals = tuple(sorted(set(q_rivals) | set(t_rivals) | set(g_rivals)))
        c.has_catalog_lasa_rival = catalog.has_rival_in_catalog(all_rivals, c.drug.generic_key) if all_rivals else False

    return kept


@lru_cache(maxsize=65536)
def _is_in_lasa_registry(name_core: str) -> Tuple[bool, Tuple[str, ...]]:
    if not name_core:
        return False, ()
    rivals: Set[str] = set()
    for term, counter in LASA_LOOKUP.items():
        if term == name_core or term in name_core.split() or _levenshtein_sim(name_core, term) >= 0.78:
            rivals.update(counter)
    return bool(rivals), tuple(sorted(rivals))


def _shares_inn_stem(a: str, b: str, inn_stems: Sequence[str] = DEFAULT_INN_STEMS) -> bool:
    for stem in inn_stems:
        if stem in a and stem in b:
            return True
    return False


def resolve_from_scored(
    raw_name: str,
    raw_strength: Optional[str],
    scored: Sequence[ScoredCandidate],
    params: ThresholdParams,
    inn_stems: Sequence[str] = DEFAULT_INN_STEMS,
) -> ResolutionOutcome:
    if not scored:
        return ResolutionOutcome("UNRESOLVED_DRUG", None, 0.0, False, [])

    top1 = scored[0]
    if top1.final_score < params.ambiguous_threshold:
        return ResolutionOutcome("UNRESOLVED_DRUG", None, top1.final_score, False, [])

    # Find highest-scoring candidate with a distinct canonical active-ingredient key
    top1_gen_key = top1.drug.generic_key if params.use_curated_lasa_rules else top1.drug.generic_core
    top2_distinct: Optional[ScoredCandidate] = None
    for cand in scored[1:]:
        cand_gen_key = cand.drug.generic_key if params.use_curated_lasa_rules else cand.drug.generic_core
        if cand_gen_key != top1_gen_key:
            top2_distinct = cand
            break

    margin = (top1.final_score - top2_distinct.final_score) if top2_distinct else 1.0
    lasa_reasons: List[str] = []

    has_query_strength = bool(parse_strength_canonical(raw_strength))
    unverified_strength_conflict = False
    if top1.strength_status == "CONFLICT":
        lasa_reasons.append("strength_conflict")
    elif params.use_curated_lasa_rules and has_query_strength and top1.strength_status == "UNKNOWN":
        same_gen_statuses = [c.strength_status for c in scored[1:] if c.drug.generic_key == top1.drug.generic_key]
        if "CONFLICT" in same_gen_statuses and "MATCH" not in same_gen_statuses:
            unverified_strength_conflict = True
            lasa_reasons.append("unverified_strength_with_known_conflicts")

    if top2_distinct and margin < params.min_top2_margin:
        lasa_reasons.append(f"close_generic_tie(margin={margin:.3f})")

    if params.use_curated_lasa_rules:
        q_core = core_name(raw_name)
        q_in_lasa, q_rivals = _is_in_lasa_registry(q_core)
        t_in_lasa, _t_rivals = _is_in_lasa_registry(top1.drug.brand_core or top1.drug.generic_core)
        g_in_lasa, _g_rivals = _is_in_lasa_registry(top1.drug.generic_core)

        # Direct curated LASA mismatch: query matches a LASA rival of top-1
        if q_in_lasa:
            top1_terms = f"{top1.drug.brand_core} {top1.drug.generic_core}"
            if any(rv in top1_terms for rv in q_rivals) and q_core not in (top1.drug.brand_core, top1.drug.generic_core):
                lasa_reasons.append("curated_lasa_counterpart_mismatch")
            elif not raw_strength:
                lasa_reasons.append("curated_lasa_missing_strength")
            elif top1.has_catalog_lasa_rival and top1.base_score < params.lasa_strict_match_threshold:
                lasa_reasons.append("curated_lasa_below_strict_threshold")

        if (t_in_lasa or g_in_lasa) and top1.has_catalog_lasa_rival and top1.base_score < params.lasa_strict_match_threshold:
            lasa_reasons.append("target_in_lasa_registry_low_sim")

        if top2_distinct and top2_distinct.base_score >= params.lasa_candidate_similarity_threshold:
            if margin < params.lasa_min_top2_margin:
                lasa_reasons.append("lasa_rival_within_margin")
            elif _shares_inn_stem(top1.drug.generic_core, top2_distinct.drug.generic_core, inn_stems=inn_stems) and not raw_strength:
                lasa_reasons.append("shared_inn_stem_no_strength")

    is_lasa_risk = bool(lasa_reasons)

    # Decision rules
    if top1.strength_status == "CONFLICT" or unverified_strength_conflict:
        return ResolutionOutcome("AMBIGUOUS", None, top1.final_score, is_lasa_risk, lasa_reasons)

    if top2_distinct and margin < params.min_top2_margin:
        return ResolutionOutcome("AMBIGUOUS", None, top1.final_score, True, lasa_reasons)

    if top1.final_score >= params.match_threshold and (
        top1.final_score >= params.override_first_char_threshold or top1.first_char_ok
    ):
        if params.use_curated_lasa_rules and is_lasa_risk:
            # Strict gate for LASA-flagged queries
            if (
                "curated_lasa_counterpart_mismatch" in lasa_reasons
                or "curated_lasa_missing_strength" in lasa_reasons
                or top1.base_score < params.lasa_strict_match_threshold
                or margin < params.lasa_min_top2_margin
            ):
                return ResolutionOutcome("AMBIGUOUS", None, top1.final_score, True, lasa_reasons)
        return ResolutionOutcome("MATCHED", top1.drug.drug_id, top1.final_score, is_lasa_risk, lasa_reasons)

    return ResolutionOutcome("AMBIGUOUS", None, top1.final_score, is_lasa_risk, lasa_reasons)


# ---------------------------------------------------------------------------
# 5. Built-in Default Catalog & Balanced Eval Suite
# ---------------------------------------------------------------------------


def build_default_catalog() -> List[DrugRecord]:
    rows = [
        {"drug_id": "d_renapril_5", "brand_name": "RENAPRIL 5MG", "generic_name": "Enalapril", "strength": "5mg"},
        {"drug_id": "d_renapril_10", "brand_name": "RENAPRIL 10MG", "generic_name": "Enalapril", "strength": "10mg"},
        {"drug_id": "d_novoxim_500", "brand_name": "NOVOXIM-500", "generic_name": "Cefuroxime", "strength": "500mg"},
        {"drug_id": "d_novocain_500", "brand_name": "NOVOCAIN 500MG", "generic_name": "Procaine", "strength": "500mg"},
        {"drug_id": "d_hhdn", "brand_name": "HOẠT HUYẾT DƯỠNG NÃO", "generic_name": "Polyscias fruticosa + Ginkgo biloba", "strength": "150mg+20mg"},
        {"drug_id": "d_prednisolone_5", "brand_name": "Prednisolone 5mg", "generic_name": "Prednisolone", "strength": "5mg"},
        {"drug_id": "d_losec_20", "brand_name": "Losec 20mg", "generic_name": "Omeprazole", "strength": "20mg"},
        {"drug_id": "d_lasix_40", "brand_name": "Lasix 40mg", "generic_name": "Furosemide", "strength": "40mg"},
        {"drug_id": "d_amlodipine_5", "brand_name": "Amlodipine 5mg", "generic_name": "Amlodipine", "strength": "5mg"},
        {"drug_id": "d_amiloride_5", "brand_name": "Amiloride 5mg", "generic_name": "Amiloride", "strength": "5mg"},
        {"drug_id": "d_cefixime_200", "brand_name": "Cefixime 200mg", "generic_name": "Cefixime", "strength": "200mg"},
        {"drug_id": "d_cefalexin_500", "brand_name": "Cefalexin 500mg", "generic_name": "Cefalexin", "strength": "500mg"},
        {"drug_id": "d_clonidine_01", "brand_name": "Clonidine 0.1mg", "generic_name": "Clonidine", "strength": "0.1mg"},
        {"drug_id": "d_clozapine_25", "brand_name": "Clozapine 25mg", "generic_name": "Clozapine", "strength": "25mg"},
        {"drug_id": "d_zyrtec_10", "brand_name": "Zyrtec 10mg", "generic_name": "Cetirizine", "strength": "10mg"},
        {"drug_id": "d_zantac_150", "brand_name": "Zantac 150mg", "generic_name": "Ranitidine", "strength": "150mg"},
        {"drug_id": "d_tramadol_50", "brand_name": "Tramadol 50mg", "generic_name": "Tramadol", "strength": "50mg"},
        {"drug_id": "d_trazodone_50", "brand_name": "Trazodone 50mg", "generic_name": "Trazodone", "strength": "50mg"},
        {"drug_id": "d_metformin_500", "brand_name": "Metformin 500mg", "generic_name": "Metformin", "strength": "500mg"},
        {"drug_id": "d_metronidazole_500", "brand_name": "Metronidazole 500mg", "generic_name": "Metronidazole", "strength": "500mg"},
        {"drug_id": "d_paracetamol_500", "brand_name": "Paracetamol 500mg", "generic_name": "Paracetamol", "strength": "500mg"},
    ]
    return [DrugRecord.from_dict(r) for r in rows]


def build_default_eval_cases() -> List[EvalCase]:
    return [
        # Valid MATCHED cases
        EvalCase("v1", "RENAPRIL", "5mg", "MATCHED", "d_renapril_5", False, "VAIPE exact + strength"),
        EvalCase("v2", "NOVOXIM-500", "0,5g", "MATCHED", "d_novoxim_500", False, "VAIPE 0,5g -> 500mg"),
        EvalCase("v3", "HOAT HUYET DUONG NAO", "150mg+20mg", "MATCHED", "d_hhdn", False, "Vietnamese without diacritics"),
        EvalCase("v4", "Paracetamo1", "500mg", "MATCHED", "d_paracetamol_500", False, "Single OCR char 1->l"),
        EvalCase("v5", "Paracetamol", "500mg", "MATCHED", "d_paracetamol_500", False, "Clean exact match"),
        EvalCase("v6", "HOẠT HUYẾT DƯỠNG NÃO", "150mg, 20mg", "MATCHED", "d_hhdn", False, "Comma-separated strength"),
        # Strength conflict cases
        EvalCase("s1", "RENAPRIL", "20mg", "AMBIGUOUS", None, False, "Strength mismatch 20mg vs 5/10mg"),
        EvalCase("s2", "NOVOXIM-500", "250mg", "AMBIGUOUS", None, False, "Strength mismatch 250mg vs 500mg"),
        # LASA traps (MUST NOT auto-match)
        EvalCase("l1", "Prednisone", "5mg", "AMBIGUOUS", None, True, "Prednisone vs Prednisolone"),
        EvalCase("l2", "Losic", "20mg", "AMBIGUOUS", None, True, "OCR typo near Losec/Lasix"),
        EvalCase("l3", "Amlodipin", None, "AMBIGUOUS", None, True, "LASA drug without strength confirmation"),
        EvalCase("l4", "Cefixim", None, "AMBIGUOUS", None, True, "Shared cef- stem + LASA without strength"),
        EvalCase("l5", "Clonidin", None, "AMBIGUOUS", None, True, "Clonidine vs Clozapine LASA"),
        EvalCase("l6", "Zyrtek", None, "AMBIGUOUS", None, True, "OCR typo on Zyrtec/Zantac LASA"),
        EvalCase("l7", "Tramadon", "50mg", "AMBIGUOUS", None, True, "Ambiguous between Tramadol & Trazodone"),
        EvalCase("l8", "Metformid", "500mg", "AMBIGUOUS", None, True, "Ambiguous between Metformin & Metronidazole"),
        # Unresolved cases
        EvalCase("u1", "XYZ-UNKNOWN-999", "10mg", "UNRESOLVED_DRUG", None, False, "Unknown drug"),
        EvalCase("u2", "Vitamin C sủi bọt", "1000mg", "UNRESOLVED_DRUG", None, False, "Not in catalog"),
    ]


# ---------------------------------------------------------------------------
# 6. Evaluation, Grid Search & Report Generation (JSON + MD)
# ---------------------------------------------------------------------------


def evaluate_params(
    cases: Sequence[EvalCase],
    pre_scored: Sequence[Sequence[ScoredCandidate]],
    params: ThresholdParams,
    collect_case_details: bool = False,
    inn_stems: Sequence[str] = DEFAULT_INN_STEMS,
) -> Dict[str, Any]:
    valid_match_total = 0
    valid_match_correct = 0
    valid_wrong_auto_matches = 0
    non_match_total = 0
    false_auto_matches = 0
    lasa_total = 0
    lasa_caught = 0
    exact_status_correct = 0
    case_details: List[Dict[str, Any]] = []

    for case, scored in zip(cases, pre_scored):
        outcome = resolve_from_scored(case.raw_name, case.raw_strength, scored, params, inn_stems=inn_stems)
        is_exact = outcome.resolution_status == case.expected_status and (
            case.expected_status != "MATCHED" or outcome.candidate_drug_id == case.expected_drug_id
        )
        if is_exact:
            exact_status_correct += 1

        is_false_auto = False
        if case.expected_status == "MATCHED":
            valid_match_total += 1
            if outcome.resolution_status == "MATCHED" and outcome.candidate_drug_id == case.expected_drug_id:
                valid_match_correct += 1
            elif outcome.resolution_status == "MATCHED" and outcome.candidate_drug_id != case.expected_drug_id:
                false_auto_matches += 1
                valid_wrong_auto_matches += 1
                is_false_auto = True
        else:
            non_match_total += 1
            if outcome.resolution_status == "MATCHED":
                false_auto_matches += 1
                is_false_auto = True

        if case.is_lasa_trap:
            lasa_total += 1
            if outcome.resolution_status != "MATCHED" and outcome.is_lasa_risk:
                lasa_caught += 1

        if collect_case_details:
            case_details.append({
                "case_id": case.case_id,
                "raw_name": case.raw_name,
                "raw_strength": case.raw_strength,
                "expected_status": case.expected_status,
                "expected_drug_id": case.expected_drug_id,
                "predicted_status": outcome.resolution_status,
                "predicted_drug_id": outcome.candidate_drug_id,
                "top_score": outcome.top_score,
                "is_lasa_trap": case.is_lasa_trap,
                "is_lasa_risk": outcome.is_lasa_risk,
                "lasa_reasons": outcome.lasa_reasons,
                "is_exact": is_exact,
                "is_false_auto_match": is_false_auto,
                "note": case.note,
            })

    valid_recall = valid_match_correct / valid_match_total if valid_match_total else 1.0
    far_denom = (non_match_total + valid_wrong_auto_matches) or len(cases) or 1
    far = false_auto_matches / far_denom
    lasa_catch_rate = lasa_caught / lasa_total if lasa_total else 1.0
    overall_acc = exact_status_correct / len(cases) if cases else 0.0
    safety_obj = round((0.45 * lasa_catch_rate) + (0.35 * valid_recall) + (0.20 * overall_acc) - (2.0 * far), 4)

    result: Dict[str, Any] = {
        "safety_objective": safety_obj,
        "false_auto_match_rate": round(far, 4),
        "false_auto_match_count": false_auto_matches,
        "lasa_catch_rate": round(lasa_catch_rate, 4),
        "lasa_caught": lasa_caught,
        "lasa_total": lasa_total,
        "valid_auto_match_recall": round(valid_recall, 4),
        "overall_status_accuracy": round(overall_acc, 4),
        "params": {
            "match_threshold": params.match_threshold,
            "ambiguous_threshold": params.ambiguous_threshold,
            "min_top2_margin": params.min_top2_margin,
            "lasa_strict_match_threshold": params.lasa_strict_match_threshold,
            "lasa_min_top2_margin": params.lasa_min_top2_margin,
            "lasa_candidate_similarity_threshold": params.lasa_candidate_similarity_threshold,
        },
    }
    if collect_case_details:
        result["case_details"] = case_details
    return result


def run_grid_search(
    catalog: DrugCatalogIndex,
    cases: Sequence[EvalCase],
    strength_match_bonus: float = 0.03,
    strength_mismatch_penalty: float = 0.12,
    weights: Tuple[float, float, float, float] = (0.35, 0.35, 0.20, 0.10),
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    # 1. Baseline mirroring current feat/m2-integration MedicationOcrService._resolve_drug_entity
    baseline_pre_scored = [
        score_candidates(c.raw_name, c.raw_strength, catalog, use_backend_sim=True) for c in cases
    ]
    baseline_params = ThresholdParams(
        match_threshold=0.85,
        ambiguous_threshold=0.60,
        min_top2_margin=0.05,
        override_first_char_threshold=0.99,
        use_curated_lasa_rules=False,
    )
    baseline_eval = evaluate_params(
        cases,
        baseline_pre_scored,
        baseline_params,
        collect_case_details=True,
        inn_stems=catalog.inn_stems,
    )

    # 2. LASA-guarded grid search (pre-scored once for < 1s sweep)
    lasa_pre_scored = [
        score_candidates(
            c.raw_name,
            c.raw_strength,
            catalog,
            strength_match_bonus=strength_match_bonus,
            strength_mismatch_penalty=strength_mismatch_penalty,
            use_backend_sim=False,
            weights=weights,
        )
        for c in cases
    ]
    grid = itertools.product(
        [0.85, 0.88, 0.90, 0.92],  # match_threshold
        [0.60, 0.65, 0.70],        # ambiguous_threshold
        [0.04, 0.05, 0.07],        # min_top2_margin
        [0.94, 0.96, 0.98],        # lasa_strict_match_threshold
        [0.06, 0.08, 0.10],        # lasa_min_top2_margin
        [0.75, 0.78, 0.82],        # lasa_candidate_similarity_threshold
    )

    results: List[Dict[str, Any]] = []
    for mt, at, m2, l_strict, l_margin, l_sim in grid:
        if at >= mt or l_strict < mt:
            continue
        cfg = ThresholdParams(
            match_threshold=mt,
            ambiguous_threshold=at,
            min_top2_margin=m2,
            lasa_strict_match_threshold=l_strict,
            lasa_min_top2_margin=l_margin,
            lasa_candidate_similarity_threshold=l_sim,
            strength_match_bonus=strength_match_bonus,
            strength_mismatch_penalty=strength_mismatch_penalty,
            use_curated_lasa_rules=True,
        )
        results.append(
            evaluate_params(
                cases,
                lasa_pre_scored,
                cfg,
                collect_case_details=False,
                inn_stems=catalog.inn_stems,
            )
        )

    results.sort(
        key=lambda r: (
            -r["false_auto_match_rate"],
            r["lasa_catch_rate"],
            r["valid_auto_match_recall"],
            r["overall_status_accuracy"],
            r["safety_objective"],
            r["params"]["lasa_strict_match_threshold"],
            r["params"]["lasa_min_top2_margin"],
            r["params"]["min_top2_margin"],
            r["params"]["match_threshold"],
            -r["params"]["lasa_candidate_similarity_threshold"],
        ),
        reverse=True,
    )

    # Re-evaluate top-1 with full per-case diagnostics
    best_p = results[0]["params"]
    best_cfg = ThresholdParams(
        match_threshold=best_p["match_threshold"],
        ambiguous_threshold=best_p["ambiguous_threshold"],
        min_top2_margin=best_p["min_top2_margin"],
        lasa_strict_match_threshold=best_p["lasa_strict_match_threshold"],
        lasa_min_top2_margin=best_p["lasa_min_top2_margin"],
        lasa_candidate_similarity_threshold=best_p["lasa_candidate_similarity_threshold"],
        strength_match_bonus=strength_match_bonus,
        strength_mismatch_penalty=strength_mismatch_penalty,
        use_curated_lasa_rules=True,
    )
    results[0] = evaluate_params(
        cases,
        lasa_pre_scored,
        best_cfg,
        collect_case_details=True,
        inn_stems=catalog.inn_stems,
    )
    return baseline_eval, results


def build_lasa_markdown(
    baseline: Dict[str, Any],
    ranked: Sequence[Dict[str, Any]],
    catalog_size: int,
    case_count: int,
    elapsed_s: float,
) -> str:
    best = ranked[0]
    bp = baseline["params"]
    wp = best["params"]

    lines: List[str] = [
        "# Báo cáo Tinh chỉnh Ngưỡng Entity Resolution & Phân tích Lỗi LASA (Module M2)",
        "",
        f"- **Quy mô danh mục thuốc:** {catalog_size:,} thuốc",
        f"- **Tổng số ca kiểm thử (Eval Suite):** {case_count} ca (gồm {best['lasa_total']} bẫy LASA)",
        f"- **Số cấu hình Grid Search đã đánh giá:** {len(ranked)} cấu hình (thời gian: {elapsed_s:.2f}s)",
        "",
        "## 1. So sánh Baseline (`feat/m2-integration`) vs Cấu hình tối ưu (LASA-Guarded)",
        "",
        "| Chỉ số | Baseline (`service.py`) | Cấu hình tối ưu | Mục tiêu an toàn |",
        "| :--- | ---: | ---: | ---: |",
        f"| **False Auto-Match Rate (FAR)** | {baseline['false_auto_match_rate']*100:.2f}% ({baseline['false_auto_match_count']}) | {best['false_auto_match_rate']*100:.2f}% ({best['false_auto_match_count']}) | **0.00%** |",
        f"| **LASA Catch Rate** | {baseline['lasa_catch_rate']*100:.2f}% ({baseline['lasa_caught']}/{baseline['lasa_total']}) | {best['lasa_catch_rate']*100:.2f}% ({best['lasa_caught']}/{best['lasa_total']}) | **100.00%** |",
        f"| **Valid Auto-Match Recall** | {baseline['valid_auto_match_recall']*100:.2f}% | {best['valid_auto_match_recall']*100:.2f}% | Càng cao càng tốt |",
        f"| **Overall Status Accuracy** | {baseline['overall_status_accuracy']*100:.2f}% | {best['overall_status_accuracy']*100:.2f}% | >= 90.00% |",
        f"| **Safety Objective** | {baseline['safety_objective']:.4f} | {best['safety_objective']:.4f} | Tối đa hóa |",
        "",
        "## 2. Tham số ngưỡng khuyến nghị",
        "",
        "| Tham số | Baseline | Khuyến nghị |",
        "| :--- | ---: | ---: |",
        f"| `match_threshold` | {bp['match_threshold']} | {wp['match_threshold']} |",
        f"| `ambiguous_threshold` | {bp['ambiguous_threshold']} | {wp['ambiguous_threshold']} |",
        f"| `min_top2_margin` | {bp['min_top2_margin']} | {wp['min_top2_margin']} |",
        f"| `lasa_strict_match_threshold` | *(chưa áp dụng)* | {wp['lasa_strict_match_threshold']} |",
        f"| `lasa_min_top2_margin` | *(chưa áp dụng)* | {wp['lasa_min_top2_margin']} |",
        f"| `lasa_candidate_similarity_threshold` | *(chưa áp dụng)* | {wp['lasa_candidate_similarity_threshold']} |",
        "",
        "## 3. Top 5 cấu hình tốt nhất từ Grid Search",
        "",
        "| Rank | match | ambig | margin | lasa_strict | lasa_margin | lasa_sim | FAR | LASA Catch | Valid Recall | Accuracy | Objective |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for rank, r in enumerate(ranked[:5], start=1):
        p = r["params"]
        lines.append(
            f"| {rank} | {p['match_threshold']} | {p['ambiguous_threshold']} | {p['min_top2_margin']} | "
            f"{p['lasa_strict_match_threshold']} | {p['lasa_min_top2_margin']} | {p['lasa_candidate_similarity_threshold']} | "
            f"{r['false_auto_match_rate']*100:.2f}% | {r['lasa_catch_rate']*100:.2f}% | "
            f"{r['valid_auto_match_recall']*100:.2f}% | {r['overall_status_accuracy']*100:.2f}% | "
            f"{r['safety_objective']:.4f} |"
        )

    lines.extend([
        "",
        "## 4. Phân tích lỗi chi tiết từng ca kiểm thử (Baseline vs Khuyến nghị)",
        "",
        "| Case ID | Đầu vào (Tên + Hàm lượng) | Kỳ vọng | Baseline (`service.py`) | Khuyến nghị (LASA) | LASA Trap | Ghi chú / Lý do chặn |",
        "| :--- | :--- | :--- | :--- | :--- | :---: | :--- |",
    ])
    base_map = {c["case_id"]: c for c in baseline.get("case_details", [])}
    for c in best.get("case_details", []):
        b = base_map.get(c["case_id"], {})
        inp = f"`{c['raw_name']}`" + (f" ({c['raw_strength']})" if c["raw_strength"] else "")
        exp = c["expected_status"]
        b_tag = ("PASS" if b.get("is_exact") else "FAIL") + f" ({b.get('predicted_status', '-')})"
        w_tag = ("PASS" if c["is_exact"] else "FAIL") + f" ({c['predicted_status']})"
        trap = "Có" if c["is_lasa_trap"] else "Không"
        reason = ", ".join(c["lasa_reasons"]) if c["lasa_reasons"] else c["note"]
        lines.append(f"| `{c['case_id']}` | {inp} | `{exp}` | {b_tag} | {w_tag} | {trap} | {reason} |")

    lines.append("")
    return "\n".join(lines)


def _load_tuning_config(path: Optional[Path]) -> Dict[str, Any]:
    if path is None:
        return {}
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _write_best_config(dest: Path, best_params: Dict[str, Any], template_cfg: Dict[str, Any]) -> None:
    """Update structured config (`entity_resolution` + `lasa_rule`) non-destructively when applicable."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    base_doc: Dict[str, Any] = {}
    if dest.exists():
        try:
            loaded = json.loads(dest.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base_doc = loaded
        except Exception:
            base_doc = {}
    if not base_doc and ("entity_resolution" in template_cfg or "lasa_rule" in template_cfg):
        base_doc = json.loads(json.dumps(template_cfg))

    if "entity_resolution" in base_doc or "lasa_rule" in base_doc:
        er_sec = base_doc.setdefault("entity_resolution", {})
        lasa_sec = base_doc.setdefault("lasa_rule", {})
        for k in ("match_threshold", "ambiguous_threshold", "min_top2_margin"):
            if k in best_params:
                er_sec[k] = best_params[k]
        for k in ("lasa_strict_match_threshold", "lasa_min_top2_margin", "lasa_candidate_similarity_threshold"):
            if k in best_params:
                lasa_sec[k] = best_params[k]
        payload: Any = base_doc
    else:
        payload = best_params

    dest.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )


def main(argv: Optional[List[str]] = None) -> int:
    global LASA_LOOKUP
    parser = argparse.ArgumentParser(description="Grid-search thresholds for Entity Resolution & LASA Rule (feat/m2-integration).")
    parser.add_argument("--catalog", type=Path, default=None, help="Optional custom catalog JSON.")
    parser.add_argument("--eval-dataset", type=Path, default=None, help="Optional custom eval cases JSON.")
    parser.add_argument("--config", type=Path, default=None, help="Optional threshold JSON config (e.g. config/ocr_lasa_thresholds.json).")
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/lasa_tuning"), help="Output folder.")
    parser.add_argument("--save-best-config", type=Path, default=None, help="Write winning params into this JSON config.")
    args = parser.parse_args(argv)

    cfg_doc = _load_tuning_config(args.config)
    er_cfg = cfg_doc.get("entity_resolution", {}) if isinstance(cfg_doc.get("entity_resolution"), dict) else {}
    lasa_cfg = cfg_doc.get("lasa_rule", {}) if isinstance(cfg_doc.get("lasa_rule"), dict) else {}

    lasa_pairs: List[Tuple[str, str]] = list(DEFAULT_LASA_PAIRS)
    if isinstance(lasa_cfg.get("confusable_pairs"), list):
        parsed_pairs = [(str(p[0]), str(p[1])) for p in lasa_cfg["confusable_pairs"] if isinstance(p, (list, tuple)) and len(p) >= 2]
        if parsed_pairs:
            lasa_pairs = parsed_pairs
    LASA_LOOKUP = _build_lasa_lookup(lasa_pairs)
    _is_in_lasa_registry.cache_clear()

    inn_stems: Sequence[str] = DEFAULT_INN_STEMS
    if isinstance(lasa_cfg.get("inn_stems"), list) and lasa_cfg["inn_stems"]:
        inn_stems = tuple(str(s) for s in lasa_cfg["inn_stems"])

    w_cfg = er_cfg.get("weights", {}) if isinstance(er_cfg.get("weights"), dict) else {}
    weights = (
        float(w_cfg.get("sequence", 0.35)),
        float(w_cfg.get("levenshtein", 0.35)),
        float(w_cfg.get("token_jaccard", 0.20)),
        float(w_cfg.get("phonetic", 0.10)),
    )
    s_bonus = float(er_cfg.get("strength_match_bonus", 0.03))
    s_penalty = float(er_cfg.get("strength_mismatch_penalty", 0.12))

    t0 = time.perf_counter()
    if args.catalog:
        raw_cat = json.loads(args.catalog.read_text(encoding="utf-8"))
        rows = raw_cat if isinstance(raw_cat, list) else raw_cat.get("drugs", [])
        records = [DrugRecord.from_dict(r) for r in rows]
        catalog = DrugCatalogIndex(records, lasa_pairs=lasa_pairs, inn_stems=inn_stems)
        print(f"Indexed {len(catalog):,} catalog drugs in {time.perf_counter() - t0:.2f}s")
    else:
        catalog = DrugCatalogIndex(build_default_catalog(), lasa_pairs=lasa_pairs, inn_stems=inn_stems)

    if args.eval_dataset:
        raw_cases = json.loads(args.eval_dataset.read_text(encoding="utf-8"))
        cases = [EvalCase(**c) for c in raw_cases]
    else:
        cases = build_default_eval_cases()

    t_grid = time.perf_counter()
    baseline_eval, ranked = run_grid_search(
        catalog,
        cases,
        strength_match_bonus=s_bonus,
        strength_mismatch_penalty=s_penalty,
        weights=weights,
    )
    grid_dt = time.perf_counter() - t_grid
    best = ranked[0]

    args.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.output_dir / "tuning_results.json"
    json_payload = {
        "catalog_size": len(catalog),
        "eval_case_count": len(cases),
        "evaluated_configs": len(ranked),
        "elapsed_seconds": round(grid_dt, 4),
        "baseline_m2_integration": baseline_eval,
        "best": best,
        "top_10": [
            {k: v for k, v in r.items() if k != "case_details"}
            for r in ranked[:10]
        ],
    }
    json_path.write_text(
        json.dumps(json_payload, indent=2, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )

    md_path = args.output_dir / "lasa_error_analysis.md"
    md_path.write_text(
        build_lasa_markdown(baseline_eval, ranked, len(catalog), len(cases), grid_dt),
        encoding="utf-8",
    )

    print("\n============= ENTITY RESOLUTION & LASA TUNING =============")
    print(f"Catalog / Cases         : {len(catalog):,} drugs / {len(cases)} eval cases")
    print(f"Evaluated configs       : {len(ranked)} (in {grid_dt:.2f}s)")
    print(
        f"Baseline (service.py)   : FAR={baseline_eval['false_auto_match_rate']*100:.2f}% | "
        f"LASA Catch={baseline_eval['lasa_catch_rate']*100:.2f}% | "
        f"Acc={baseline_eval['overall_status_accuracy']*100:.2f}%"
    )
    print(f"Best Safety Objective   : {best['safety_objective']:.4f}")
    print(f"False Auto-Match Rate   : {best['false_auto_match_rate']*100:.2f}% (target: 0.00%)")
    print(f"LASA Catch Rate         : {best['lasa_catch_rate']*100:.2f}% (target: 100.00%)")
    print(f"Valid Auto-Match Recall : {best['valid_auto_match_recall']*100:.2f}%")
    print(f"Overall Status Accuracy : {best['overall_status_accuracy']*100:.2f}%")
    print("Recommended thresholds  :")
    for k, v in best["params"].items():
        print(f"  - {k}: {v}")
    print(f"Saved JSON report to    : {json_path}")
    print(f"Saved MD report to      : {md_path}")
    print("===========================================================\n")

    if args.save_best_config:
        _write_best_config(args.save_best_config, best["params"], cfg_doc)
        print(f"Updated config written to: {args.save_best_config}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())