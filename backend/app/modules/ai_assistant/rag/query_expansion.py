"""Diacritic-aware Vietnamese -> English medical query expansion for MedlinePlus RAG fallback."""
from __future__ import annotations

import re

from .guards.text_utils import fold, lower_nfc

# Single-word Vietnamese medical terms matched strictly on NFC lowercased text
# so diacritics prevent false positives (e.g. 'buổi' vs 'bưởi', 'hồ/hỗ' vs 'ho',
# 'gần' vs 'gan', 'sửa' vs 'sữa', 'sót' vs 'sốt').
NFC_SINGLE_TERM_GLOSSARY: dict[str, str] = {
    "bưởi": "grapefruit",
    "sốt": "fever",
    "sữa": "milk",
    "rượu": "alcohol",
    "bia": "alcohol",
    "ho": "cough",
    "thận": "kidney disease",
    "gan": "liver disease",
    "gút": "gout",
    "thai": "pregnancy",
}

# Unambiguous multi-word Vietnamese medical phrases matched on accent-folded text.
FOLDED_PHRASE_GLOSSARY: dict[str, str] = {
    "cam cum": "common cold",
    "cum mua": "influenza",
    "dau bung": "abdominal pain",
    "dau da day": "gastritis",
    "viem loet da day": "peptic ulcer",
    "trao nguoc": "acid reflux gerd",
    "o nong": "heartburn",
    "dau dau": "headache",
    "dau nua dau": "migraine",
    "chong mat": "dizziness",
    "buon non": "nausea",
    "tieu chay": "diarrhea",
    "tao bon": "constipation",
    "dau hong": "sore throat",
    "viem hong": "sore throat",
    "nghet mui": "nasal congestion",
    "viem xoang": "sinusitis",
    "kho tho": "shortness of breath",
    "dau nguc": "chest pain",
    "tuc nguc": "chest pain",
    "huyet ap cao": "high blood pressure",
    "tang huyet ap": "hypertension",
    "huyet ap thap": "low blood pressure",
    "tieu duong": "diabetes",
    "dai thao duong": "diabetes",
    "duong huyet": "blood glucose",
    "mo mau": "high cholesterol",
    "mat ngu": "insomnia",
    "di ung": "allergic reaction",
    "noi me day": "hives",
    "hen suyen": "asthma",
    "men gan": "liver function",
    "benh gan": "liver disease",
    "suy than": "kidney disease",
    "benh than": "kidney disease",
    "dau khop": "joint pain",
    "viem khop": "arthritis",
    "loang xuong": "osteoporosis",
    "thieu mau": "anemia",
    "tuyen giap": "thyroid disease",
    "an buoi": "grapefruit",
    "nuoc buoi": "grapefruit",
    "ca phe": "caffeine",
    "khang sinh": "antibiotics",
    "giam dau": "pain relievers",
    "ha sot": "fever reducer",
    "chong dong": "blood thinners",
    "mang thai": "pregnancy",
    "co thai": "pregnancy",
    "ba bau": "pregnancy",
    "cho con bu": "breastfeeding",
    "bi ho": "cough",
    "ho khan": "cough",
    "ho co dom": "cough",
    "bi sot": "fever",
    "uong sua": "milk",
}

_NFC_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rf"(?<!\w){re.escape(term)}(?!\w)"), target)
    for term, target in NFC_SINGLE_TERM_GLOSSARY.items()
)
_FOLDED_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rf"(?<!\w){re.escape(phrase)}(?!\w)"), target)
    for phrase, target in FOLDED_PHRASE_GLOSSARY.items()
)
_AMBIGUOUS_SINGLE_TERM_PHRASES_RE = re.compile(r"(?<!\w)(?:thận\s+trọng|cẩn\s+thận|men\s+gan)(?!\w)")
_LATIN_TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9-]{2,}\b")
_MULTI_SYLLABLE_LATIN_RE = re.compile(r"[aeiouy]+[^aeiouy]+[aeiouy]+")
_NON_VIETNAMESE_LETTER_RE = re.compile(r"[fjwz]")

# Common unaccented 3+ letter Vietnamese function/time words that must not be mistaken for drug/lab tokens.
_VIETNAMESE_ASCII_STOPWORDS: frozenset[str] = frozenset(
    {
        "anh",
        "ban",
        "bao",
        "bot",
        "can",
        "cao",
        "chieu",
        "cho",
        "chua",
        "con",
        "cung",
        "dem",
        "dung",
        "giup",
        "hay",
        "het",
        "hoa",
        "hoi",
        "hon",
        "khi",
        "khong",
        "lau",
        "len",
        "luon",
        "mang",
        "moi",
        "nam",
        "nay",
        "ngay",
        "nha",
        "nhat",
        "nhau",
        "nhe",
        "nhieu",
        "nhu",
        "nhung",
        "qua",
        "roi",
        "sang",
        "sao",
        "sau",
        "thang",
        "them",
        "thi",
        "thu",
        "tim",
        "toi",
        "trong",
        "trua",
        "tuoi",
        "van",
        "vay",
        "voi",
        "xem",
        "xong",
    }
)

_GLOSSARY_FOLDED_WORDS: frozenset[str] = frozenset(
    word
    for phrase in (*FOLDED_PHRASE_GLOSSARY.keys(), *(fold(k) for k in NFC_SINGLE_TERM_GLOSSARY.keys()))
    for word in phrase.split()
)
_EXCLUDED_VIETNAMESE_WORDS: frozenset[str] = _VIETNAMESE_ASCII_STOPWORDS | _GLOSSARY_FOLDED_WORDS

_MEDICAL_ACRONYMS: frozenset[str] = frozenset(
    {
        "alt",
        "ast",
        "ldl",
        "hdl",
        "tsh",
        "crp",
        "gfr",
        "egfr",
        "inr",
        "gerd",
        "nsaid",
        "copd",
        "bmi",
        "cbc",
        "bun",
        "uti",
        "hba1c",
        "a1c",
        "ecg",
        "ekg",
        "mri",
        "ace",
        "arb",
        "ppi",
    }
)


def _is_preserved_medical_token(raw_tok: str) -> bool:
    """Keep real drug/lab/biomedical Latin tokens while rejecting monosyllabic Vietnamese words."""
    low = raw_tok.lower()
    if low in _EXCLUDED_VIETNAMESE_WORDS:
        return False
    if low in _MEDICAL_ACRONYMS:
        return True
    if re.search(r"[0-9-]", raw_tok):
        return True
    if _MULTI_SYLLABLE_LATIN_RE.search(low):
        return True
    if _NON_VIETNAMESE_LETTER_RE.search(low):
        return True
    if any(ch.islower() for ch in raw_tok) and sum(1 for ch in raw_tok if ch.isupper()) >= 2:
        return True
    return False


def expand_bilingual_query(query: str) -> str | None:
    """Return a concise English + preserved-drug/lab fallback query for Vietnamese input, or None."""
    if not query or not query.strip():
        return None

    folded = fold(query)
    nfc = _AMBIGUOUS_SINGLE_TERM_PHRASES_RE.sub(" ", lower_nfc(query))

    matched_terms: list[str] = []
    seen: set[str] = set()
    covered_words: set[str] = set()

    def _add(target: str) -> None:
        key = target.lower()
        target_words = key.split()
        if key in seen or (target_words and all(w in covered_words for w in target_words)):
            return
        seen.add(key)
        covered_words.update(target_words)
        matched_terms.append(target)

    for pattern, target in _FOLDED_PATTERNS:
        if pattern.search(folded):
            _add(target)

    for pattern, target in _NFC_PATTERNS:
        if pattern.search(nfc):
            _add(target)

    if not matched_terms:
        return None

    tokens: list[str] = []
    token_seen: set[str] = set()

    for raw_tok in _LATIN_TOKEN_RE.findall(query):
        low = raw_tok.lower()
        if low in token_seen or not _is_preserved_medical_token(raw_tok):
            continue
        token_seen.add(low)
        tokens.append(raw_tok)

    for term in matched_terms:
        low = term.lower()
        if low not in token_seen:
            token_seen.add(low)
            tokens.append(term)

    expanded = " ".join(tokens).strip()
    return expanded[:200] if expanded else None
