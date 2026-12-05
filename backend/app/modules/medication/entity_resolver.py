"""Entity Resolution, Fast In-Memory Catalog Index, & LASA (Look-Alike Sound-Alike)
Safety Guard for Module M2.

Drop-in module: backend/app/modules/medication/entity_resolver.py
Replaces full-catalog O(N) linear scans with an O(1)/trigram-shortlisted
`DrugCatalogIndex` while remaining 100% testable without a live PostgreSQL session.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

try:
    from backend.app.services.fuzzy_matcher import (
        SimilarityBreakdown,
        char_trigrams,
        clean_drug_name,
        compare_parsed_strengths,
        compare_strengths,
        compute_composite_similarity,
        extract_inn_stem,
        normalize_drug_core_name,
        parse_strength_values,
        phonetic_key,
        phonetic_similarity,
    )
    from backend.app.services.ocr.threshold_config import M2ThresholdSettings
except ImportError:  # pragma: no cover
    from app.services.fuzzy_matcher import (  # type: ignore
        SimilarityBreakdown,
        char_trigrams,
        clean_drug_name,
        compare_parsed_strengths,
        compare_strengths,
        compute_composite_similarity,
        extract_inn_stem,
        normalize_drug_core_name,
        parse_strength_values,
        phonetic_key,
        phonetic_similarity,
    )
    from app.services.ocr.threshold_config import M2ThresholdSettings  # type: ignore


_COMPACT_WS_RE = re.compile(r"\s+")
_LEADING_NUM_RE = re.compile(r"(\d+(?:[.,]\d+)?)")
_PAREN_SEGMENT_RE = re.compile(r"\(([^()]+)\)")


def _split_parenthesized_segments(raw_name: str) -> List[str]:
    """Extract inner brand/generic aliases and outer stem from 'Generic (Brand)' strings."""
    if "(" not in raw_name:
        return []
    inners = [m.group(1).strip() for m in _PAREN_SEGMENT_RE.finditer(raw_name) if m.group(1).strip()]
    if not inners:
        return []
    outer = _PAREN_SEGMENT_RE.sub(" ", raw_name)
    outer = _COMPACT_WS_RE.sub(" ", outer).strip(" -:,+")
    # Prefer the parenthesized brand first (most specific in BHYT 'Generic (Brand)' format), then outer
    parts: List[str] = []
    for seg in (*inners, outer):
        if seg and seg not in parts:
            parts.append(seg)
    return parts


@dataclass
class DrugCandidateRecord:
    """Normalized view of a `Drugs` ORM row or offline catalog entry."""

    drug_id: str
    brand_name: str
    normalized_brand_name: Optional[str] = None
    generic_name: Optional[str] = None
    strength: Optional[str] = None
    aliases: List[str] = field(default_factory=list)

    @classmethod
    def from_orm(cls, drug: Any) -> "DrugCandidateRecord":
        return cls(
            drug_id=str(getattr(drug, "id", getattr(drug, "drug_id", ""))),
            brand_name=str(getattr(drug, "brand_name", "") or ""),
            normalized_brand_name=getattr(drug, "normalized_brand_name", None),
            generic_name=getattr(drug, "generic_name", None),
            strength=getattr(drug, "strength", None),
            aliases=list(getattr(drug, "aliases", None) or []),
        )

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DrugCandidateRecord":
        return cls(
            drug_id=str(data.get("drug_id") or data.get("id") or ""),
            brand_name=str(data.get("brand_name") or ""),
            normalized_brand_name=data.get("normalized_brand_name"),
            generic_name=data.get("generic_name"),
            strength=data.get("strength"),
            aliases=list(data.get("aliases") or []),
        )

    def all_searchable_names(self) -> List[Tuple[str, str]]:
        """Return (label_type, name_str) pairs for scoring."""
        names: List[Tuple[str, str]] = []
        primary = self.normalized_brand_name or self.brand_name
        if primary:
            names.append(("brand", primary))
        if self.brand_name and self.brand_name != primary:
            names.append(("brand_raw", self.brand_name))
        if self.generic_name:
            names.append(("generic", self.generic_name))
        for alias in self.aliases:
            if alias:
                names.append(("alias", alias))
        return names

    def effective_strength(self) -> Optional[str]:
        if self.strength and parse_strength_values(self.strength):
            return self.strength
        parsed = parse_strength_values(self.brand_name)
        if parsed:
            return ", ".join(f"{val:g}{unit}" for val, unit in parsed)
        if self.strength and self.strength.strip().lower() not in {"", "-", "--", "null", "none", "n/a"}:
            return self.strength
        return None


@dataclass(frozen=True)
class _PreparedSearchTarget:
    field_label: str
    raw_target: str
    clean_target: str
    core_target: str


@dataclass(frozen=True)
class _PreparedDrug:
    record: DrugCandidateRecord
    targets: Tuple[_PreparedSearchTarget, ...]
    brand_core: str
    generic_core: str
    effective_strength_str: Optional[str]
    parsed_strength: Tuple[Tuple[float, str], ...]


def _prepare_drug(drug: DrugCandidateRecord) -> _PreparedDrug:
    targets: List[_PreparedSearchTarget] = []
    seen_pairs: Set[Tuple[str, str]] = set()
    for field_label, target_text in drug.all_searchable_names():
        t_clean = clean_drug_name(target_text, strip_diacritics=True)
        t_core = normalize_drug_core_name(target_text)
        if not t_clean and not t_core:
            continue
        key = (t_clean, t_core)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        targets.append(
            _PreparedSearchTarget(
                field_label=field_label,
                raw_target=target_text,
                clean_target=t_clean,
                core_target=t_core,
            )
        )

    eff_strength = drug.effective_strength()
    parsed_str = tuple(parse_strength_values(eff_strength)) if eff_strength else ()
    return _PreparedDrug(
        record=drug,
        targets=tuple(targets),
        brand_core=normalize_drug_core_name(drug.brand_name),
        generic_core=normalize_drug_core_name(drug.generic_name or ""),
        effective_strength_str=eff_strength,
        parsed_strength=parsed_str,
    )


class DrugCatalogIndex:
    """In-memory inverted index (exact + token + prefix + char-3gram + phonetic)
    enabling sub-millisecond candidate retrieval over 37k+ drug catalogs.
    """

    def __init__(self, records: Sequence[DrugCandidateRecord]) -> None:
        self.records: List[DrugCandidateRecord] = list(records)
        self.prepared: List[_PreparedDrug] = [_prepare_drug(r) for r in self.records]

        self.exact_map: Dict[str, List[int]] = defaultdict(list)
        self.token_map: Dict[str, List[int]] = defaultdict(list)
        self.prefix_map: Dict[str, List[int]] = defaultdict(list)
        self.trigram_map: Dict[str, List[int]] = defaultdict(list)
        self.phonetic_exact_map: Dict[str, List[int]] = defaultdict(list)
        self.phonetic_trigram_map: Dict[str, List[int]] = defaultdict(list)

        for idx, prep in enumerate(self.prepared):
            exact_keys: Set[str] = set()
            tokens: Set[str] = set()
            prefixes: Set[str] = set()
            trigrams: Set[str] = set()
            phonetics: Set[str] = set()
            phonetic_grams: Set[str] = set()

            for tgt in prep.targets:
                for s in (tgt.clean_target, tgt.core_target):
                    if not s:
                        continue
                    exact_keys.add(s)
                    if len(s) >= 3:
                        prefixes.add(s[:3])
                    trigrams.update(char_trigrams(s))
                    for tok in s.split():
                        if len(tok) >= 2:
                            tokens.add(tok)
                        if len(tok) >= 3:
                            prefixes.add(tok[:3])
                if tgt.core_target:
                    pk = phonetic_key(tgt.core_target)
                    if pk:
                        phonetics.add(pk)
                        phonetic_grams.update(char_trigrams(pk))

            for k in exact_keys:
                self.exact_map[k].append(idx)
            for tok in tokens:
                self.token_map[tok].append(idx)
            for pref in prefixes:
                self.prefix_map[pref].append(idx)
            for g in trigrams:
                self.trigram_map[g].append(idx)
            for pk in phonetics:
                self.phonetic_exact_map[pk].append(idx)
            for pg in phonetic_grams:
                self.phonetic_trigram_map[pg].append(idx)

        n_docs = max(len(self.prepared), 1)
        self._trigram_idf: Dict[str, float] = {
            g: 1.0 / math.log2(2.0 + len(postings))
            for g, postings in self.trigram_map.items()
        }
        self._max_posting_cutoff = min(2000, max(500, int(n_docs * 0.06)))

    def __len__(self) -> int:
        return len(self.records)

    def __iter__(self) -> Iterable[DrugCandidateRecord]:
        return iter(self.records)

    def __bool__(self) -> bool:
        return bool(self.records)

    def retrieve_prepared(
        self,
        raw_name: str,
        query_variants: Sequence[str],
        query_parsed_strength: Sequence[Tuple[float, str]] = (),
        lasa_index: Optional[Dict[str, Set[str]]] = None,
        shortlist_size: int = 50,
    ) -> List[_PreparedDrug]:
        """Return a high-recall shortlist of `_PreparedDrug` records for exact scoring."""
        if len(self.prepared) <= shortlist_size:
            return self.prepared

        q_clean = clean_drug_name(raw_name, strip_diacritics=True)
        q_core = normalize_drug_core_name(raw_name)
        if not q_clean and not q_core:
            return []

        exact_hits: Set[int] = set()
        for v in (q_clean, q_core, *query_variants):
            if v and v in self.exact_map:
                exact_hits.update(self.exact_map[v])

        # If hundreds of brands share the same generic name (e.g. Paracetamol), keep all
        # strength-matching entries + exact brand hits + a representative sample of others
        if len(exact_hits) > 30:
            prioritized: List[int] = []
            others: List[int] = []
            q_str_tuple = tuple(query_parsed_strength)
            for idx in sorted(exact_hits):
                p = self.prepared[idx]
                if (
                    p.brand_core == q_core
                    or (q_str_tuple and p.parsed_strength == q_str_tuple)
                ):
                    prioritized.append(idx)
                else:
                    others.append(idx)
            must_indices: Set[int] = set(prioritized[:30] + others[:15])
        else:
            must_indices = set(exact_hits)

        q_phonetic = phonetic_key(q_core or q_clean)
        if q_phonetic and q_phonetic in self.phonetic_exact_map:
            pho_hits = self.phonetic_exact_map[q_phonetic]
            if len(pho_hits) <= 80:
                must_indices.update(pho_hits)

        # Guarantee curated LASA counterparts in the catalog are always retrieved
        if lasa_index:
            lasa_terms: Set[str] = set()
            seed_cores = {q_core} if q_core else set()
            for idx in list(must_indices)[:20]:
                p = self.prepared[idx]
                if p.brand_core:
                    seed_cores.add(p.brand_core)
                if p.generic_core:
                    seed_cores.add(p.generic_core)
            for sc in seed_cores:
                if sc in lasa_index:
                    lasa_terms.update(lasa_index[sc])
                for tok in sc.split():
                    if tok in lasa_index:
                        lasa_terms.update(lasa_index[tok])
            for term in lasa_terms:
                if term in self.exact_map:
                    must_indices.update(self.exact_map[term])
                if term in self.token_map and len(self.token_map[term]) <= 60:
                    must_indices.update(self.token_map[term])

        scores: Dict[int, float] = defaultdict(float)

        # 1. Token & 3-char prefix boosts (include core tokens from parenthesized segments only,
        # never strength suffixes like '250mg' that would pull in unrelated same-dose drugs)
        paren_cores = [
            c
            for seg in _split_parenthesized_segments(raw_name)
            for c in (normalize_drug_core_name(seg),)
            if c
        ]
        variant_texts = [q_core or q_clean, *paren_cores]
        q_tokens = {
            t
            for vt in variant_texts
            for t in vt.split()
            if len(t) >= 2
        }
        for tok in q_tokens:
            postings = self.token_map.get(tok)
            if postings and len(postings) <= self._max_posting_cutoff:
                boost = 2.5 / math.log2(2.0 + len(postings))
                for idx in postings:
                    scores[idx] += boost
            if len(tok) >= 3:
                p_postings = self.prefix_map.get(tok[:3])
                if p_postings and len(p_postings) <= self._max_posting_cutoff:
                    p_boost = 1.2 / math.log2(2.0 + len(p_postings))
                    for idx in p_postings:
                        scores[idx] += p_boost

        # 2. Character 3-gram IDF accumulation
        q_grams: Set[str] = set(char_trigrams(q_core)) | set(char_trigrams(q_clean))
        for pc in paren_cores:
            q_grams.update(char_trigrams(pc))
        informative_grams = [
            g
            for g in q_grams
            if g in self.trigram_map and len(self.trigram_map[g]) <= self._max_posting_cutoff
        ]
        if not informative_grams:
            informative_grams = [g for g in q_grams if g in self.trigram_map]

        for g in informative_grams:
            w = self._trigram_idf[g]
            for idx in self.trigram_map[g]:
                scores[idx] += w

        # 3. Phonetic 3-gram Sound-Alike accumulation
        if q_phonetic:
            for pg in char_trigrams(q_phonetic):
                p_post = self.phonetic_trigram_map.get(pg)
                if p_post and len(p_post) <= self._max_posting_cutoff:
                    pw = 0.4 / math.log2(2.0 + len(p_post))
                    for idx in p_post:
                        scores[idx] += pw

        ranked_indices = sorted(scores.keys(), key=lambda i: scores[i], reverse=True)
        chosen: List[_PreparedDrug] = [self.prepared[i] for i in sorted(must_indices)]
        seen = set(must_indices)
        for idx in ranked_indices:
            if idx not in seen:
                seen.add(idx)
                chosen.append(self.prepared[idx])
                if len(chosen) >= max(shortlist_size, len(must_indices) + 25):
                    break
        return chosen


# Bounded cache so repeated `resolver.resolve(..., catalog_list)` calls reuse the index
_AUTO_INDEX_CACHE: Dict[Tuple[int, int, str, str], DrugCatalogIndex] = {}
_AUTO_INDEX_MAX = 8


def ensure_catalog_index(
    candidates: Union[Sequence[DrugCandidateRecord], DrugCatalogIndex],
) -> DrugCatalogIndex:
    """Return `candidates` if already a `DrugCatalogIndex`, else build/reuse cached index."""
    if isinstance(candidates, DrugCatalogIndex):
        return candidates
    n = len(candidates)
    if n == 0:
        return DrugCatalogIndex([])
    cache_key = (
        id(candidates),
        n,
        candidates[0].drug_id,
        candidates[-1].drug_id,
    )
    cached = _AUTO_INDEX_CACHE.get(cache_key)
    if cached is not None and cached.records[0] is candidates[0]:
        return cached
    if len(_AUTO_INDEX_CACHE) >= _AUTO_INDEX_MAX:
        _AUTO_INDEX_CACHE.clear()
    built = DrugCatalogIndex(candidates)
    _AUTO_INDEX_CACHE[cache_key] = built
    return built


@dataclass
class ScoredCandidate:
    """Candidate drug with multi-signal score and strength compatibility."""

    drug: DrugCandidateRecord
    final_score: float
    raw_similarity: float
    matched_field: str
    matched_target: str
    breakdown: SimilarityBreakdown
    strength_status: str  # MATCH | MISMATCH | UNKNOWN

    def _field_priority(self) -> int:
        if self.matched_field == "brand":
            return 4
        if self.matched_field == "brand_raw":
            return 3
        if self.matched_field == "brand_core":
            return 2
        if self.matched_field == "generic":
            return 1
        return 0

    def to_dto_dict(self) -> Dict[str, Any]:
        return {
            "drug_id": self.drug.drug_id,
            "brand_name": self.drug.brand_name,
            "generic_name": self.drug.generic_name,
            "strength": self.drug.effective_strength(),
            "score": round(self.final_score, 4),
            "raw_similarity": round(self.raw_similarity, 4),
            "matched_field": self.matched_field,
            "first_char_match": self.breakdown.first_char_match,
            "phonetic_score": self.breakdown.phonetic,
            "strength_status": self.strength_status,
            "shared_inn_stem": self.breakdown.shared_inn_stem,
        }


@dataclass
class LasaAssessment:
    """Output of the LASA Rule evaluation for a resolved medication item."""

    is_lasa_risk: bool
    reasons: List[str] = field(default_factory=list)
    confusable_drug_ids: List[str] = field(default_factory=list)
    confusable_pairs_triggered: List[Tuple[str, str]] = field(default_factory=list)
    top1_top2_margin: Optional[float] = None


@dataclass
class EntityResolutionOutcome:
    """Complete resolution output ready for OcrJobItems persistence and audit."""

    resolution_status: str  # MATCHED | AMBIGUOUS | UNRESOLVED_DRUG
    candidate_drug_id: Optional[str]
    best_score: float
    lasa: LasaAssessment
    candidates: List[ScoredCandidate] = field(default_factory=list)
    downgrade_reasons: List[str] = field(default_factory=list)

    def to_service_tuple(
        self,
    ) -> Tuple[Optional[str], str, List[Dict[str, Any]], Dict[str, Any]]:
        """Return (candidate_drug_id, resolution_status, candidates_dto, lasa_meta)."""
        candidates_dto = [c.to_dto_dict() for c in self.candidates]
        lasa_meta = {
            "lasa_warning": self.lasa.is_lasa_risk,
            "lasa_reasons": self.lasa.reasons,
            "lasa_confusable_drug_ids": self.lasa.confusable_drug_ids,
            "lasa_pairs_triggered": [list(p) for p in self.lasa.confusable_pairs_triggered],
            "top1_top2_margin": (
                round(self.lasa.top1_top2_margin, 4)
                if self.lasa.top1_top2_margin is not None
                else None
            ),
            "downgrade_reasons": self.downgrade_reasons,
        }
        return self.candidate_drug_id, self.resolution_status, candidates_dto, lasa_meta


class DrugEntityResolver:
    """Configurable Entity Resolution engine with LASA safety guardrails."""

    def __init__(self, settings: Optional[M2ThresholdSettings] = None) -> None:
        self.settings = settings or M2ThresholdSettings.load()
        self._lasa_index: Dict[str, Set[str]] = self._build_lasa_index()
        self._weights = self.settings.entity_resolution.weights.normalized()
        self._stems = tuple(self.settings.lasa_rule.inn_stems)
        self._resolve_cache: Dict[Tuple[int, str, Optional[str]], EntityResolutionOutcome] = {}

    def _build_lasa_index(self) -> Dict[str, Set[str]]:
        index: Dict[str, Set[str]] = {}
        for a, b in self.settings.lasa_rule.confusable_pairs:
            na = normalize_drug_core_name(a)
            nb = normalize_drug_core_name(b)
            if not na or not nb:
                continue
            index.setdefault(na, set()).add(nb)
            index.setdefault(nb, set()).add(na)
        return index

    @staticmethod
    def build_query_variants(raw_name: str, raw_strength: Optional[str] = None) -> List[str]:
        """Generate normalized query variants matching VitaP service.py conventions."""
        variants: List[str] = []

        def _add(val: str) -> None:
            if val and val not in variants:
                variants.append(val)

        segments = [raw_name, *_split_parenthesized_segments(raw_name)]
        clean_str = raw_strength.strip() if raw_strength else ""
        compact_str = _COMPACT_WS_RE.sub("", clean_str) if clean_str else ""
        num_match = _LEADING_NUM_RE.match(compact_str) if compact_str else None
        num_prefix = num_match.group(1) if num_match else ""
        num_clean = clean_drug_name(num_prefix, strip_diacritics=True) if num_prefix else ""

        for seg in segments:
            base = clean_drug_name(seg, strip_diacritics=True)
            core = normalize_drug_core_name(seg)
            _add(base)
            _add(core)

            cores_for_suffix = [core]
            # De-glue trailing strength number only when verified by `raw_strength`
            # (e.g. 'KAVASDIN5' + '5mg' -> 'kavasdin 5' / 'kavasdin', while 'Paracetamo1' + '500mg' is untouched).
            if (
                num_clean
                and core
                and len(core) > len(num_clean) + 2
                and core.endswith(num_clean)
                and core[-len(num_clean) - 1].isalpha()
            ):
                stem = core[: -len(num_clean)].strip()
                if stem:
                    _add(f"{stem} {num_clean}")
                    _add(stem)
                    cores_for_suffix.append(stem)

            if raw_strength:
                for c_stem in cores_for_suffix:
                    if not c_stem:
                        continue
                    for suffix in (clean_str, compact_str, num_prefix):
                        if suffix:
                            _add(clean_drug_name(f"{c_stem} {suffix}", strip_diacritics=True))

        return variants

    def _score_prepared_drug(
        self,
        query_core: str,
        query_variants: Sequence[str],
        query_parsed_strength: Sequence[Tuple[float, str]],
        prep: _PreparedDrug,
    ) -> Optional[ScoredCandidate]:
        er_cfg = self.settings.entity_resolution
        best_breakdown: Optional[SimilarityBreakdown] = None
        best_field = ""
        best_target = ""

        evaluated_pairs: Set[Tuple[str, str]] = set()
        for tgt in prep.targets:
            t_variants = (
                (tgt.clean_target, tgt.core_target)
                if tgt.core_target and tgt.core_target != tgt.clean_target
                else (tgt.clean_target,)
            )
            for tv in t_variants:
                if not tv:
                    continue
                for qv in query_variants:
                    pair = (qv, tv)
                    if pair in evaluated_pairs:
                        continue
                    evaluated_pairs.add(pair)
                    bd = compute_composite_similarity(
                        qv, tv, weights=self._weights, inn_stems=self._stems
                    )
                    if best_breakdown is None or bd.composite > best_breakdown.composite:
                        best_breakdown = bd
                        best_field = (
                            tgt.field_label
                            if tv == tgt.clean_target
                            else f"{tgt.field_label}_core"
                        )
                        best_target = tgt.raw_target

            if query_core and tgt.core_target:
                core_pair = (query_core, tgt.core_target)
                if core_pair not in evaluated_pairs:
                    evaluated_pairs.add(core_pair)
                    bd_core = compute_composite_similarity(
                        query_core, tgt.core_target, weights=self._weights, inn_stems=self._stems
                    )
                    if best_breakdown is None or bd_core.composite > best_breakdown.composite:
                        best_breakdown = bd_core
                        best_field = f"{tgt.field_label}_core"
                        best_target = tgt.raw_target

        if best_breakdown is None:
            return None

        strength_status = compare_parsed_strengths(query_parsed_strength, prep.parsed_strength)
        adjusted = best_breakdown.composite
        if strength_status == "MATCH":
            adjusted = min(1.0, adjusted + er_cfg.strength_match_bonus)
        elif strength_status == "MISMATCH":
            # Penalize conflicting strengths so exact/correct strength wins and auto-match
            # is blocked, while keeping look-alike names (>= ambiguous/candidate floor)
            # visible as AMBIGUOUS warnings for pharmacist review instead of hiding them.
            floor = min(
                best_breakdown.composite,
                max(er_cfg.ambiguous_threshold, er_cfg.candidate_min_score),
            )
            adjusted = max(floor, adjusted - er_cfg.strength_mismatch_penalty)

        return ScoredCandidate(
            drug=prep.record,
            final_score=round(adjusted, 4),
            raw_similarity=best_breakdown.composite,
            matched_field=best_field,
            matched_target=best_target,
            breakdown=best_breakdown,
            strength_status=strength_status,
        )

    def _score_single_drug(
        self,
        raw_name: str,
        raw_strength: Optional[str],
        query_variants: Sequence[str],
        drug: DrugCandidateRecord,
    ) -> Optional[ScoredCandidate]:
        query_core = normalize_drug_core_name(raw_name)
        query_parsed_str = parse_strength_values(raw_strength or raw_name)
        return self._score_prepared_drug(
            query_core, query_variants, query_parsed_str, _prepare_drug(drug)
        )

    def _is_curated_lasa_name(self, name: str) -> Set[str]:
        """Return known LASA confusable counterparts if `name` matches a curated LASA entry."""
        core = normalize_drug_core_name(name)
        if not core:
            return set()
        matches: Set[str] = set()
        if core in self._lasa_index:
            matches.update(self._lasa_index[core])
        for tok in core.split():
            if tok in self._lasa_index:
                matches.update(self._lasa_index[tok])
        return matches

    @staticmethod
    def _is_distinct_clinical_drug(a: DrugCandidateRecord, b: DrugCandidateRecord) -> bool:
        if a.drug_id == b.drug_id:
            return False
        ga = normalize_drug_core_name(a.generic_name or "")
        gb = normalize_drug_core_name(b.generic_name or "")
        if ga and gb and ga == gb:
            if compare_strengths(a.effective_strength(), b.effective_strength()) == "MISMATCH":
                return True
            return False
        return True

    def assess_lasa(
        self,
        raw_name: str,
        ranked_candidates: Sequence[ScoredCandidate],
    ) -> LasaAssessment:
        """Evaluate whether the top resolution carries LASA confusion risk."""
        lasa_cfg = self.settings.lasa_rule
        if not lasa_cfg.enabled or not ranked_candidates:
            return LasaAssessment(is_lasa_risk=False)

        top1 = ranked_candidates[0]
        reasons: List[str] = []
        confusable_ids: List[str] = []
        triggered_pairs: List[Tuple[str, str]] = []

        top1_gen = normalize_drug_core_name(top1.drug.generic_name or "")
        top1_brand = normalize_drug_core_name(top1.drug.brand_name)

        top2_distinct: Optional[ScoredCandidate] = None
        top2_diff_drug: Optional[ScoredCandidate] = None
        for cand in ranked_candidates[1:]:
            if self._is_distinct_clinical_drug(top1.drug, cand.drug):
                if top2_distinct is None:
                    top2_distinct = cand
                cand_gen = normalize_drug_core_name(cand.drug.generic_name or "")
                cand_brand = normalize_drug_core_name(cand.drug.brand_name)
                same_active = bool(top1_gen and cand_gen and top1_gen == cand_gen) or (
                    not top1_gen and not cand_gen and top1_brand == cand_brand
                )
                if not same_active:
                    top2_diff_drug = cand
                    break

        margin: Optional[float] = (
            round(top1.final_score - top2_distinct.final_score, 4)
            if top2_distinct is not None
            else None
        )

        # Rule 1: Curated LASA registry match on query or top-1 drug
        query_core = normalize_drug_core_name(raw_name)
        query_cores = {
            c
            for c in (
                query_core,
                *(normalize_drug_core_name(seg) for seg in _split_parenthesized_segments(raw_name)),
            )
            if c
        }
        top1_names = [
            normalize_drug_core_name(top1.drug.brand_name),
            normalize_drug_core_name(top1.drug.generic_name or ""),
        ]
        query_counterparts = self._is_curated_lasa_name(raw_name)
        top1_counterparts: Set[str] = set()
        for nm in top1_names:
            top1_counterparts.update(self._is_curated_lasa_name(nm))

        if query_counterparts or top1_counterparts:
            exact_self_match = bool(query_cores.intersection(top1_names))
            if not exact_self_match:
                for nm in top1_names:
                    if nm and (
                        nm in query_counterparts
                        or any(tok in query_counterparts for tok in nm.split())
                    ):
                        reasons.append(f"curated_lasa_query_vs_top1:{query_core}->{nm}")
                        triggered_pairs.append((query_core, nm))
                        confusable_ids.append(top1.drug.drug_id)

            for cand in ranked_candidates[1:]:
                if not self._is_distinct_clinical_drug(top1.drug, cand.drug):
                    continue
                cand_names = [
                    normalize_drug_core_name(cand.drug.brand_name),
                    normalize_drug_core_name(cand.drug.generic_name or ""),
                ]
                for cnm in cand_names:
                    if cnm and (
                        cnm in top1_counterparts
                        or any(tok in top1_counterparts for tok in cnm.split())
                    ):
                        reasons.append(
                            f"curated_lasa_candidate_collision:{top1.drug.brand_name}<->{cand.drug.brand_name}"
                        )
                        triggered_pairs.append((top1.drug.brand_name, cand.drug.brand_name))
                        if cand.drug.drug_id not in confusable_ids:
                            confusable_ids.append(cand.drug.drug_id)

            if not reasons and top1.raw_similarity < lasa_cfg.lasa_strict_match_threshold:
                reasons.append(f"curated_lasa_high_alert_drug:{top1.drug.brand_name}")

        # Rule 2: Algorithmic LASA collision with a distinct candidate
        if top2_distinct is not None and margin is not None and margin < lasa_cfg.lasa_min_top2_margin:
            reasons.append(
                f"narrow_top2_margin:{margin:.4f}<{lasa_cfg.lasa_min_top2_margin:.4f}"
            )
            if top2_distinct.drug.drug_id not in confusable_ids:
                confusable_ids.append(top2_distinct.drug.drug_id)

        if top2_diff_drug is not None:
            if top2_diff_drug.raw_similarity >= lasa_cfg.lasa_candidate_similarity_threshold:
                reasons.append(
                    f"high_similarity_rival:{top2_diff_drug.drug.brand_name}({top2_diff_drug.raw_similarity:.3f})"
                )
                if top2_diff_drug.drug.drug_id not in confusable_ids:
                    confusable_ids.append(top2_diff_drug.drug.drug_id)

            pair_phonetic = phonetic_similarity(
                top1.drug.brand_name, top2_diff_drug.drug.brand_name
            )
            if (
                pair_phonetic >= lasa_cfg.lasa_phonetic_threshold
                and top2_diff_drug.raw_similarity
                >= self.settings.entity_resolution.ambiguous_threshold
            ):
                reasons.append(
                    f"sound_alike_collision:{top1.drug.brand_name}<->{top2_diff_drug.drug.brand_name}({pair_phonetic:.3f})"
                )
                if top2_diff_drug.drug.drug_id not in confusable_ids:
                    confusable_ids.append(top2_diff_drug.drug.drug_id)

            s1 = extract_inn_stem(top1.drug.brand_name, self._stems) or extract_inn_stem(
                top1.drug.generic_name or "", self._stems
            )
            s2 = extract_inn_stem(top2_diff_drug.drug.brand_name, self._stems) or extract_inn_stem(
                top2_diff_drug.drug.generic_name or "", self._stems
            )
            if (
                s1
                and s1 == s2
                and top2_diff_drug.raw_similarity >= lasa_cfg.lasa_shared_stem_similarity_threshold
            ):
                reasons.append(f"shared_inn_stem_collision:{s1}")
                if top2_diff_drug.drug.drug_id not in confusable_ids:
                    confusable_ids.append(top2_diff_drug.drug.drug_id)

        # Rule 3: Query vs Top-1 shares an INN stem but isn't near-exact
        if (
            top1.breakdown.shared_inn_stem
            and top1.raw_similarity < lasa_cfg.lasa_strict_match_threshold
            and top1.raw_similarity >= lasa_cfg.lasa_shared_stem_similarity_threshold
        ):
            reasons.append(
                f"shared_inn_stem_imperfect_match:{top1.breakdown.shared_inn_stem}({top1.raw_similarity:.3f})"
            )

        return LasaAssessment(
            is_lasa_risk=bool(reasons),
            reasons=reasons,
            confusable_drug_ids=confusable_ids,
            confusable_pairs_triggered=triggered_pairs,
            top1_top2_margin=margin,
        )

    def score_candidates(
        self,
        raw_name: str,
        raw_strength: Optional[str],
        candidates: Union[Sequence[DrugCandidateRecord], DrugCatalogIndex],
    ) -> List[ScoredCandidate]:
        """Shortlist (via `DrugCatalogIndex` when catalog > 90) and score candidates."""
        if not raw_name or not raw_name.strip() or not candidates:
            return []

        query_variants = self.build_query_variants(raw_name, raw_strength)
        query_core = normalize_drug_core_name(raw_name)
        query_parsed_str = parse_strength_values(raw_strength or raw_name)

        if isinstance(candidates, DrugCatalogIndex) or len(candidates) > 50:
            idx = ensure_catalog_index(candidates)
            prepared_shortlist = idx.retrieve_prepared(
                raw_name=raw_name,
                query_variants=query_variants,
                query_parsed_strength=query_parsed_str,
                lasa_index=self._lasa_index,
                shortlist_size=50,
            )
        else:
            prepared_shortlist = [_prepare_drug(d) for d in candidates]

        scored: List[ScoredCandidate] = []
        for prep in prepared_shortlist:
            sc = self._score_prepared_drug(
                query_core, query_variants, query_parsed_str, prep
            )
            if sc is not None:
                scored.append(sc)

        scored.sort(
            key=lambda item: (item.final_score, item.raw_similarity, item._field_priority()),
            reverse=True,
        )
        return scored

    def resolve_from_scored(
        self,
        raw_name: str,
        raw_strength: Optional[str],
        scored: Sequence[ScoredCandidate],
    ) -> EntityResolutionOutcome:
        """Apply threshold & LASA safety rules onto pre-scored candidates."""
        if not raw_name or not raw_name.strip() or not scored:
            return EntityResolutionOutcome(
                resolution_status="UNRESOLVED_DRUG",
                candidate_drug_id=None,
                best_score=0.0,
                lasa=LasaAssessment(is_lasa_risk=False),
                candidates=[],
            )

        er_cfg = self.settings.entity_resolution
        lasa_cfg = self.settings.lasa_rule

        # Re-adjust strength mismatch floor dynamically if ambiguous_threshold changed in tuning
        adjusted_scored: List[ScoredCandidate] = []
        for sc in scored:
            if sc.strength_status == "MISMATCH":
                floor = min(
                    sc.raw_similarity,
                    max(er_cfg.ambiguous_threshold, er_cfg.candidate_min_score),
                )
                new_final = round(
                    max(floor, sc.raw_similarity - er_cfg.strength_mismatch_penalty), 4
                )
                if new_final != sc.final_score:
                    sc = ScoredCandidate(
                        drug=sc.drug,
                        final_score=new_final,
                        raw_similarity=sc.raw_similarity,
                        matched_field=sc.matched_field,
                        matched_target=sc.matched_target,
                        breakdown=sc.breakdown,
                        strength_status=sc.strength_status,
                    )
            adjusted_scored.append(sc)

        adjusted_scored.sort(
            key=lambda item: (item.final_score, item.raw_similarity, item._field_priority()),
            reverse=True,
        )
        all_above_floor = [
            c for c in adjusted_scored if c.final_score >= er_cfg.candidate_min_score
        ]
        filtered = all_above_floor[: er_cfg.max_candidates]

        top1 = adjusted_scored[0]
        # Pass all candidates above candidate_min_score (not just [:max_candidates]) so
        # duplicate manufacturer rows of top-1 never hide a distinct LASA rival at rank > 5.
        lasa = self.assess_lasa(raw_name, all_above_floor or adjusted_scored[: er_cfg.max_candidates])
        downgrade_reasons: List[str] = []

        if top1.final_score < er_cfg.ambiguous_threshold:
            return EntityResolutionOutcome(
                resolution_status="UNRESOLVED_DRUG",
                candidate_drug_id=None,
                best_score=top1.final_score,
                lasa=lasa,
                candidates=filtered,
                downgrade_reasons=["score_below_ambiguous_threshold"],
            )

        can_auto_match = True

        # Guard A: Strength conflict (including unverified '--' catalog strength when query
        # specifies a strength that conflicts with known strengths of the same core drug)
        if er_cfg.block_auto_match_on_strength_conflict:
            if top1.strength_status == "MISMATCH":
                can_auto_match = False
                downgrade_reasons.append("strength_conflict")
            elif top1.strength_status == "UNKNOWN" and parse_strength_values(raw_strength or ""):
                q_num_m = _LEADING_NUM_RE.search((raw_strength or "").strip())
                q_num_tok = q_num_m.group(1).replace(",", ".") if q_num_m else ""
                brand_nums = {
                    m.group(1).replace(",", ".")
                    for m in _LEADING_NUM_RE.finditer(top1.drug.brand_name or "")
                }
                top1_core = normalize_drug_core_name(top1.drug.brand_name)
                has_same_drug_mismatch = any(
                    c.strength_status == "MISMATCH"
                    and normalize_drug_core_name(c.drug.brand_name) == top1_core
                    for c in all_above_floor[1:]
                )
                if has_same_drug_mismatch and (not q_num_tok or q_num_tok not in brand_nums):
                    can_auto_match = False
                    downgrade_reasons.append("unverified_strength_with_known_conflict")

        # Guard B: First character mismatch
        if not top1.breakdown.first_char_match:
            if lasa.is_lasa_risk and lasa_cfg.require_exact_first_char:
                can_auto_match = False
                downgrade_reasons.append("lasa_first_char_mismatch")
            elif top1.final_score < er_cfg.override_first_char_threshold:
                can_auto_match = False
                downgrade_reasons.append("first_char_mismatch")

        # Guard C: Direct curated LASA query-vs-top1 mismatch
        if any(r.startswith("curated_lasa_query_vs_top1:") for r in lasa.reasons):
            can_auto_match = False
            downgrade_reasons.append("curated_lasa_direct_mismatch")

        # Guard D: Threshold & margin checks (stricter when LASA risk is active)
        if lasa.is_lasa_risk and lasa_cfg.enabled:
            if top1.final_score < lasa_cfg.lasa_strict_match_threshold:
                can_auto_match = False
                downgrade_reasons.append(
                    f"lasa_below_strict_threshold:{top1.final_score:.4f}<{lasa_cfg.lasa_strict_match_threshold:.4f}"
                )
            if (
                lasa.top1_top2_margin is not None
                and lasa.top1_top2_margin < lasa_cfg.lasa_min_top2_margin
            ):
                can_auto_match = False
                downgrade_reasons.append(
                    f"lasa_margin_too_small:{lasa.top1_top2_margin:.4f}<{lasa_cfg.lasa_min_top2_margin:.4f}"
                )
            query_has_strength = bool(parse_strength_values(raw_strength or raw_name))
            if (
                lasa_cfg.require_strength_match_for_lasa
                and query_has_strength
                and top1.strength_status != "MATCH"
            ):
                can_auto_match = False
                downgrade_reasons.append("lasa_strength_not_confirmed")
        else:
            if top1.final_score < er_cfg.match_threshold:
                can_auto_match = False
                downgrade_reasons.append(
                    f"below_match_threshold:{top1.final_score:.4f}<{er_cfg.match_threshold:.4f}"
                )
            if (
                lasa.top1_top2_margin is not None
                and lasa.top1_top2_margin < er_cfg.min_top2_margin
            ):
                can_auto_match = False
                downgrade_reasons.append(
                    f"narrow_margin:{lasa.top1_top2_margin:.4f}<{er_cfg.min_top2_margin:.4f}"
                )

        if can_auto_match:
            return EntityResolutionOutcome(
                resolution_status="MATCHED",
                candidate_drug_id=top1.drug.drug_id,
                best_score=top1.final_score,
                lasa=lasa,
                candidates=filtered,
                downgrade_reasons=[],
            )

        return EntityResolutionOutcome(
            resolution_status="AMBIGUOUS",
            candidate_drug_id=None,
            best_score=top1.final_score,
            lasa=lasa,
            candidates=filtered,
            downgrade_reasons=downgrade_reasons,
        )

    def resolve(
        self,
        raw_name: str,
        raw_strength: Optional[str],
        candidates: Union[Sequence[DrugCandidateRecord], DrugCatalogIndex],
    ) -> EntityResolutionOutcome:
        """Resolve an extracted medication against candidate catalog records or index."""
        if isinstance(candidates, DrugCatalogIndex) or len(candidates) > 50:
            idx = ensure_catalog_index(candidates)
            cache_key = (id(idx), raw_name, raw_strength)
            cached = self._resolve_cache.get(cache_key)
            if cached is not None:
                return cached
            scored = self.score_candidates(raw_name, raw_strength, idx)
            outcome = self.resolve_from_scored(raw_name, raw_strength, scored)
            if len(self._resolve_cache) >= 8192:
                self._resolve_cache.clear()
            self._resolve_cache[cache_key] = outcome
            return outcome

        scored = self.score_candidates(raw_name, raw_strength, candidates)
        return self.resolve_from_scored(raw_name, raw_strength, scored)
