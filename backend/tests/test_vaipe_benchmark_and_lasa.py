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
    assert captured_kwargs.get("text_recognition_model_name") == "latin_PP-OCRv5_mobile_rec"
    assert captured_kwargs.get("enable_mkldnn") is True
    assert captured_kwargs.get("text_det_limit_side_len") == 1280


def test_printed_parser_instructions_glued_index_and_parenthesized_brands():
    from app.services.ocr.extraction import parse_ocr_lines_to_prescription
    from app.services.ocr.vaipe_benchmark import reparse_prediction_from_raw_text

    # Real PaddleOCR-style lines with dropped U+1EA0-U+1EF9 glyphs, glued row index,
    # comma-separated compound strength, and 'Generic (Brand)' parenthesized names.
    raw_lines = [
        {"text": "Chn đoán: I10 - Tăng huyt áp vô căn", "confidence": 0.96},
        {"text": "1) RENAPRIL 5MG 5mg", "confidence": 0.96},
        {"text": "SL: 28 Viên", "confidence": 0.98},
        {"text": "Ghi chú Ung :", "confidence": 0.95},
        {"text": "Sáng 1 Viên", "confidence": 0.97},
        {"text": "2VIPREDNI 16MG 16mg", "confidence": 0.95},
        {"text": "SL: 10 Viên", "confidence": 0.98},
        {"text": "Ghi chú Ung :", "confidence": 0.95},
        {"text": "3 ) HOT HUYT DUNG NÃO 150mg, 20mg", "confidence": 0.95},
        {"text": "SL: 20 Viên", "confidence": 0.98},
        {"text": "Ghi chú Ung :", "confidence": 0.95},
        {"text": "Sáng 2 Viên", "confidence": 0.97},
        {"text": "Ti 2 Viên", "confidence": 0.96},
        {"text": "4 ) Atorvastatin (Atoris 20mg) 20mg", "confidence": 0.97},
        {"text": "SL: 30 Viên", "confidence": 0.98},
        {"text": "Ghi chú Ung sau khi ăn :", "confidence": 0.95},
        {"text": "Chiu 1 Viên", "confidence": 0.96},
        {"text": "Cng khon: 4 khon", "confidence": 0.95},
        {"text": "Li đn đơn thuc:", "confidence": 0.95},
    ]
    parsed = parse_ocr_lines_to_prescription(raw_lines)
    assert parsed.diagnosis == "I10 - Tăng huyt áp vô căn"
    assert len(parsed.medications) == 4

    assert parsed.medications[0].drug_name == "RENAPRIL"
    assert parsed.medications[0].instructions == "Sáng 1 Viên"

    # Glued index '2VIPREDNI' detected as row 2; bare 'Ghi chú Ung :' yields None (empty)
    assert parsed.medications[1].drug_name == "VIPREDNI"
    assert parsed.medications[1].quantity == 10
    assert parsed.medications[1].instructions is None

    # 'Ti 2 Viên' is preserved (not eaten as quantity), restored to 'Tối 2 Viên', and footer is excluded
    assert parsed.medications[2].strength == "150mg,20mg"
    assert parsed.medications[2].instructions == "Sáng 2 Viên, Tối 2 Viên"

    # Parenthesized brand '(Atoris 20mg)' kept as '(Atoris)', meal timing retained as prefix
    assert parsed.medications[3].drug_name == "Atorvastatin (Atoris)"
    assert parsed.medications[3].strength == "20mg"
    assert parsed.medications[3].instructions == "Uống sau khi ăn: Chiều 1 Viên"

    reparsed = reparse_prediction_from_raw_text(
        OcrPredictionRecord(
            sample_id="s_reparse",
            raw_text="\n".join(x["text"] for x in raw_lines),
            medications=[],
            actual_mode="printed",
            avg_confidence=0.96,
        )
    )
    assert len(reparsed.medications) == 4
    assert reparsed.medications[1].instructions == ""
    assert reparsed.medications[2].instructions == "Sáng 2 Viên, Tối 2 Viên"

    # Verify resilience when PaddleOCR emits Pinyin/macron accents ('Viēn', 'Vién', 'Vien', 'Viēen'),
    # fullwidth parentheses ('2）SAVIPROLOL55mg'), and O-for-0 strength glitches ('3Omg', 'O,5g').
    pinyin_lines = [
        {"text": "1) PYME DIAPRO MR 3Omg", "confidence": 0.92},
        {"text": "SL: 30 Viēen", "confidence": 0.92},
        {"text": "Ghi chú Uóng truóc khi ǎn:", "confidence": 0.92},
        {"text": "Sáng 1 Viēn", "confidence": 0.92},
        {"text": "2）SAVIPROLOL55mg", "confidence": 0.92},
        {"text": "SL:60viēn", "confidence": 0.92},
        {"text": "Sáng 1 viēn", "confidence": 0.92},
        {"text": "Chièu 1 viēn", "confidence": 0.92},
        {"text": "3) HAPENXIN CAPSULES O,5g", "confidence": 0.92},
        {"text": "SL: 20 Vién", "confidence": 0.92},
        {"text": "Tói 2 Viēn", "confidence": 0.92},
    ]
    p2 = parse_ocr_lines_to_prescription(pinyin_lines)
    assert len(p2.medications) == 3
    assert (p2.medications[0].drug_name, p2.medications[0].strength, p2.medications[0].quantity, p2.medications[0].unit) == (
        "PYME DIAPRO MR",
        "30mg",
        30,
        "Viên",
    )
    assert p2.medications[0].instructions == "Uống trước khi ăn: Sáng 1 Viên"
    assert (p2.medications[1].drug_name, p2.medications[1].strength, p2.medications[1].quantity, p2.medications[1].unit) == (
        "SAVIPROLOL 5",
        "5mg",
        60,
        "Viên",
    )
    assert p2.medications[1].instructions == "Sáng 1 viên, Chiều 1 viên"
    assert (p2.medications[2].drug_name, p2.medications[2].strength, p2.medications[2].quantity, p2.medications[2].unit) == (
        "HAPENXIN CAPSULES",
        "0,5g",
        20,
        "Viên",
    )
    assert p2.medications[2].instructions == "Tối 2 Viên"


def test_vaipe_gt_below_row_quantity_and_same_line_usage_sorting(tmp_path):
    p = tmp_path / "VAIPE_LAYOUT2.json"
    p.write_text(
        """[
          {"id": 1, "text": "1) Telmisartan % hydroclorothiazid (Hangitor plus) 40mg+12,5mg", "label": "drugname", "box": [37, 515, 950, 560]},
          {"id": 2, "text": "Uống: Sáng 1 viên", "label": "usage", "box": [282, 585, 734, 622]},
          {"id": 3, "text": "SL: 80 viên", "label": "quantity", "box": [42, 590, 190, 617]},
          {"id": 4, "text": "2) Atorvastatin (Atoris 20mg) 20mg", "label": "drugname", "box": [35, 645, 545, 685]},
          {"id": 5, "text": "SL: 20 Viên", "label": "quantity", "box": [42, 717, 197, 745]},
          {"id": 6, "text": "Chiều 2 Viên", "label": "usage", "box": [767, 867, 905, 895]},
          {"id": 7, "text": "Sáng 2 Viên", "label": "usage", "box": [430, 870, 560, 900]}
        ]""",
        encoding="utf-8",
    )
    gt = parse_vaipe_ground_truth(p)
    assert len(gt.medications) == 2
    assert gt.medications[0].quantity == 80
    assert gt.medications[0].unit == "viên"
    assert gt.medications[1].drug_name == "Atorvastatin (Atoris)"
    assert gt.medications[1].quantity == 20
    assert gt.medications[1].instructions == "Sáng 2 Viên, Chiều 2 Viên"


def test_entity_resolver_parenthesized_brand_pack_size_and_deglued_strength():
    catalog = DrugCatalogIndex([
        DrugCandidateRecord("d_gold", "Golddicron", generic_name="Gliclazide", strength="30mg"),
        DrugCandidateRecord("d_glic80", "Gliclazid", generic_name="Gliclazide", strength="80mg"),
        DrugCandidateRecord("d_diam", "Diamicron MR", generic_name="Gliclazide", strength="30mg"),
        DrugCandidateRecord("d_kav5", "Kavasdin 5", generic_name="Amlodipine", strength="5mg"),
        DrugCandidateRecord("d_para", "Paracetamol 500mg", generic_name="Paracetamol", strength="500mg"),
        DrugCandidateRecord("d_panto", "Pantoprazole 40mg", generic_name="Pantoprazole", strength="40mg"),
    ])
    resolver = DrugEntityResolver(M2ThresholdSettings.load())

    # 1. 'Generic (Brand)' resolves directly to the 30mg brand instead of conflicting with 80mg generic
    out_paren = resolver.resolve("Gliclazid (Golddicron)", "30mg", catalog)
    assert out_paren.resolution_status == "MATCHED"
    assert out_paren.candidate_drug_id == "d_gold"

    # 2. Pack-size ("60'S") and English dosage form ("TAB") stripped in core name
    out_pack = resolver.resolve("DIAMICRON MR TAB 60'S", "30MG", catalog)
    assert out_pack.resolution_status == "MATCHED"
    assert out_pack.candidate_drug_id == "d_diam"

    # 3. Trailing strength number glued to brand ('KAVASDIN5' + '5mg') matches 'Kavasdin 5',
    #    whereas OCR '1'->'l' typo ('Paracetamo1' + '500mg') stays AMBIGUOUS under LASA guard.
    out_kav = resolver.resolve("KAVASDIN5", "5mg", catalog)
    assert out_kav.resolution_status == "MATCHED"
    assert out_kav.candidate_drug_id == "d_kav5"

    out_typo = resolver.resolve("Paracetamo1", "500mg", catalog)
    assert out_typo.resolution_status == "AMBIGUOUS"
    assert out_typo.candidate_drug_id is None


def test_benchmark_cli_preserves_valid_artifacts_when_all_samples_fail(tmp_path):
    import importlib.util
    import json

    cli_path = REPO_ROOT / "scripts" / "benchmark_vaipe_ocr.py"
    spec = importlib.util.spec_from_file_location("benchmark_vaipe_ocr", cli_path)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    lbl_dir = tmp_path / "labels"
    lbl_dir.mkdir()
    (lbl_dir / "S0.json").write_text(
        '[{"id": 1, "text": "1) RENAPRIL 5mg", "label": "drugname", "box": [10, 10, 200, 30]}]',
        encoding="utf-8",
    )

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    valid_preds = {
        "predictions": [
            {
                "sample_id": "S0",
                "raw_text": "1) RENAPRIL 5mg",
                "medications": [{"drug_name": "RENAPRIL", "strength": "5mg"}],
                "requested_mode": "printed",
                "actual_mode": "printed",
                "latency_ms": 120.0,
                "avg_confidence": 0.96,
            }
        ]
    }
    (out_dir / "ocr_predictions.json").write_text(json.dumps(valid_preds), encoding="utf-8")

    # Running without images causes 100% 'image_file_not_found' failures -> must NOT overwrite valid preds
    rc = cli.main(["--labels-dir", str(lbl_dir), "--output-dir", str(out_dir)])
    assert rc == 2
    preserved = json.loads((out_dir / "ocr_predictions.json").read_text(encoding="utf-8"))
    assert preserved["predictions"][0]["actual_mode"] == "printed"
    assert (out_dir / "failed_last_run" / "summary.json").exists()
