"""Centralized threshold configuration for Module M2 OCR Fallback, Entity Resolution,
LASA (Look-Alike Sound-Alike) Safety Rules, and VAIPE Benchmark evaluation.

Compatible with both Pydantic v2 and Pydantic v1.
Drop-in path: backend/app/services/ocr/threshold_config.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

PYDANTIC_V2 = hasattr(BaseModel, "model_validate")


def _parse_model(cls: Any, data: Dict[str, Any]) -> Any:
    if PYDANTIC_V2:
        return cls.model_validate(data)
    return cls.parse_obj(data)


def _dump_model(instance: BaseModel) -> Dict[str, Any]:
    if PYDANTIC_V2:
        return instance.model_dump()
    return instance.dict()


def _copy_model(instance: Any) -> Any:
    if PYDANTIC_V2:
        return instance.model_copy(deep=True)
    return instance.copy(deep=True)


DEFAULT_INN_STEMS: List[str] = [
    "pril",
    "sartan",
    "statin",
    "olol",
    "dipine",
    "dipin",
    "prazole",
    "prazol",
    "cillin",
    "cilin",
    "mycin",
    "micin",
    "floxacin",
    "conazole",
    "conazol",
    "tidine",
    "tidin",
    "zepam",
    "zolam",
    "gliptin",
    "gliflozin",
    "cycline",
    "cyclin",
    "xim",
    "xime",
    "cef",
]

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


class OcrFallbackConfig(BaseModel):
    """Thresholds controlling when the printed OCR pipeline falls back to VLM."""

    min_avg_ocr_confidence: float = Field(default=0.65, ge=0.0, le=1.0)
    min_medications_required: int = Field(default=1, ge=0)
    fallback_on_empty_medications: bool = True
    fallback_on_low_confidence: bool = True
    fallback_on_engine_error: bool = True
    fallback_on_paddle_unavailable: bool = True


class SimilarityWeights(BaseModel):
    """Component weights for composite drug-name similarity."""

    sequence: float = Field(default=0.35, ge=0.0, le=1.0)
    levenshtein: float = Field(default=0.35, ge=0.0, le=1.0)
    token_jaccard: float = Field(default=0.20, ge=0.0, le=1.0)
    phonetic: float = Field(default=0.10, ge=0.0, le=1.0)

    def normalized(self) -> Dict[str, float]:
        total = self.sequence + self.levenshtein + self.token_jaccard + self.phonetic
        if total <= 0.0:
            raise ValueError("Sum of similarity weights must be positive.")
        return {
            "sequence": self.sequence / total,
            "levenshtein": self.levenshtein / total,
            "token_jaccard": self.token_jaccard / total,
            "phonetic": self.phonetic / total,
        }


class EntityResolutionConfig(BaseModel):
    """Thresholds for matching extracted medication strings against the Drugs catalog."""

    pg_trgm_min_similarity: float = Field(default=0.30, ge=0.0, le=1.0)
    candidate_min_score: float = Field(default=0.60, ge=0.0, le=1.0)
    ambiguous_threshold: float = Field(default=0.65, ge=0.0, le=1.0)
    match_threshold: float = Field(default=0.88, ge=0.0, le=1.0)
    override_first_char_threshold: float = Field(default=0.99, ge=0.0, le=1.0)
    min_top2_margin: float = Field(default=0.05, ge=0.0, le=1.0)
    max_candidates: int = Field(default=5, ge=1, le=20)
    strength_match_bonus: float = Field(default=0.03, ge=0.0, le=0.25)
    strength_mismatch_penalty: float = Field(default=0.12, ge=0.0, le=0.50)
    block_auto_match_on_strength_conflict: bool = True
    weights: SimilarityWeights = Field(default_factory=SimilarityWeights)

    def validate_invariants(self) -> None:
        if self.ambiguous_threshold > self.match_threshold:
            raise ValueError(
                f"ambiguous_threshold ({self.ambiguous_threshold}) must be <= "
                f"match_threshold ({self.match_threshold})."
            )
        self.weights.normalized()


class LasaRuleConfig(BaseModel):
    """Safety thresholds for Look-Alike Sound-Alike (LASA) drug confusion detection."""

    enabled: bool = True
    lasa_strict_match_threshold: float = Field(default=0.96, ge=0.0, le=1.0)
    lasa_min_top2_margin: float = Field(default=0.08, ge=0.0, le=1.0)
    lasa_candidate_similarity_threshold: float = Field(default=0.78, ge=0.0, le=1.0)
    lasa_phonetic_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    lasa_shared_stem_similarity_threshold: float = Field(default=0.75, ge=0.0, le=1.0)
    require_exact_first_char: bool = True
    require_strength_match_for_lasa: bool = True
    inn_stems: List[str] = Field(default_factory=lambda: list(DEFAULT_INN_STEMS))
    confusable_pairs: List[Tuple[str, str]] = Field(
        default_factory=lambda: list(DEFAULT_LASA_PAIRS)
    )


class BenchmarkConfig(BaseModel):
    """Normalization and alignment settings for VAIPE 5-field benchmark evaluation."""

    normalize_case: bool = True
    normalize_diacritics_for_relaxed: bool = True
    normalize_strength_units: bool = True
    quantity_tolerance: int = Field(default=0, ge=0)
    alignment_min_score: float = Field(default=0.35, ge=0.0, le=1.0)


class M2ThresholdSettings(BaseModel):
    """Unified threshold settings container for M2 OCR, Entity Resolution, and LASA."""

    ocr_fallback: OcrFallbackConfig = Field(default_factory=OcrFallbackConfig)
    entity_resolution: EntityResolutionConfig = Field(default_factory=EntityResolutionConfig)
    lasa_rule: LasaRuleConfig = Field(default_factory=LasaRuleConfig)
    benchmark: BenchmarkConfig = Field(default_factory=BenchmarkConfig)

    def validate_invariants(self) -> "M2ThresholdSettings":
        self.entity_resolution.validate_invariants()
        return self

    def clone(self) -> "M2ThresholdSettings":
        return _copy_model(self)

    @classmethod
    def from_json_file(cls, path: str | Path) -> "M2ThresholdSettings":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return _parse_model(cls, raw).validate_invariants()

    @classmethod
    def load(cls, config_path: Optional[str | Path] = None) -> "M2ThresholdSettings":
        """Load from explicit path -> VITAP_M2_THRESHOLD_CONFIG -> repo default -> defaults,
        then apply optional environment variable overrides."""
        resolved_path: Optional[Path] = None
        if config_path:
            resolved_path = Path(config_path)
        elif os.getenv("VITAP_M2_THRESHOLD_CONFIG"):
            resolved_path = Path(os.environ["VITAP_M2_THRESHOLD_CONFIG"])
        else:
            repo_root = Path(__file__).resolve().parents[4]
            for candidate in (
                Path("config/ocr_lasa_thresholds.json"),
                repo_root / "config" / "ocr_lasa_thresholds.json",
            ):
                if candidate.exists():
                    resolved_path = candidate
                    break

        settings = (
            cls.from_json_file(resolved_path)
            if resolved_path and resolved_path.exists()
            else cls()
        )
        return settings.apply_env_overrides()

    def apply_env_overrides(self) -> "M2ThresholdSettings":
        """Allow quick runtime overrides via VITAP_* environment variables."""
        er = self.entity_resolution
        lasa = self.lasa_rule
        fb = self.ocr_fallback

        def _env_float(name: str, current: float) -> float:
            val = os.getenv(name)
            return float(val) if val is not None and val.strip() != "" else current

        def _env_bool(name: str, current: bool) -> bool:
            val = os.getenv(name)
            if val is None or val.strip() == "":
                return current
            return val.strip().lower() in {"1", "true", "yes", "on"}

        updated = self.clone()
        updated.ocr_fallback.min_avg_ocr_confidence = _env_float(
            "VITAP_OCR_MIN_CONFIDENCE", fb.min_avg_ocr_confidence
        )
        updated.entity_resolution.pg_trgm_min_similarity = _env_float(
            "VITAP_ER_PG_TRGM_MIN", er.pg_trgm_min_similarity
        )
        updated.entity_resolution.ambiguous_threshold = _env_float(
            "VITAP_ER_AMBIGUOUS_THRESHOLD", er.ambiguous_threshold
        )
        updated.entity_resolution.match_threshold = _env_float(
            "VITAP_ER_MATCH_THRESHOLD", er.match_threshold
        )
        updated.entity_resolution.min_top2_margin = _env_float(
            "VITAP_ER_MIN_TOP2_MARGIN", er.min_top2_margin
        )
        updated.lasa_rule.enabled = _env_bool("VITAP_LASA_ENABLED", lasa.enabled)
        updated.lasa_rule.lasa_strict_match_threshold = _env_float(
            "VITAP_LASA_STRICT_THRESHOLD", lasa.lasa_strict_match_threshold
        )
        updated.lasa_rule.lasa_min_top2_margin = _env_float(
            "VITAP_LASA_MIN_TOP2_MARGIN", lasa.lasa_min_top2_margin
        )
        updated.lasa_rule.lasa_candidate_similarity_threshold = _env_float(
            "VITAP_LASA_SIMILARITY_THRESHOLD", lasa.lasa_candidate_similarity_threshold
        )
        return _parse_model(M2ThresholdSettings, _dump_model(updated)).validate_invariants()

    def to_json_file(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(
            json.dumps(_dump_model(self), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
