"""Enhanced fuzzy matching, strength normalization, phonetic encoding, character
trigram indexing helpers, and INN stem utilities for VitaP Module M2 Drug Entity
Resolution & LASA Detection.

Backward-compatible with both:
  - `match_drug_name(query: str, db: Session, limit: int = 5) -> FuzzyMatchResult`
  - `match_drug_name(raw_name: str, catalog_names: Iterable[str], ...) -> Dict`
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from pydantic import BaseModel, Field
from sqlalchemy import func, or_

try:
    from backend.app.services.ocr.threshold_config import (
        DEFAULT_INN_STEMS,
        SimilarityWeights,
    )
except ImportError:  # pragma: no cover - fallback when imported via app.*
    try:
        from app.services.ocr.threshold_config import (  # type: ignore
            DEFAULT_INN_STEMS,
            SimilarityWeights,
        )
    except ImportError:
        DEFAULT_INN_STEMS = [
            "pril", "sartan", "statin", "olol", "dipine", "dipin",
            "prazole", "prazol", "cillin", "cilin", "mycin", "micin",
            "floxacin", "conazole", "conazol", "tidine", "tidin",
            "zepam", "zolam", "gliptin", "gliflozin", "cycline", "cyclin",
            "xim", "xime", "cef",
        ]
        SimilarityWeights = None  # type: ignore


LEADING_ITEM_INDEX_RE = re.compile(r"^\s*\d+\s*[\)\.\-:]\s*")
NON_WORD_RE = re.compile(r"[^\w\s]")
MULTI_SPACE_RE = re.compile(r"\s+")
STRENGTH_PUNCT_RE = re.compile(r"[\+\/,;\-]+")
PACK_COUNT_RE = re.compile(r"\b\d+\s*['’]\s*s\b", flags=re.IGNORECASE)
DOSAGE_FORM_NOISE_RE = re.compile(
    r"\b(vien nen|vien nang|vien bao phim|vien sui|ong tiem|goi bot|chai|lo|tuyp|hop|vien|"
    r"tablets|tablet|tabs|tab|capsules|capsule|caps|cap)\b",
    flags=re.IGNORECASE,
)
STRENGTH_TOKEN_RE = re.compile(
    r"(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>mg|mcg|ug|µg|g|gr|gam|ml|l|iu|ui|%)(?!\w)",
    flags=re.IGNORECASE,
)
PHONETIC_SOFT_C_RE = re.compile(r"c(?=[eiy])")
PHONETIC_DUP_CHAR_RE = re.compile(r"(.)\1+")
PHONETIC_VOWELS_RE = re.compile(r"[aeiou]+")

_DEFAULT_SORTED_STEMS: Tuple[str, ...] = tuple(
    sorted((s.lower() for s in DEFAULT_INN_STEMS), key=len, reverse=True)
)
_DEFAULT_WEIGHTS_TUPLE: Tuple[float, float, float, float] = (0.35, 0.35, 0.20, 0.10)


class MatchCandidate(BaseModel):
    drug_id: Union[int, str]
    name: str
    is_brand: bool
    score: float


class FuzzyMatchResult(BaseModel):
    raw_query: str
    best_match_id: Optional[Union[int, str]] = None
    best_match_name: Optional[str] = None
    is_brand: bool = True
    confidence: float = 0.0
    match_status: str = "UNMATCHED"  # EXACT_MATCH | FUZZY_MATCH | UNMATCHED
    candidates: List[MatchCandidate] = Field(default_factory=list)


@lru_cache(maxsize=65536)
def strip_vietnamese_diacritics(text: str) -> str:
    """Remove Vietnamese diacritics cleanly (including đ -> d, Đ -> D)."""
    if not text:
        return ""
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


@lru_cache(maxsize=65536)
def clean_drug_name(text: str, strip_diacritics: bool = False) -> str:
    """Normalize a drug string for matching (backward-compatible signature)."""
    if not text:
        return ""
    cleaned = LEADING_ITEM_INDEX_RE.sub("", text.strip())
    if strip_diacritics:
        cleaned = strip_vietnamese_diacritics(cleaned)
    cleaned = cleaned.lower()
    cleaned = NON_WORD_RE.sub(" ", cleaned)
    cleaned = MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return cleaned


@lru_cache(maxsize=65536)
def strip_strength_from_name(text: str) -> str:
    """Remove dosage strength tokens (e.g. '5mg', '0,5g', '150mg+20mg') from a drug name."""
    if not text:
        return ""
    without_strength = STRENGTH_TOKEN_RE.sub(" ", text)
    without_strength = STRENGTH_PUNCT_RE.sub(" ", without_strength)
    without_strength = MULTI_SPACE_RE.sub(" ", without_strength).strip()
    return without_strength


@lru_cache(maxsize=65536)
def normalize_drug_core_name(text: str) -> str:
    """Return diacritic-free, strength-free, dosage-form-free core drug name."""
    if not text:
        return ""
    step1 = LEADING_ITEM_INDEX_RE.sub("", text)
    step1 = PACK_COUNT_RE.sub(" ", step1)
    step2 = strip_strength_from_name(step1)
    step3 = strip_vietnamese_diacritics(step2).lower()
    step3 = NON_WORD_RE.sub(" ", step3)
    step3 = DOSAGE_FORM_NOISE_RE.sub(" ", step3)
    step3 = MULTI_SPACE_RE.sub(" ", step3).strip()
    return step3


@lru_cache(maxsize=65536)
def char_trigrams(text: str) -> Tuple[str, ...]:
    """Return sorted unique character 3-grams with pg_trgm-style boundary padding."""
    if not text:
        return ()
    compact = MULTI_SPACE_RE.sub(" ", text.strip().lower())
    if not compact:
        return ()
    padded = f"  {compact} "
    if len(padded) < 3:
        return (padded,)
    grams = {padded[i : i + 3] for i in range(len(padded) - 2)}
    return tuple(sorted(grams))


@lru_cache(maxsize=65536)
def _parse_strength_values_cached(text: str) -> Tuple[Tuple[float, str], ...]:
    if not text:
        return ()
    results: List[Tuple[float, str]] = []
    for match in STRENGTH_TOKEN_RE.finditer(text):
        raw_val = match.group("value").replace(",", ".")
        raw_unit = match.group("unit").lower()
        try:
            value = float(raw_val)
        except ValueError:
            continue

        if raw_unit in {"g", "gr", "gam"}:
            value *= 1000.0
            unit = "mg"
        elif raw_unit in {"mcg", "ug", "µg"}:
            value /= 1000.0
            unit = "mg"
        elif raw_unit == "l":
            value *= 1000.0
            unit = "ml"
        elif raw_unit == "ui":
            unit = "iu"
        else:
            unit = raw_unit

        results.append((round(value, 4), unit))

    return tuple(sorted(set(results)))


def parse_strength_values(text: Optional[str]) -> List[Tuple[float, str]]:
    """Extract and canonicalize strength values into base units.

    Examples:
      '0,5g' -> [(500.0, 'mg')]
      '5MG' -> [(5.0, 'mg')]
      '150mg+20mg' -> [(20.0, 'mg'), (150.0, 'mg')]
      '500mcg' -> [(0.5, 'mg')]
    """
    if not text:
        return []
    return list(_parse_strength_values_cached(text))


def compare_parsed_strengths(
    s1: Sequence[Tuple[float, str]],
    s2: Sequence[Tuple[float, str]],
    rel_tol: float = 0.01,
) -> str:
    """Compare pre-parsed canonical strength tuples without re-running regex."""
    if not s1 or not s2:
        return "UNKNOWN"
    if len(s1) != len(s2):
        return "MISMATCH"
    for (v1, u1), (v2, u2) in zip(s1, s2):
        if u1 != u2:
            return "MISMATCH"
        denom = max(abs(v1), abs(v2), 1e-9)
        if abs(v1 - v2) / denom > rel_tol:
            return "MISMATCH"
    return "MATCH"


def compare_strengths(
    extracted_strength: Optional[str],
    catalog_strength: Optional[str],
    rel_tol: float = 0.01,
) -> str:
    """Compare extracted strength against catalog strength.

    Returns:
      - 'MATCH': both specify strengths and all canonical values match
      - 'MISMATCH': both specify strengths and values/units conflict
      - 'UNKNOWN': either side lacks parseable strength information
    """
    if not extracted_strength or not catalog_strength:
        return "UNKNOWN"
    s1 = _parse_strength_values_cached(extracted_strength)
    s2 = _parse_strength_values_cached(catalog_strength)
    return compare_parsed_strengths(s1, s2, rel_tol=rel_tol)


def damerau_levenshtein_distance(s1: str, s2: str) -> int:
    """Optimal String Alignment (restricted Damerau-Levenshtein) distance using O(min(N,M)) memory."""
    if s1 == s2:
        return 0
    if len(s1) < len(s2):
        s1, s2 = s2, s1
    len1, len2 = len(s1), len(s2)
    if len2 == 0:
        return len1

    prev2 = [0] * (len2 + 1)
    prev1 = list(range(len2 + 1))
    curr = [0] * (len2 + 1)

    for i in range(1, len1 + 1):
        curr[0] = i
        c1 = s1[i - 1]
        c1_prev = s1[i - 2] if i > 1 else ""
        for j in range(1, len2 + 1):
            c2 = s2[j - 1]
            cost = 0 if c1 == c2 else 1
            val = prev1[j] + 1
            ins = curr[j - 1] + 1
            if ins < val:
                val = ins
            sub = prev1[j - 1] + cost
            if sub < val:
                val = sub
            if i > 1 and j > 1 and c1 == s2[j - 2] and c1_prev == c2:
                trans = prev2[j - 2] + cost
                if trans < val:
                    val = trans
            curr[j] = val
        prev2, prev1, curr = prev1, curr, prev2
    return prev1[len2]


def normalized_levenshtein_similarity(s1: str, s2: str) -> float:
    """Normalized Damerau-Levenshtein similarity in [0.0, 1.0]."""
    if not s1 and not s2:
        return 1.0
    if not s1 or not s2:
        return 0.0
    if s1 == s2:
        return 1.0
    max_len = max(len(s1), len(s2))
    dist = damerau_levenshtein_distance(s1, s2)
    return max(0.0, 1.0 - dist / max_len)


def token_jaccard_similarity(s1: str, s2: str) -> float:
    """Token-level Jaccard similarity on cleaned strings."""
    if not s1 or not s2:
        return 0.0
    if s1 == s2:
        return 1.0
    t1 = set(s1.split())
    t2 = set(s2.split())
    if not t1 or not t2:
        return 0.0
    return len(t1 & t2) / len(t1 | t2)


@lru_cache(maxsize=65536)
def phonetic_key(text: str) -> str:
    """Pharmacy-oriented Sound-Alike phonetic normalizer for Latin/Vietnamese drug names."""
    core = normalize_drug_core_name(text)
    if not core:
        return ""
    tokens: List[str] = []
    for tok in core.split():
        if not tok:
            continue
        p = tok
        p = p.replace("ph", "f")
        p = p.replace("th", "t")
        p = p.replace("ch", "k")
        p = p.replace("ck", "k")
        p = p.replace("qu", "k")
        p = p.replace("gh", "g")
        p = p.replace("ng", "n")
        p = PHONETIC_SOFT_C_RE.sub("s", p)
        p = p.replace("c", "k").replace("q", "k")
        p = p.replace("x", "ks")
        p = p.replace("z", "s")
        p = p.replace("y", "i")
        p = p.replace("w", "v")
        p = p.replace("j", "g")
        p = PHONETIC_DUP_CHAR_RE.sub(r"\1", p)
        if len(p) > 1:
            p = p[0] + PHONETIC_VOWELS_RE.sub("a", p[1:])
        tokens.append(p)
    return " ".join(tokens)


@lru_cache(maxsize=65536)
def phonetic_similarity(s1: str, s2: str) -> float:
    """Similarity between pharmacy phonetic keys in [0.0, 1.0]."""
    k1 = phonetic_key(s1)
    k2 = phonetic_key(s2)
    if not k1 or not k2:
        return 0.0
    return normalized_levenshtein_similarity(k1, k2)


@lru_cache(maxsize=65536)
def _extract_inn_stem_cached(text: str, sorted_stems: Tuple[str, ...]) -> Optional[str]:
    core = normalize_drug_core_name(text)
    if not core:
        return None
    for word in core.split():
        wlen = len(word)
        for st in sorted_stems:
            if wlen <= len(st) + 1:
                continue
            if st == "cef" and word.startswith("cef"):
                return st
            if word.endswith(st):
                return st
    return None


def extract_inn_stem(text: str, stems: Sequence[str] = DEFAULT_INN_STEMS) -> Optional[str]:
    """Identify a WHO INN pharmaceutical stem (prefix or suffix) in a drug name."""
    if not text:
        return None
    if stems is DEFAULT_INN_STEMS:
        sorted_stems = _DEFAULT_SORTED_STEMS
    else:
        sorted_stems = tuple(sorted((s.lower() for s in stems), key=len, reverse=True))
    return _extract_inn_stem_cached(text, sorted_stems)


@dataclass(frozen=True)
class SimilarityBreakdown:
    """Detailed multi-signal similarity breakdown between two drug names."""

    composite: float
    sequence: float
    levenshtein: float
    token_jaccard: float
    phonetic: float
    first_char_match: bool
    shared_inn_stem: Optional[str]


def calculate_similarity(s1: str, s2: str) -> float:
    """Backward-compatible similarity function (diacritic-tolerant SequenceMatcher)."""
    clean1 = clean_drug_name(s1, strip_diacritics=True)
    clean2 = clean_drug_name(s2, strip_diacritics=True)
    if not clean1 or not clean2:
        return 0.0
    if clean1 == clean2:
        return 1.0
    seq_score = difflib.SequenceMatcher(None, clean1, clean2).ratio()
    if clean1 in clean2 or clean2 in clean1:
        short_len = min(len(clean1), len(clean2))
        long_len = max(len(clean1), len(clean2))
        return max((short_len / long_len) * 0.95, seq_score)
    return seq_score


@lru_cache(maxsize=65536)
def _compute_composite_cached(
    q_clean: str,
    t_clean: str,
    weights_tuple: Tuple[float, float, float, float],
    sorted_stems: Tuple[str, ...],
) -> SimilarityBreakdown:
    q_first = q_clean[0]
    t_first = t_clean[0]
    first_char_match = q_first == t_first

    q_stem = _extract_inn_stem_cached(q_clean, sorted_stems)
    t_stem = _extract_inn_stem_cached(t_clean, sorted_stems)
    shared_stem = q_stem if (q_stem and q_stem == t_stem) else None

    if q_clean == t_clean:
        return SimilarityBreakdown(1.0, 1.0, 1.0, 1.0, 1.0, True, shared_stem)

    seq_score = calculate_similarity(q_clean, t_clean)
    lev_score = normalized_levenshtein_similarity(q_clean, t_clean)
    tok_score = token_jaccard_similarity(q_clean, t_clean)
    pho_score = phonetic_similarity(q_clean, t_clean)

    w_seq, w_lev, w_tok, w_pho = weights_tuple
    w_sum = (w_seq + w_lev + w_tok + w_pho) or 1.0
    composite = (
        w_seq * seq_score
        + w_lev * lev_score
        + w_tok * tok_score
        + w_pho * pho_score
    ) / w_sum

    return SimilarityBreakdown(
        composite=round(min(max(composite, 0.0), 1.0), 4),
        sequence=round(seq_score, 4),
        levenshtein=round(lev_score, 4),
        token_jaccard=round(tok_score, 4),
        phonetic=round(pho_score, 4),
        first_char_match=first_char_match,
        shared_inn_stem=shared_stem,
    )


def compute_composite_similarity(
    query: str,
    target: str,
    weights: Optional[Dict[str, float]] = None,
    inn_stems: Sequence[str] = DEFAULT_INN_STEMS,
) -> SimilarityBreakdown:
    """Compute multi-signal composite similarity for Entity Resolution & LASA checks."""
    q_clean = clean_drug_name(query, strip_diacritics=True)
    t_clean = clean_drug_name(target, strip_diacritics=True)
    if not q_clean or not t_clean:
        return SimilarityBreakdown(0.0, 0.0, 0.0, 0.0, 0.0, False, None)

    if weights is None:
        w_tuple = _DEFAULT_WEIGHTS_TUPLE
    else:
        w_tuple = (
            float(weights.get("sequence", 0.35)),
            float(weights.get("levenshtein", 0.35)),
            float(weights.get("token_jaccard", 0.20)),
            float(weights.get("phonetic", 0.10)),
        )

    if inn_stems is DEFAULT_INN_STEMS:
        sorted_stems = _DEFAULT_SORTED_STEMS
    else:
        sorted_stems = tuple(sorted((s.lower() for s in inn_stems), key=len, reverse=True))

    return _compute_composite_cached(q_clean, t_clean, w_tuple, sorted_stems)


def _extract_sql_filter_grams(cleaned: str) -> List[str]:
    """Build compact substring tokens/3-grams for SQL prefiltering instead of full table scans."""
    alnum = "".join(ch for ch in cleaned if ch.isalnum())
    grams: List[str] = []
    if len(alnum) <= 3:
        if alnum:
            grams.append(alnum)
        return grams

    # Sample evenly spaced 3-grams across the query so single-character typos anywhere still hit
    step = max(1, (len(alnum) - 3) // 5)
    for idx in range(0, len(alnum) - 2, step):
        g = alnum[idx : idx + 3]
        if g not in grams:
            grams.append(g)
        if len(grams) >= 6:
            break
    tail = alnum[-3:]
    if tail not in grams:
        grams.append(tail)
    return grams


def _match_drug_name_db(query: str, db: Any, limit: int = 5) -> FuzzyMatchResult:
    """Indexed SQL prefilter + fuzzy ranking against BrandName and ActiveIngredient."""
    try:
        from backend.app.models.drug_models import ActiveIngredient, BrandName  # type: ignore
    except ImportError:
        from app.models.drug_models import ActiveIngredient, BrandName  # type: ignore

    query_clean = clean_drug_name(query, strip_diacritics=True)
    if not query_clean:
        return FuzzyMatchResult(raw_query=query, match_status="UNMATCHED")

    dialect = db.bind.dialect.name if getattr(db, "bind", None) is not None else ""
    grams = _extract_sql_filter_grams(query_clean)

    if dialect == "postgresql":
        sim_b = func.similarity(BrandName.brand_name, query_clean)
        brand_rows = (
            db.query(BrandName.id, BrandName.brand_name)
            .filter(or_(sim_b >= 0.25, BrandName.brand_name.ilike(f"%{query_clean}%")))
            .order_by(sim_b.desc())
            .limit(50)
            .all()
        )
        sim_i = func.similarity(ActiveIngredient.inn_name, query_clean)
        ing_rows = (
            db.query(ActiveIngredient.id, ActiveIngredient.inn_name)
            .filter(or_(sim_i >= 0.25, ActiveIngredient.inn_name.ilike(f"%{query_clean}%")))
            .order_by(sim_i.desc())
            .limit(50)
            .all()
        )
    else:
        b_filters = [BrandName.brand_name.ilike(f"%{g}%") for g in grams] or [
            BrandName.brand_name.ilike(f"%{query_clean}%")
        ]
        brand_rows = (
            db.query(BrandName.id, BrandName.brand_name)
            .filter(or_(*b_filters))
            .limit(100)
            .all()
        )
        i_filters = [ActiveIngredient.inn_name.ilike(f"%{g}%") for g in grams] or [
            ActiveIngredient.inn_name.ilike(f"%{query_clean}%")
        ]
        ing_rows = (
            db.query(ActiveIngredient.id, ActiveIngredient.inn_name)
            .filter(or_(*i_filters))
            .limit(100)
            .all()
        )

    all_candidates: List[MatchCandidate] = []
    for b_id, b_name in brand_rows:
        score = calculate_similarity(query_clean, b_name)
        if score >= 0.50:
            all_candidates.append(
                MatchCandidate(drug_id=b_id, name=b_name, is_brand=True, score=round(score, 3))
            )

    for ing_id, ing_name in ing_rows:
        score = calculate_similarity(query_clean, ing_name)
        if score >= 0.50:
            all_candidates.append(
                MatchCandidate(drug_id=ing_id, name=ing_name, is_brand=False, score=round(score, 3))
            )

    all_candidates.sort(key=lambda x: x.score, reverse=True)
    top_candidates = all_candidates[:limit]

    if not top_candidates or top_candidates[0].score < 0.65:
        return FuzzyMatchResult(
            raw_query=query,
            match_status="UNMATCHED",
            confidence=top_candidates[0].score if top_candidates else 0.0,
            candidates=top_candidates,
        )

    best = top_candidates[0]
    match_status = "EXACT_MATCH" if best.score >= 0.95 else "FUZZY_MATCH"
    return FuzzyMatchResult(
        raw_query=query,
        best_match_id=best.drug_id,
        best_match_name=best.name,
        is_brand=best.is_brand,
        confidence=best.score,
        match_status=match_status,
        candidates=top_candidates,
    )


def match_drug_name(
    raw_name: str,
    catalog_or_db: Any,
    limit_or_exact_threshold: float = 5,
    fuzzy_threshold: float = 0.65,
    *,
    limit: Optional[int] = None,
    exact_threshold: Optional[float] = None,
) -> Any:
    """Polymorphic helper supporting both SQLAlchemy Session and Iterable[str] catalogs."""
    if hasattr(catalog_or_db, "query"):
        eff_limit = limit if limit is not None else int(limit_or_exact_threshold)
        return _match_drug_name_db(raw_name, catalog_or_db, limit=eff_limit)

    eff_exact = (
        exact_threshold
        if exact_threshold is not None
        else (limit_or_exact_threshold if limit_or_exact_threshold <= 1.0 else 0.95)
    )
    catalog_names: Iterable[str] = catalog_or_db
    q_clean = clean_drug_name(raw_name, strip_diacritics=True)
    if not q_clean:
        return {"query": raw_name, "matched_name": None, "score": 0.0, "status": "UNMATCHED"}

    # Fast trigram shortlist when given a large sequence of strings
    names_seq = catalog_names if isinstance(catalog_names, Sequence) else list(catalog_names)
    if len(names_seq) > 128:
        q_grams = set(char_trigrams(q_clean))
        scored_shortlist: List[Tuple[int, str]] = []
        for name in names_seq:
            n_clean = clean_drug_name(name, strip_diacritics=True)
            if not n_clean:
                continue
            if n_clean == q_clean:
                return {
                    "query": raw_name,
                    "matched_name": name,
                    "score": 1.0,
                    "status": "EXACT_MATCH" if 1.0 >= eff_exact else "FUZZY_MATCH",
                }
            overlap = len(q_grams.intersection(char_trigrams(n_clean)))
            if overlap > 0:
                scored_shortlist.append((overlap, name))
        scored_shortlist.sort(key=lambda item: item[0], reverse=True)
        eval_names: Iterable[str] = (name for _, name in scored_shortlist[:80])
    else:
        eval_names = names_seq

    best_name: Optional[str] = None
    best_score = 0.0
    for name in eval_names:
        score = calculate_similarity(raw_name, name)
        if score > best_score:
            best_score = score
            best_name = name

    if best_score >= eff_exact:
        status = "EXACT_MATCH"
    elif best_score >= fuzzy_threshold:
        status = "FUZZY_MATCH"
    else:
        status = "UNMATCHED"

    return {
        "query": raw_name,
        "matched_name": best_name if status != "UNMATCHED" else None,
        "score": round(best_score, 4),
        "status": status,
    }
