#!/usr/bin/env python3
"""CLI runner for VitaP Module M2 — VAIPE OCR Benchmark Pipeline.

Measures 5-field Exact Match (drug_name, strength, quantity, unit, instructions),
CER/WER, Fallback Rate & Latency, plus fast indexed Entity Resolution & LASA Audit.

Usage examples:
  # 1. Run against VAIPE split folders (image/ + label/) with full 37k drug catalog
  python scripts/benchmark_vaipe_ocr.py \
      --images-dir data/ocr_benchmark/image \
      --labels-dir data/ocr_benchmark/label \
      --mode printed \
      --catalog data/drugs_catalog.json \
      --config config/ocr_lasa_thresholds.json \
      --output-dir artifacts/vaipe_benchmark

  # 2. Pure printed OCR benchmark without Gemini VLM fallback
  python scripts/benchmark_vaipe_ocr.py \
      --images-dir data/ocr_benchmark/image \
      --labels-dir data/ocr_benchmark/label \
      --mode printed \
      --no-fallback \
      --catalog data/drugs_catalog.json \
      --output-dir artifacts/vaipe_benchmark

  # 3. Re-evaluate pre-computed predictions JSON offline (< 1s even with 37k drugs)
  python scripts/benchmark_vaipe_ocr.py \
      --labels-dir data/ocr_benchmark/label \
      --predictions-json artifacts/vaipe_benchmark/ocr_predictions.json \
      --catalog data/drugs_catalog.json \
      --output-dir artifacts/vaipe_benchmark

  # 4. Re-evaluate saved PaddleOCR text with the *current* parser (no OCR re-run)
  python scripts/benchmark_vaipe_ocr.py \
      --labels-dir data/ocr_benchmark/label \
      --predictions-json artifacts/vaipe_benchmark/ocr_predictions.json \
      --reparse-raw-text \
      --catalog data/drugs_catalog.json \
      --output-dir artifacts/vaipe_benchmark_reparsed
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Ensure repository root and backend/ are importable when executed directly
REPO_ROOT = Path(__file__).resolve().parents[1]
for p in (REPO_ROOT, REPO_ROOT / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from backend.app.modules.medication.entity_resolver import (  # noqa: E402
    DrugCandidateRecord,
    DrugCatalogIndex,
    DrugEntityResolver,
)
from backend.app.services.ocr.threshold_config import M2ThresholdSettings  # noqa: E402
from backend.app.services.ocr.vaipe_benchmark import (  # noqa: E402
    FIVE_FIELDS,
    MedicationFields,
    OcrPredictionRecord,
    SampleEvalResult,
    VaipePrescriptionGT,
    aggregate_benchmark_results,
    evaluate_sample,
    export_benchmark_reports,
    parse_vaipe_ground_truth,
    reparse_prediction_from_raw_text,
    run_ocr_with_fallback_tracking,
    save_predictions_json,
)

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".bmp", ".webp")


def discover_vaipe_pairs(
    data_dir: Optional[Path],
    images_dir: Optional[Path],
    labels_dir: Optional[Path],
    limit: Optional[int] = None,
) -> List[Tuple[Path, Optional[Path]]]:
    """Find (label_json_path, image_path) pairs."""
    lbl_root = labels_dir or data_dir
    img_root = images_dir or data_dir
    if lbl_root is None or not lbl_root.exists():
        raise FileNotFoundError(f"Labels directory not found: {lbl_root}")

    json_files = sorted(lbl_root.glob("*.json"))
    pairs: List[Tuple[Path, Optional[Path]]] = []
    for jf in json_files:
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
        )
    return records


def load_catalog_index(path: Optional[Path]) -> Optional[DrugCatalogIndex]:
    if path is None:
        return None
    t0 = time.perf_counter()
    raw = json.loads(path.read_text(encoding="utf-8"))
    rows = raw if isinstance(raw, list) else raw.get("drugs", [])
    records = [DrugCandidateRecord.from_dict(r) for r in rows]
    index = DrugCatalogIndex(records)
    dt = time.perf_counter() - t0
    print(f"Indexed {len(index):,} catalog drugs from {path} in {dt:.2f}s")
    return index


def print_console_summary(summary: Dict[str, Any]) -> None:
    ff = summary.get("five_field_exact_match", {})
    ter = summary.get("text_error_rates", {})
    fb = summary.get("fallback", {})
    lat = summary.get("latency_ms", {})
    md = summary.get("medication_detection", {})
    er = summary.get("entity_resolution_and_lasa", {})

    print("\n================ VAIPE OCR BENCHMARK SUMMARY ================")
    print(f"Total samples        : {summary.get('total_samples', 0)}")
    print(
        f"Medication P / R / F1: {md.get('precision', 0):.4f} / "
        f"{md.get('recall', 0):.4f} / {md.get('f1', 0):.4f}"
    )
    print(
        f"All-5 Exact (Strict) : {ff.get('all_5_fields_strict', 0)*100:.2f}% | "
        f"Normalized: {ff.get('all_5_fields_normalized', 0)*100:.2f}%"
    )
    print("Per-field Exact Match (Strict / Normalized):")
    for fname in FIVE_FIELDS:
        s_v = ff.get("strict", {}).get(fname, 0.0) * 100
        n_v = ff.get("normalized", {}).get(fname, 0.0) * 100
        print(f"  - {fname:<14s}: {s_v:6.2f}% / {n_v:6.2f}%")
    print(
        f"CER (Micro / Macro)  : {ter.get('cer_micro', 0)*100:.2f}% / "
        f"{ter.get('cer_macro', 0)*100:.2f}%"
    )
    print(
        f"WER (Micro / Macro)  : {ter.get('wer_micro', 0)*100:.2f}% / "
        f"{ter.get('wer_macro', 0)*100:.2f}%"
    )
    print(
        f"Fallback Rate        : {fb.get('fallback_rate', 0)*100:.2f}% "
        f"({fb.get('fallback_count', 0)}/{summary.get('total_samples', 0)}) | "
        f"Modes: {fb.get('actual_mode_distribution', {})}"
    )
    print(
        f"Latency (Mean/P50/95): {lat.get('mean', 0):.1f} ms / "
        f"{lat.get('p50', 0):.1f} ms / {lat.get('p95', 0):.1f} ms"
    )
    if er.get("evaluated_items", 0) > 0:
        print(
            f"Entity Resolution    : {er.get('evaluated_items', 0)} items "
            f"(MATCHED={er.get('matched', 0)}, AMBIGUOUS={er.get('ambiguous', 0)}, "
            f"UNRESOLVED={er.get('unresolved', 0)}, LASA_WARN={er.get('lasa_warnings', 0)})"
        )
    print("=============================================================\n")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run VitaP M2 OCR Benchmark Pipeline on VAIPE prescription test set."
    )
    parser.add_argument("--data-dir", type=Path, default=None, help="Directory with VAIPE .json and .png pairs.")
    parser.add_argument("--images-dir", type=Path, default=None, help="Separate VAIPE images directory.")
    parser.add_argument("--labels-dir", type=Path, default=None, help="Separate VAIPE JSON labels directory.")
    parser.add_argument("--mode", choices=["printed", "vlm", "mock"], default="printed", help="OCR execution mode.")
    parser.add_argument("--no-fallback", action="store_true", help="Disable VLM fallback when --mode printed.")
    parser.add_argument("--config", type=Path, default=None, help="Path to ocr_lasa_thresholds.json.")
    parser.add_argument("--catalog", type=Path, default=None, help="Optional drug catalog JSON for ER + LASA audit.")
    parser.add_argument("--predictions-json", type=Path, default=None, help="Evaluate pre-computed predictions JSON offline.")
    parser.add_argument(
        "--reparse-raw-text",
        action="store_true",
        help="With --predictions-json: re-run the current printed parser on each saved raw_text.",
    )
    parser.add_argument("--save-predictions", type=Path, default=None, help="Optional path to save OCR predictions JSON.")
    parser.add_argument("--workers", type=int, default=1, help="Parallel worker threads for VLM/evaluation (default: 1).")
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

    settings = M2ThresholdSettings.load(args.config)
    catalog_index = load_catalog_index(args.catalog)
    resolver = DrugEntityResolver(settings) if catalog_index is not None else None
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

    def _process_one(item: Tuple[int, Tuple[Path, Optional[Path]]]) -> Tuple[VaipePrescriptionGT, OcrPredictionRecord, SampleEvalResult]:
        _, (json_path, image_path) = item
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
            pred = run_ocr_with_fallback_tracking(
                image_path=image_path,
                sample_id=gt.sample_id,
                settings=settings,
                requested_mode="printed" if args.mode == "mock" else args.mode,
                use_mock=(args.mode == "mock"),
                allow_fallback=(not args.no_fallback),
            )

        res = evaluate_sample(gt, pred, settings, resolver=resolver, catalog=catalog_index)
        return gt, pred, res

    sample_results: List[SampleEvalResult] = []
    collected_preds: List[OcrPredictionRecord] = []

    indexed_pairs = list(enumerate(pairs, start=1))
    if args.workers > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for done_idx, (_, pred, res) in enumerate(pool.map(_process_one, indexed_pairs), start=1):
                collected_preds.append(pred)
                sample_results.append(res)
                if done_idx % 10 == 0 or done_idx == total:
                    elapsed = time.perf_counter() - t_start
                    rate = done_idx / max(elapsed, 1e-6)
                    eta = (total - done_idx) / max(rate, 1e-6)
                    print(f"[{done_idx}/{total}] elapsed={elapsed:.1f}s | eta={eta:.1f}s")
    else:
        for done_idx, pair_item in enumerate(indexed_pairs, start=1):
            _, pred, res = _process_one(pair_item)
            collected_preds.append(pred)
            sample_results.append(res)
            if total >= 20 and (done_idx % 10 == 0 or done_idx == total):
                elapsed = time.perf_counter() - t_start
                rate = done_idx / max(elapsed, 1e-6)
                eta = (total - done_idx) / max(rate, 1e-6)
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
