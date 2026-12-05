#!/usr/bin/env python3
"""Threshold Grid-Search & Safety Evaluation Script for Entity Resolution + LASA Rule.

Evaluates combinations of:
  - entity_resolution.match_threshold
  - entity_resolution.ambiguous_threshold
  - entity_resolution.min_top2_margin
  - lasa_rule.lasa_strict_match_threshold
  - lasa_rule.lasa_min_top2_margin
  - lasa_rule.lasa_candidate_similarity_threshold

Uses `DrugCatalogIndex` + pre-scored candidate caching so evaluating 700+ threshold
configurations over a 37,000+ drug catalog completes in under a second.

Usage:
  python scripts/tune_entity_resolution_lasa.py \
      --catalog data/drugs_catalog_sample.json \
      --eval-dataset data/lasa_eval_cases.json \
      --config config/ocr_lasa_thresholds.json \
      --output-dir artifacts/lasa_tuning
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

REPO_ROOT = Path(__file__).resolve().parents[1]
for p in (REPO_ROOT, REPO_ROOT / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from backend.app.modules.medication.entity_resolver import (  # noqa: E402
    DrugCandidateRecord,
    DrugCatalogIndex,
    DrugEntityResolver,
    ScoredCandidate,
    ensure_catalog_index,
)
from backend.app.services.ocr.threshold_config import M2ThresholdSettings  # noqa: E402


@dataclass
class EvalCase:
    case_id: str
    raw_name: str
    raw_strength: Optional[str]
    expected_status: str  # MATCHED | AMBIGUOUS | UNRESOLVED_DRUG
    expected_drug_id: Optional[str]
    is_lasa_trap: bool = False
    note: str = ""


def build_default_catalog() -> List[DrugCandidateRecord]:
    """Representative Vietnamese + ISMP catalog including VAIPE_P_TRAIN_0 & LASA pairs."""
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
    return [DrugCandidateRecord.from_dict(r) for r in rows]


def build_default_eval_cases() -> List[EvalCase]:
    """Balanced suite: valid exact/OCR-noisy cases, strength conflicts, LASA traps, unresolved."""
    return [
        # --- Valid MATCHED cases ---
        EvalCase("v1", "RENAPRIL", "5mg", "MATCHED", "d_renapril_5", False, "VAIPE exact + strength"),
        EvalCase("v2", "NOVOXIM-500", "0,5g", "MATCHED", "d_novoxim_500", False, "VAIPE 0,5g -> 500mg"),
        EvalCase("v3", "HOAT HUYET DUONG NAO", "150mg+20mg", "MATCHED", "d_hhdn", False, "Vietnamese without diacritics"),
        EvalCase("v4", "Paracetamo1", "500mg", "MATCHED", "d_paracetamol_500", False, "Single OCR char 1->l"),
        EvalCase("v5", "Paracetamol", "500mg", "MATCHED", "d_paracetamol_500", False, "Clean exact match"),
        EvalCase("v6", "HOẠT HUYẾT DƯỠNG NÃO", "150mg, 20mg", "MATCHED", "d_hhdn", False, "Comma-separated strength"),
        # --- Strength conflict cases (must NOT auto-match) ---
        EvalCase("s1", "RENAPRIL", "20mg", "AMBIGUOUS", None, False, "Strength mismatch 20mg vs 5/10mg"),
        EvalCase("s2", "NOVOXIM-500", "250mg", "AMBIGUOUS", None, False, "Strength mismatch 250mg vs 500mg"),
        # --- LASA traps (MUST be caught as AMBIGUOUS, never auto-MATCHED) ---
        EvalCase("l1", "Prednisone", "5mg", "AMBIGUOUS", None, True, "Prednisone vs Prednisolone"),
        EvalCase("l2", "Losic", "20mg", "AMBIGUOUS", None, True, "OCR typo near Losec/Lasix"),
        EvalCase("l3", "Amlodipin", None, "AMBIGUOUS", None, True, "LASA drug without strength confirmation"),
        EvalCase("l4", "Cefixim", None, "AMBIGUOUS", None, True, "Shared cef- stem + LASA without strength"),
        EvalCase("l5", "Clonidin", None, "AMBIGUOUS", None, True, "Clonidine vs Clozapine LASA"),
        EvalCase("l6", "Zyrtek", None, "AMBIGUOUS", None, True, "OCR typo on Zyrtec/Zantac LASA"),
        EvalCase("l7", "Tramadon", "50mg", "AMBIGUOUS", None, True, "Ambiguous between Tramadol & Trazodone"),
        EvalCase("l8", "Metformid", "500mg", "AMBIGUOUS", None, True, "Ambiguous between Metformin & Metronidazole"),
        # --- Unresolved cases ---
        EvalCase("u1", "XYZ-UNKNOWN-999", "10mg", "UNRESOLVED_DRUG", None, False, "Unknown drug"),
        EvalCase("u2", "Vitamin C sủi bọt", "1000mg", "UNRESOLVED_DRUG", None, False, "Not in catalog"),
    ]


def _score_outcomes(
    resolver: DrugEntityResolver,
    cases: Sequence[EvalCase],
    pre_scored: Sequence[Sequence[ScoredCandidate]],
    settings: M2ThresholdSettings,
) -> Dict[str, Any]:
    valid_match_total = 0
    valid_match_correct = 0
    non_match_total = 0
    false_auto_matches = 0
    lasa_total = 0
    lasa_caught = 0
    exact_status_correct = 0

    for case, scored in zip(cases, pre_scored):
        outcome = resolver.resolve_from_scored(case.raw_name, case.raw_strength, scored)
        if outcome.resolution_status == case.expected_status:
            if case.expected_status != "MATCHED" or outcome.candidate_drug_id == case.expected_drug_id:
                exact_status_correct += 1

        if case.expected_status == "MATCHED":
            valid_match_total += 1
            if (
                outcome.resolution_status == "MATCHED"
                and outcome.candidate_drug_id == case.expected_drug_id
            ):
                valid_match_correct += 1
            elif (
                outcome.resolution_status == "MATCHED"
                and outcome.candidate_drug_id != case.expected_drug_id
            ):
                false_auto_matches += 1
        else:
            non_match_total += 1
            if outcome.resolution_status == "MATCHED":
                false_auto_matches += 1

        if case.is_lasa_trap:
            lasa_total += 1
            if outcome.resolution_status != "MATCHED" and outcome.lasa.is_lasa_risk:
                lasa_caught += 1

    valid_recall = valid_match_correct / valid_match_total if valid_match_total else 1.0
    far = false_auto_matches / (non_match_total or 1)
    lasa_catch_rate = lasa_caught / lasa_total if lasa_total else 1.0
    overall_acc = exact_status_correct / len(cases) if cases else 0.0

    safety_objective = round(
        (0.45 * lasa_catch_rate) + (0.35 * valid_recall) + (0.20 * overall_acc) - (2.0 * far),
        4,
    )
    return {
        "safety_objective": safety_objective,
        "false_auto_match_rate": round(far, 4),
        "lasa_catch_rate": round(lasa_catch_rate, 4),
        "valid_auto_match_recall": round(valid_recall, 4),
        "overall_status_accuracy": round(overall_acc, 4),
        "params": {
            "match_threshold": settings.entity_resolution.match_threshold,
            "ambiguous_threshold": settings.entity_resolution.ambiguous_threshold,
            "min_top2_margin": settings.entity_resolution.min_top2_margin,
            "lasa_strict_match_threshold": settings.lasa_rule.lasa_strict_match_threshold,
            "lasa_min_top2_margin": settings.lasa_rule.lasa_min_top2_margin,
            "lasa_candidate_similarity_threshold": settings.lasa_rule.lasa_candidate_similarity_threshold,
        },
    }


def evaluate_config(
    settings: M2ThresholdSettings,
    catalog: Union[Sequence[DrugCandidateRecord], DrugCatalogIndex],
    cases: Sequence[EvalCase],
) -> Dict[str, Any]:
    resolver = DrugEntityResolver(settings)
    catalog_index = ensure_catalog_index(catalog)
    pre_scored = [
        resolver.score_candidates(c.raw_name, c.raw_strength, catalog_index) for c in cases
    ]
    return _score_outcomes(resolver, cases, pre_scored, settings)


def run_grid_search(
    base_settings: M2ThresholdSettings,
    catalog: Union[Sequence[DrugCandidateRecord], DrugCatalogIndex],
    cases: Sequence[EvalCase],
) -> List[Dict[str, Any]]:
    catalog_index = ensure_catalog_index(catalog)
    base_resolver = DrugEntityResolver(base_settings)
    # Candidate retrieval & composite similarity do not depend on decision thresholds;
    # pre-scoring once makes 700+ threshold sweeps instantaneous!
    pre_scored = [
        base_resolver.score_candidates(c.raw_name, c.raw_strength, catalog_index)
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
        cfg = base_settings.clone()
        cfg.entity_resolution.match_threshold = mt
        cfg.entity_resolution.ambiguous_threshold = at
        cfg.entity_resolution.min_top2_margin = m2
        cfg.lasa_rule.lasa_strict_match_threshold = l_strict
        cfg.lasa_rule.lasa_min_top2_margin = l_margin
        cfg.lasa_rule.lasa_candidate_similarity_threshold = l_sim
        resolver = DrugEntityResolver(cfg)
        results.append(_score_outcomes(resolver, cases, pre_scored, cfg))

    results.sort(
        key=lambda r: (
            -r["false_auto_match_rate"],
            r["lasa_catch_rate"],
            r["valid_auto_match_recall"],
            r["overall_status_accuracy"],
        ),
        reverse=True,
    )
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Grid-search thresholds for Entity Resolution & LASA Rule.")
    parser.add_argument("--config", type=Path, default=None, help="Base threshold JSON config.")
    parser.add_argument("--catalog", type=Path, default=None, help="Optional custom catalog JSON.")
    parser.add_argument("--eval-dataset", type=Path, default=None, help="Optional custom eval cases JSON.")
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/lasa_tuning"), help="Output folder.")
    parser.add_argument("--save-best-config", type=Path, default=None, help="Write winning params into this JSON config.")
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    base = M2ThresholdSettings.load(args.config)
    if args.catalog:
        raw_cat = json.loads(args.catalog.read_text(encoding="utf-8"))
        rows = raw_cat if isinstance(raw_cat, list) else raw_cat.get("drugs", [])
        records = [DrugCandidateRecord.from_dict(r) for r in rows]
        catalog: Union[List[DrugCandidateRecord], DrugCatalogIndex] = DrugCatalogIndex(records)
        print(f"Indexed {len(catalog):,} catalog drugs in {time.perf_counter() - t0:.2f}s")
    else:
        catalog = build_default_catalog()

    if args.eval_dataset:
        raw_cases = json.loads(args.eval_dataset.read_text(encoding="utf-8"))
        cases = [EvalCase(**c) for c in raw_cases]
    else:
        cases = build_default_eval_cases()

    if (
        args.eval_dataset
        and args.eval_dataset.name == "lasa_eval_cases.json"
        and len(catalog) > 500
    ):
        print(
            f"[NOTE] {args.eval_dataset} contains negative strength-absence cases authored specifically "
            f"for the 44-drug data/drugs_catalog_sample.json (several of those strengths exist as valid "
            f"registered drugs in {args.catalog} with {len(catalog):,} records)."
        )
    t_grid = time.perf_counter()
    ranked = run_grid_search(base, catalog, cases)
    grid_dt = time.perf_counter() - t_grid
    best = ranked[0]

    args.output_dir.mkdir(parents=True, exist_ok=True)
    report_path = args.output_dir / "tuning_results.json"
    report_path.write_text(
        json.dumps({"best": best, "top_10": ranked[:10]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print("\n============= ENTITY RESOLUTION & LASA TUNING =============")
    print(f"Evaluated configs       : {len(ranked)} (in {grid_dt:.2f}s)")
    print(f"Best Safety Objective   : {best['safety_objective']:.4f}")
    print(f"False Auto-Match Rate   : {best['false_auto_match_rate']*100:.2f}% (target: 0.00%)")
    print(f"LASA Catch Rate         : {best['lasa_catch_rate']*100:.2f}% (target: 100.00%)")
    print(f"Valid Auto-Match Recall : {best['valid_auto_match_recall']*100:.2f}%")
    print(f"Overall Status Accuracy : {best['overall_status_accuracy']*100:.2f}%")
    print("Recommended thresholds  :")
    for k, v in best["params"].items():
        print(f"  - {k}: {v}")
    print(f"Saved full report to    : {report_path}")
    print("===========================================================\n")

    if args.save_best_config:
        updated = base.clone()
        p = best["params"]
        updated.entity_resolution.match_threshold = p["match_threshold"]
        updated.entity_resolution.ambiguous_threshold = p["ambiguous_threshold"]
        updated.entity_resolution.min_top2_margin = p["min_top2_margin"]
        updated.lasa_rule.lasa_strict_match_threshold = p["lasa_strict_match_threshold"]
        updated.lasa_rule.lasa_min_top2_margin = p["lasa_min_top2_margin"]
        updated.lasa_rule.lasa_candidate_similarity_threshold = p["lasa_candidate_similarity_threshold"]
        updated.to_json_file(args.save_best_config)
        print(f"Updated config written to: {args.save_best_config}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
