"""Unit & performance tests for VAIPE OCR Benchmark Pipeline, DrugCatalogIndex,
Entity Resolution, and LASA Safety Guard (Module M2).
"""

from __future__ import annotations

from pathlib import Path
import time

from app.modules.medication.entity_resolver import (
    DrugCandidateRecord,
    DrugCatalogIndex,
    DrugEntityResolver,
)
from app.services.fuzzy_matcher import compare_strengths, parse_strength_values
from app.services.ocr.schemas import MedicationItem, PrescriptionData
from app.services.ocr.threshold_config import M2ThresholdSettings
from app.services.ocr.vaipe_benchmark import (
    MedicationFields,
    OcrPredictionRecord,
    compute_cer,
    compute_wer,
    evaluate_sample,
    parse_vaipe_ground_truth,
    run_ocr_with_fallback_tracking,
)


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_strength_normalization_units_and_percent():
    assert compare_strengths("0,5g", "500mg") == "MATCH"
    assert compare_strengths("3g", "3 gam") == "MATCH"
    assert compare_strengths("150mg, 20mg", "150mg+20mg") == "MATCH"
    assert compare_strengths("5mg", "1%") == "MISMATCH"
    assert parse_strength_values("1%") == [(1.0, "%")]


def test_parse_vaipe_ground_truth_spatial_reading_order(tmp_path):
    sample_json = REPO_ROOT / "data" / "ocr_benchmark" / "label" / "VAIPE_P_TRAIN_0.json"
    if sample_json.exists():
        gt = parse_vaipe_ground_truth(sample_json)
    else:
        p = tmp_path / "VAIPE_SYNTH_0.json"
        p.write_text(
            """[
              {"id": 1, "text": "1) RENAPRIL 5MG 5mg", "label": "drugname", "box": [46, 386, 294, 413], "mapping": 47},
              {"id": 2, "text": "SL: 28 Viên", "label": "quantity", "box": [595, 387, 708, 409]},
              {"id": 3, "text": "Sáng 1 Viên", "label": "usage", "box": [289, 416, 376, 436]},
              {"id": 4, "text": "2) NOVOXIM-500 0,5g", "label": "drugname", "box": [44, 438, 281, 466], "mapping": 10},
              {"id": 5, "text": "SL: 20 Viên", "label": "quantity", "box": [595, 439, 708, 461]},
              {"id": 6, "text": "3) HOẠT HUYẾT DƯỠNG NÃO 150mg+20mg", "label": "drugname", "box": [45, 488, 501, 518], "mapping": 64},
              {"id": 7, "text": "SL: 20 Viên", "label": "quantity", "box": [595, 491, 708, 513]},
              {"id": 8, "text": "Tối 2 Viên", "label": "usage", "box": [625, 518, 700, 536]},
              {"id": 9, "text": "Sáng 2 Viên", "label": "usage", "box": [289, 519, 376, 540]}
            ]""",
            encoding="utf-8",
        )
        gt = parse_vaipe_ground_truth(p)

    assert len(gt.medications) == 3
    assert gt.medications[0].drug_name == "RENAPRIL"
    assert gt.medications[0].strength.lower() == "5mg"
    assert gt.medications[0].quantity == 28
    assert gt.medications[1].drug_name == "NOVOXIM-500"
    assert gt.medications[1].strength == "0,5g"
    # Verify left-to-right sorting by x1 even when 'Tối 2 Viên' precedes 'Sáng 2 Viên' in JSON
    assert gt.medications[2].instructions == "Sáng 2 Viên, Tối 2 Viên"


def test_cer_wer_and_normalized_five_field_match(tmp_path):
    cer, c_edits, c_len = compute_cer("RENAPRIL 5mg", "RENAPRIL 5mg")
    assert cer == 0.0 and c_edits == 0 and c_len == 12

    wer, w_edits, w_len = compute_wer("Sáng 1 Viên Tối 1 Viên", "Sáng 2 Viên Tối 1 Viên")
    assert w_edits == 1 and w_len == 6 and round(wer, 4) == round(1 / 6, 4)

    p = tmp_path / "gt.json"
    p.write_text(
        """[
          {"id": 1, "text": "1) NOVOXIM-500 0,5g", "label": "drugname", "box": [10, 100, 200, 120]},
          {"id": 2, "text": "SL: 20 Viên", "label": "quantity", "box": [400, 100, 500, 120]},
          {"id": 3, "text": "Sáng 1 Viên", "label": "usage", "box": [100, 130, 220, 150]}
        ]""",
        encoding="utf-8",
    )
    gt = parse_vaipe_ground_truth(p)
    pred = OcrPredictionRecord(
        sample_id="gt",
        raw_text="1) NOVOXIM-500 500mg\nSL: 20 Vien\nSang 1 Vien",
        medications=[
            MedicationFields(
                drug_name="NOVOXIM-500",
                strength="500mg",
                quantity=20,
                unit="Vien",
                instructions="Sang 1 Vien",
            )
        ],
    )
    res = evaluate_sample(gt, pred, M2ThresholdSettings())
    assert res.all5_exact_strict == 0
    assert res.all5_exact_norm == 1


def test_fallback_tracking_low_confidence_and_no_fallback():
    settings = M2ThresholdSettings()
    calls = []

    def fake_extract(image_source, mode, preprocess, use_mock):
        calls.append(mode)
        if mode == "printed":
            return PrescriptionData(
                raw_text="blurry",
                medications=[MedicationItem(drug_name="Panadol", strength="500mg", confidence=0.40)],
            )
        return PrescriptionData(
            raw_text="clear",
            medications=[MedicationItem(drug_name="Panadol", strength="500mg", confidence=0.95)],
        )

    rec = run_ocr_with_fallback_tracking(
        image_path="dummy.png",
        sample_id="s1",
        settings=settings,
        requested_mode="printed",
        extract_fn=fake_extract,
        allow_fallback=True,
    )
    assert calls == ["printed", "vlm"]
    assert rec.fallback_triggered is True
    assert rec.actual_mode == "vlm"
    assert rec.fallback_reason and rec.fallback_reason.startswith("low_confidence")

    calls.clear()
    rec_no_fb = run_ocr_with_fallback_tracking(
        image_path="dummy.png",
        sample_id="s2",
        settings=settings,
        requested_mode="printed",
        extract_fn=fake_extract,
        allow_fallback=False,
    )
    assert calls == ["printed"]
    assert rec_no_fb.fallback_triggered is False
    assert rec_no_fb.actual_mode == "printed"


def test_catalog_index_speed_and_lasa_safety():
    # Build a synthetic 2,500-drug catalog + real LASA pairs to verify indexed lookup speed & accuracy
    records = [
        DrugCandidateRecord(
            drug_id=f"synth:{i}",
            brand_name=f"Synthomed-{i} 10mg",
            generic_name=f"Syntheticum-{i % 200}",
            strength="10mg",
        )
        for i in range(2500)
    ]
    records.extend([
        DrugCandidateRecord("d_panadol", "Panadol", generic_name="Acetaminophen", strength="500mg"),
        DrugCandidateRecord("d_panadol_sui", "Panadol Viên Sủi", generic_name="Acetaminophen", strength="500mg"),
        DrugCandidateRecord("d_prednisolone", "Prednisolone 5mg", generic_name="Prednisolone", strength="5mg"),
        DrugCandidateRecord("d_glucofine", "Glucofine 1000mg", generic_name="Metformin", strength="--"),
    ])

    t0 = time.perf_counter()
    index = DrugCatalogIndex(records)
    resolver = DrugEntityResolver(M2ThresholdSettings.load())

    # 1. Exact brand wins over dosage-form variant & resolves in milliseconds
    t_q = time.perf_counter()
    out_valid = resolver.resolve("Panadol", "0,5g", index)
    dt_ms = (time.perf_counter() - t_q) * 1000.0
    assert out_valid.resolution_status == "MATCHED"
    assert out_valid.candidate_drug_id == "d_panadol"
    assert dt_ms < 50.0, f"Expected fast indexed lookup, took {dt_ms:.2f}ms"

    # 2. Curated LASA trap: Prednisone must NEVER auto-match Prednisolone
    out_lasa = resolver.resolve("Prednisone", "5mg", index)
    assert out_lasa.resolution_status == "AMBIGUOUS"
    assert out_lasa.candidate_drug_id is None
    assert out_lasa.lasa.is_lasa_risk is True

    # 3. Placeholder '--' strength falls back to embedded '1000mg' in brand_name and catches conflict
    out_placeholder = resolver.resolve("Metformin", "250mg", index)
    assert out_placeholder.resolution_status == "AMBIGUOUS"
    assert out_placeholder.candidate_drug_id is None
    assert (time.perf_counter() - t0) < 2.0


def test_opencv_preprocessing_sub_3s_latency_and_paddle_cpu_kwargs(monkeypatch):
    import numpy as np
    from types import SimpleNamespace
    from app.services.ocr import ocr
    from app.services.ocr.preprocessing import preprocess_image_array

    # Simulate a high-res 3000x4000 noisy camera prescription image with wide white margins
    rng = np.random.default_rng(7)
    canvas = rng.integers(235, 255, size=(3000, 4000, 3), dtype=np.uint8)
    for row_y in range(600, 2000, 120):
        canvas[row_y : row_y + 18, 500:2800] = 20

    t0 = time.perf_counter()
    processed = preprocess_image_array(canvas)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert processed.ndim == 3 and processed.shape[2] == 3 and processed.dtype == np.uint8
    assert max(processed.shape[:2]) <= 1280
    assert elapsed_ms < 500.0, f"OpenCV preprocessing should stay well under 3000ms, got {elapsed_ms:.1f}ms"

    # Verify PrintedOCREngine passes mobile detector & CPU acceleration flags cleanly
    captured_kwargs = {}

    class RecordingPaddleOCR:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)

        def predict(self, input):
            assert isinstance(input, np.ndarray)
            return [
                SimpleNamespace(
                    json={
                        "res": {
                            "rec_texts": ["1) Panadol 500mg"],
                            "rec_scores": [0.97],
                            "rec_boxes": [[10, 10, 200, 40]],
                        }
                    }
                )
            ]

    monkeypatch.setattr(ocr, "HAS_PADDLE", True)
    monkeypatch.setattr(ocr, "PaddleOCR", RecordingPaddleOCR, raising=False)
    ocr._PADDLE_CACHE.clear()

    engine = ocr.PrintedOCREngine(lang="vi", device="cpu", use_mock=False)
    lines = engine.extract_lines(processed)
    assert len(lines) == 1
    assert captured_kwargs.get("text_detection_model_name") == "PP-OCRv5_mobile_det"
    assert captured_kwargs.get("enable_mkldnn") is True
    assert captured_kwargs.get("text_det_limit_side_len") == 1280
