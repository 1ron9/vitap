"""Adversarial unit & regression test suite for M2 OCR extraction, normalization, and hybrid guards."""

import pytest
from PIL import Image

from app.services.ocr.extraction import (
    _normalize_vi_ocr_instructions,
    parse_medication_line,
    parse_ocr_lines_to_prescription,
)
from app.services.ocr.ocr import _accept_vietocr_text, _crop_bbox, _needs_vietocr
from app.services.ocr.preprocessing import deskew_image, preprocess_image, resize_image


def _lines(*texts: str):
    return [{"text": t, "confidence": 0.9, "bbox": [10, i * 20, 400, i * 20 + 16]} for i, t in enumerate(texts)]


# ==============================================================================
# Group 1 (12 cases): Adversarial line structure, corrupted prefixes & phantom drugs
# ==============================================================================


@pytest.mark.parametrize(
    "raw_line,expected_name,expected_strength",
    [
        ("1 M Metformin (Metformin 500) 500mg", "Metformin (Metformin 500)", "500mg"),
        (") Paracetamol (Partamol Tab.) 500mg", "Paracetamol (Partamol Tab.)", "500mg"),
        (") Bisoprolol (SaviProlol 2,5) 2,5mg", "Bisoprolol (SaviProlol 2,5)", "2,5mg"),
        ("I) Paracetamol 500mg", "Paracetamol", "500mg"),
        ("l. Amoxicillin 500mg", "Amoxicillin", "500mg"),
        ("01. Enalapril 5mg", "Enalapril", "5mg"),
        ("1/ Metformin 500mg", "Metformin", "500mg"),
        ("10) Amlodipin 5mg", "Amlodipin", "5mg"),
        ("15. Losartan 50mg", "Losartan", "50mg"),
    ],
)
def test_adversarial_corrupted_line_prefixes_are_stripped(raw_line, expected_name, expected_strength):
    rx = parse_ocr_lines_to_prescription(_lines(raw_line, "SL: 30 Viên"))
    assert len(rx.medications) == 1
    assert rx.medications[0].drug_name == expected_name
    assert rx.medications[0].strength == expected_strength
    assert rx.medications[0].quantity == 30


@pytest.mark.parametrize(
    "non_med_lines",
    [
        # Lab values & vitals containing units (mmol, mmHg, kg) must never become phantom drugs
        ["Đường huyết: 7.5 mmol/L", "Huyết áp: 130/80 mmHg", "Cân nặng: 60 kg", "Thân nhiệt: 37°C"],
        # Standalone quantities / instructions appearing before any drug must never become phantom drugs
        ["SL: 90 Viên", "Số lượng: 30 Viên", "Uống sau khi ăn", "Ghi chú:", "Sáng 1 Viên, Chiều 1 Viên"],
        # Dates, ratios, barcodes, and punctuation noise must never become phantom drugs
        ["1/1", "04/06/2021 10:42:39", "60471/2019", "---", "..."],
    ],
)
def test_non_medication_headers_labs_and_orphan_lines_never_create_phantom_drugs(non_med_lines):
    rx = parse_ocr_lines_to_prescription(_lines(*non_med_lines))
    assert rx.medications == []


# ==============================================================================
# Group 2 (12 cases): Adversarial dosage, strength, and quantity vs per-dose traps
# ==============================================================================


@pytest.mark.parametrize(
    "line,expected_name,expected_strength,expected_qty,expected_unit",
    [
        ("1. Concor 2,5 2,5mg - SL: 30 Viên", "Concor 2,5", "2,5mg", 30, "Viên"),
        ("2. Cefalexin (Firstlexin 500) 0,5g - SL: 20 Viên", "Cefalexin (Firstlexin 500)", "0,5g", 20, "Viên"),
        ("3. TROYSAR AM 5mg+50mg - SL: 30 Viên", "TROYSAR AM", "5mg+50mg", 30, "Viên"),
        ("4. BỒ GAN P/H 125mg+100mg+25mg - SL: 40 Viên", "BỒ GAN P/H", "125mg+100mg+25mg", 40, "Viên"),
        ("5. Augmentin 500mg/125mg - SL: 14 Viên", "Augmentin", "500mg/125mg", 14, "Viên"),
        ("6. Vitamin D3 1000UI - SL: 1 Lọ", "Vitamin D3", "1000UI", 1, "Lọ"),
        ("7. Vitamin B12 50 µg - SL: 20 Ống", "Vitamin B12", "50µg", 20, "Ống"),
        ("8. Hydrocortisone 1% - SL: 1 Tuýp", "Hydrocortisone", "1%", 1, "Tuýp"),
        ("9. STACETAM 800MG - SL: 20 Viên", "STACETAM", "800MG", 20, "Viên"),
        ("10. GLUCOFAST 500 500mg - SL: 64 Viên - Sáng 1 Viên Chiều 1 Viên", "GLUCOFAST 500", "500mg", 64, "Viên"),
        ("11. LAZIBET MR 60 60mg - SL: 32 Viên - Sáng 1 Viên", "LAZIBET MR 60", "60mg", 32, "Viên"),
        ("12. Paracetamol 500mg - Sáng 2 viên, Tối 1 viên", "Paracetamol", "500mg", None, None),
    ],
)
def test_adversarial_strength_and_quantity_disambiguation(
    line, expected_name, expected_strength, expected_qty, expected_unit
):
    med = parse_medication_line(line)
    assert med is not None
    assert med.drug_name == expected_name
    assert med.strength == expected_strength
    assert med.quantity == expected_qty
    assert med.unit == expected_unit


# ==============================================================================
# Group 3 (12 cases): Adversarial Vietnamese CTC corruption & negative guards
# ==============================================================================


@pytest.mark.parametrize(
    "raw_instr,expected_instr",
    [
        # Real DB bug from BHYT scan (line 3 ENALAPRIL)
        ("Ghi chú; ú  ốống trước khi ăn:; Sáng 1 Viên", "Ghi chú: Uống trước khi ăn; Sáng 1 Viên"),
        ("Ghi chú; uốống sau khi ăn:; Sáng 2 Viên", "Ghi chú: Uống sau khi ăn; Sáng 2 Viên"),
        ("Uốg trước khi ăn 30 phút", "Uống trước khi ăn 30 phút"),
        ("Uông sau ăn", "Uống sau ăn"),
        ("Ung trực khi ăn : SÁNG 1 viên CHIU 1 viên, 2 ln/ngy", "Uống trước khi ăn : SÁNG 1 viên CHIỀU 1 viên, 2 lần/ngày"),
        ("UNG sau ăn, CHIU 1 viên", "UỐNG sau ăn, CHIỀU 1 viên"),
        ("Ghi chú; Uống sau khi ăn:; Sáng 1 Viên", "Ghi chú: Uống sau khi ăn; Sáng 1 Viên"),
        ("Ghi chú   Uống   trước   khi   ăn", "Ghi chú Uống trước khi ăn"),
        # Negative tests: valid Vietnamese/medical words must NOT be corrupted
        ("Uống khi đau bụng sau ăn", "Uống khi đau bụng sau ăn"),
        ("Không dùng cho người đau lưng", "Không dùng cho người đau lưng"),
        ("Nhỏ trực tiếp vào mắt, 2 lần đầu", "Nhỏ trực tiếp vào mắt, 2 lần đầu"),
        ("Uống nhiều nước sau khi ăn", "Uống nhiều nước sau khi ăn"),
    ],
)
def test_adversarial_vi_instruction_normalization_and_negative_guards(raw_instr, expected_instr):
    assert _normalize_vi_ocr_instructions(raw_instr) == expected_instr


# ==============================================================================
# Group 4 (8 cases): Multi-line adversarial prescriptions (real DB replays)
# ==============================================================================


def test_replay_real_bhyt_4_drug_prescription_with_line3_ctc_corruption():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "PK Số 5.1 [TĐ]",
            "Số phiếu 60471/2019",
            "TOA THUỐC BHYT",
            "Cận lâm sàng: Định lượng Glucose 7.5 mmol/L",
            "Chẩn đoán: E11 - Bệnh đái tháo đường; I10 - Tăng huyết áp",
            "1) GLUCOFAST 500 500mg",
            "SL: 64 Viên",
            "Ghi chú Uống sau khi ăn:",
            "Sáng 1 Viên",
            "Chiều 1 Viên",
            "2) LAZIBET MR 60 60mg",
            "SL: 32 Viên",
            "Ghi chú Uống trước khi ăn:",
            "Sáng 1 Viên",
            "3) ENALAPRIL 5mg",
            "SL: 32 Viên",
            "Ghi chú",
            "ú  ốống trước khi ăn:",
            "Sáng 1 Viên",
            "4) METRONIDAZOL 250mg",
            "SL: 20 Viên",
            "Ghi chú",
            "Uống sau khi ăn",
            "Sáng 2 Viên",
            "Chiều 2 Viên",
            "Cộng khoản: 4 khoản",
            "Lời dặn đơn thuốc:",
            "Ngày hẹn tái khám: Thứ hai, 28/10/2019",
            "BS. Hoàng Thị Hường",
            "04/06/2021 10:42:39",
        )
    )
    assert len(rx.medications) == 4
    assert [m.drug_name for m in rx.medications] == [
        "GLUCOFAST 500",
        "LAZIBET MR 60",
        "ENALAPRIL",
        "METRONIDAZOL",
    ]
    assert [m.quantity for m in rx.medications] == [64, 32, 32, 20]
    assert rx.medications[2].instructions == "Ghi chú: Uống trước khi ăn; Sáng 1 Viên"


def test_replay_real_db_1m_metformin_no_phantom_sl_or_uong_drugs():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "1 M Metformin (Metformin 500) 500mg",
            "SL: 90 Viên",
            "Uống sau khi ăn",
            "Sáng 2 Viên Tối 1 Viên",
            ") Bisoprolol (SaviProlol 2,5) 2,5mg",
            "SL: 30 Viên",
            "Uống",
            "SÁNG 1 Viên",
        )
    )
    assert len(rx.medications) == 2
    assert rx.medications[0].drug_name == "Metformin (Metformin 500)"
    assert rx.medications[0].quantity == 90
    assert "Uống sau khi ăn" in (rx.medications[0].instructions or "")
    assert rx.medications[1].drug_name == "Bisoprolol (SaviProlol 2,5)"
    assert rx.medications[1].strength == "2,5mg"
    assert rx.medications[1].quantity == 30


def test_fallback_unnumbered_drug_opens_block_for_following_sl_and_usage():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "Metformin (Metformin 500) 500mg",
            "SL: 60 Viên",
            "Uống sau khi ăn",
            "Sáng 1 Viên Chiều 1 Viên",
        )
    )
    assert len(rx.medications) == 1
    assert rx.medications[0].drug_name == "Metformin (Metformin 500)"
    assert rx.medications[0].quantity == 60
    assert "Sáng 1 Viên Chiều 1 Viên" in (rx.medications[0].instructions or "")


def test_herbal_multi_ingredient_long_name_with_commas_and_parens():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "4) Đinh lăng, bạch quả (Hoạt huyết dưỡng não) 150mg+20mg",
            "SL: 20 Viên",
            "Uống Sáng 2 viên Chiều 2 viên",
        )
    )
    assert len(rx.medications) == 1
    assert rx.medications[0].drug_name == "Đinh lăng, bạch quả (Hoạt huyết dưỡng não)"
    assert rx.medications[0].strength == "150mg+20mg"
    assert rx.medications[0].quantity == 20


def test_fragmented_5_box_instruction_block_stays_attached_and_ignores_noise():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "1. Amlodipin 5mg",
            "---",
            "SL: 30 Viên",
            "1/1",
            "Ghi chú",
            "Uống sau khi ăn",
            "Sáng 1 Viên",
        )
    )
    assert len(rx.medications) == 1
    assert rx.medications[0].quantity == 30
    assert "---" not in (rx.medications[0].instructions or "")
    assert "1/1" not in (rx.medications[0].instructions or "")


def test_footer_variants_stop_accumulation_cleanly():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "1. Losartan 50mg",
            "SL: 30 Viên",
            "Sáng 1 Viên",
            "Lời dặn đơn thuốc: Ăn nhạt, tái khám sau 30 ngày",
            "Bác sĩ điều trị: BS. Trần Văn B",
        )
    )
    assert len(rx.medications) == 1
    assert "Ăn nhạt" not in (rx.medications[0].instructions or "")
    assert "BS." not in (rx.medications[0].instructions or "")


def test_zero_quantity_sl_is_ignored_safely():
    med = parse_medication_line("1. Omeprazole 20mg - SL: 0 Viên - Sáng 1 viên")
    assert med is not None
    assert med.quantity is None


def test_decimal_strength_at_line_start_not_eaten_by_line_prefix():
    med = parse_medication_line("2.5mg Bisoprolol - SL: 30 Viên")
    assert med is not None
    assert med.strength == "2.5mg"
    assert med.drug_name == "Bisoprolol"


# ==============================================================================
# Group 5 (10 cases): Hybrid PaddleOCR + VietOCR guard & preprocessing boundaries
# ==============================================================================


@pytest.mark.parametrize(
    "viet_text,viet_conf,paddle_text,paddle_conf,expected",
    [
        # Repetition loop of accented Vietnamese syllable
        ("ốống ốống ốống ốống", 0.85, "Uống", 0.80, False),
        # Punctuation-only garbage when PaddleOCR has real text
        ("---", 0.99, "SL: 30 Viên", 0.90, False),
        ("...", 0.95, "ENALAPRIL 5mg", 0.88, False),
        # Blank / whitespace-only output
        ("   ", 0.99, "Paracetamol", 0.90, False),
        # Valid accented Vietnamese correction accepted
        ("Uống trước khi ăn", 0.92, "Ung truc khi an", 0.88, True),
    ],
)
def test_vietocr_accept_guard_adversarial_cases(viet_text, viet_conf, paddle_text, paddle_conf, expected):
    assert _accept_vietocr_text(viet_text, viet_conf, paddle_text, paddle_conf) is expected


def test_crop_bbox_handles_empty_tiny_and_out_of_bounds_safely():
    img = Image.new("RGB", (100, 50), color=(255, 255, 255))
    assert _crop_bbox(img, None) is None
    assert _crop_bbox(img, [10, 10, 11, 11], pad=0) is None
    cropped = _crop_bbox(img, [-20, -10, 150, 80], pad=3)
    assert cropped is not None
    assert cropped.size == (100, 50)


def test_crop_bbox_handles_4_point_polygon():
    img = Image.new("RGB", (200, 100), color=(255, 255, 255))
    poly = [[10, 10], [80, 12], [78, 32], [12, 30]]
    cropped = _crop_bbox(img, poly, pad=2)
    assert cropped is not None
    assert cropped.size == (74, 26)


def test_preprocessing_blank_white_and_tiny_images_do_not_crash():
    blank = Image.new("RGB", (300, 300), color=(255, 255, 255))
    out_blank = deskew_image(blank)
    assert out_blank.size == (300, 300)

    tiny = Image.new("RGB", (10, 10), color=(240, 240, 240))
    out_tiny = preprocess_image(tiny)
    assert out_tiny.size == (10, 10)


def test_preprocessing_oversized_image_preserves_aspect_ratio():
    huge = Image.new("RGB", (4000, 2000), color=(255, 255, 255))
    resized = resize_image(huge, max_side=1600)
    assert resized.size == (1600, 800)


def test_needs_vietocr_routes_low_conf_numbers_and_vietnamese_text():
    assert _needs_vietocr("", 0.0) is True
    assert _needs_vietocr("28/10/2019", 0.96) is False
    assert _needs_vietocr("28/10/2019", 0.55) is True


# ==============================================================================
# Group 6: Root-cause fixes (reading-order clustering, semantic split, fallback)
# ==============================================================================


def test_sort_lines_reading_order_clusters_same_row_across_quantization_boundary():
    from app.services.ocr.ocr import _sort_lines_reading_order

    # With median height = 25, row_tol = 15.0; y=449.5 and y=450.5 straddle 450 = 30 * 15
    lines = [
        {"text": "Chiều 2 Viên", "confidence": 0.9, "bbox": [420, 437.0, 560, 462.0]},
        {"text": "Ghi chú Uống", "confidence": 0.9, "bbox": [40, 438.0, 180, 463.0]},
        {"text": "Sáng 2 Viên", "confidence": 0.9, "bbox": [220, 437.8, 360, 462.8]},
    ]
    ordered = _sort_lines_reading_order(lines)
    assert [x["text"] for x in ordered] == ["Ghi chú Uống", "Sáng 2 Viên", "Chiều 2 Viên"]


def test_double_punct_prefix_and_unindexed_strength_line_split_into_separate_meds():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "1 ) Amoxicilin (Fabamox 500) 500mg",
            "SL: 16 Viên",
            "Uống Sáng 2 Viên Chiều 2 Viên",
            "2.) Paracetamol (Partamol Tab.) 500mg",
            "SL: 08 Viên",
            "Uống Sáng 1 Viên Chiều 1 Viên",
            "Metronidazol (Metronidazol 250) 250 mg",
            "SL: 16 Viên",
            "Uống Sáng 2 Viên Chiều 2 Viên",
        )
    )
    assert len(rx.medications) == 3
    assert [m.drug_name for m in rx.medications] == [
        "Amoxicilin (Fabamox 500)",
        "Paracetamol (Partamol Tab.)",
        "Metronidazol (Metronidazol 250)",
    ]
    assert [m.quantity for m in rx.medications] == [16, 8, 16]
    assert "Paracetamol" not in (rx.medications[0].instructions or "")


def test_detect_structural_anomalies_flags_merged_med_and_count_mismatch():
    from app.services.ocr.extraction import detect_structural_anomalies
    from app.services.ocr.schemas import MedicationItem

    meds = [
        MedicationItem(
            drug_name="Amoxicilin (Fabamox 500)",
            strength="500mg",
            quantity=16,
            unit="Viên",
            instructions="Uống Sáng 2 Viên; 2.) Paracetamol 500mg; SL: 08 Viên",
            confidence=0.85,
        )
    ]
    anomalies = detect_structural_anomalies(
        meds,
        raw_text="1) Amoxicilin 500mg\n2.) Paracetamol 500mg\n",
    )
    assert any(a.startswith("merged_med_in_instructions") for a in anomalies)
    assert any(a.startswith("med_count_mismatch:1/2") for a in anomalies)


def test_printed_ocr_engine_defaults_to_mobile_det_and_capped_threads_on_cpu(monkeypatch):
    from types import SimpleNamespace
    from app.services.ocr import ocr

    captured_kwargs = {}

    class FakePaddleOCR:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)

        def predict(self, input):
            return [SimpleNamespace(json={"res": {"rec_texts": [], "rec_scores": [], "rec_boxes": []}})]

    monkeypatch.setattr(ocr, "HAS_PADDLE", True)
    monkeypatch.setattr(ocr, "HAS_VIETOCR", False)
    monkeypatch.setattr(ocr, "PaddleOCR", FakePaddleOCR, raising=False)
    monkeypatch.delenv("OCR_DET_MODEL", raising=False)
    monkeypatch.delenv("OCR_REC_MODEL", raising=False)

    engine = ocr.PrintedOCREngine(lang="vi", device="cpu", use_mock=False)
    engine._init_paddle()
    assert captured_kwargs.get("text_detection_model_name") == "PP-OCRv5_mobile_det"
    assert captured_kwargs.get("text_recognition_model_name") == "latin_PP-OCRv5_mobile_rec"
    assert isinstance(captured_kwargs.get("cpu_threads"), int) and 1 <= captured_kwargs["cpu_threads"] <= 4


def test_comma_separated_compound_strength_and_decimal_strength_preserved():
    med_combo = parse_medication_line("3) HOẠT HUYẾT DƯỠNG NÃO 150mg, 20mg")
    assert med_combo is not None
    assert med_combo.drug_name == "HOẠT HUYẾT DƯỠNG NÃO"
    assert med_combo.strength == "150mg+20mg"

    med_dec = parse_medication_line("1) Hangitor plus 40mg+12,5mg - SL: 30 Viên")
    assert med_dec is not None
    assert med_dec.strength == "40mg+12,5mg"

    med_no_false = parse_medication_line("1) Paracetamol 500mg, 2 viên")
    assert med_no_false is not None
    assert med_no_false.strength == "500mg"


def test_accent_typo_footer_does_not_leak_into_instructions():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "3) PANACTOL 500mg",
            "SL: 20 Vien",
            "Ghi chú: Uống",
            "Sáng 2 Viên",
            "Chiều 2 Viên",
            "Cộng khoàn: 3 khoản",
            "Lời dẫn đơn thuốc",
        )
    )
    assert len(rx.medications) == 1
    assert rx.medications[0].quantity == 20
    assert rx.medications[0].unit == "Viên"
    assert "khoàn" not in (rx.medications[0].instructions or "").lower()
    assert "khoản" not in (rx.medications[0].instructions or "").lower()


def test_hyphenated_drug_name_is_not_split_into_instructions():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "1) DOROCRON - MR 30mg",
            "SL: 54 Vien",
            "Ghi chú",
            "Uống trước khi ăn",
            "Sáng 2 Viên",
        )
    )
    assert len(rx.medications) == 1
    assert rx.medications[0].drug_name == "DOROCRON - MR"
    assert rx.medications[0].strength == "30mg"
    assert rx.medications[0].quantity == 54
    assert rx.medications[0].unit == "Viên"
    assert "MR" not in (rx.medications[0].instructions or "")
    assert "30mg" not in (rx.medications[0].instructions or "")


def test_needs_vietocr_skips_clean_ctc_quantity_lines_and_selects_med_zone():
    from app.services.ocr.ocr import _select_vietocr_indices

    assert _needs_vietocr("SL: 40 Vien", 0.92) is False
    assert _needs_vietocr("SL: 120 Viên", 0.85) is False
    assert _needs_vietocr("SL: 40 Vien", 0.65) is True

    entries = [
        {"text": "Mã số người bệnh", "confidence": 0.95, "bbox": [10, 10, 200, 30]},
        {"text": "Cận lâm sàng: Định lượng Glucose (Máu)", "confidence": 0.92, "bbox": [10, 50, 500, 70]},
        {"text": "Chẩn đoán: E11 - Đái tháo đường", "confidence": 0.91, "bbox": [10, 90, 400, 110]},
        {"text": "1) ENALAPRIL 5mg", "confidence": 0.94, "bbox": [10, 140, 250, 160]},
        {"text": "SL: 120 Vien", "confidence": 0.95, "bbox": [10, 170, 140, 190]},
        {"text": "Sáng 1 Viên Chiều 1 Viên", "confidence": 0.90, "bbox": [10, 200, 300, 220]},
        {"text": "Cộng khoàn: 1 khoản", "confidence": 0.90, "bbox": [10, 250, 220, 270]},
        {"text": "BS. Nguyễn Văn A", "confidence": 0.95, "bbox": [300, 300, 500, 320]},
    ]
    selected = _select_vietocr_indices(entries)
    selected_texts = [entries[i]["text"] for i in selected]
    assert "Chẩn đoán: E11 - Đái tháo đường" in selected_texts
    assert "1) ENALAPRIL 5mg" in selected_texts
    assert "Sáng 1 Viên Chiều 1 Viên" in selected_texts
    assert "SL: 120 Vien" not in selected_texts
    assert "Mã số người bệnh" not in selected_texts
    assert "Cận lâm sàng: Định lượng Glucose (Máu)" not in selected_texts
    assert "Cộng khoàn: 1 khoản" not in selected_texts
    assert "BS. Nguyễn Văn A" not in selected_texts


# ==============================================================================
# Group 7: Hybrid fallback, quota guard, strength equivalence, and stage timings
# ==============================================================================


def test_hybrid_mode_keeps_clean_local_and_falls_back_on_hard_cases(monkeypatch):
    from app.services.ocr import extraction, vision_model

    vlm_calls = []
    text_llm_calls = []

    class FakePrintedEngine:
        lines_to_return = []

        def __init__(self, **kwargs):
            pass

        def extract_lines(self, img):
            return list(self.lines_to_return)

    class FakeTextLlmEngine:
        should_fail = False

        def __init__(self, **kwargs):
            self.model_name = "gemini-flash-lite-test"
            self.last_used_model = "gemini-flash-lite-test"

        def parse_raw_text(self, raw_text):
            text_llm_calls.append(raw_text)
            if self.should_fail:
                raise RuntimeError("text llm error")
            return {
                "raw_text": raw_text,
                "medications": [
                    {
                        "drug_name": "Amoxicilin",
                        "strength": "500mg",
                        "quantity": 16,
                        "unit": "Viên",
                        "instructions": "Uống Sáng 2 Viên",
                        "confidence": 0.92,
                    },
                    {
                        "drug_name": "Paracetamol",
                        "strength": "500mg",
                        "quantity": 10,
                        "unit": "Viên",
                        "instructions": "Uống khi sốt",
                        "confidence": 0.90,
                    },
                ],
            }

    class FakeVlmEngine:
        def __init__(self, **kwargs):
            self.model_name = "gemini-flash-test"
            self.last_used_model = "gemini-flash-test"

        def analyze_image(self, img):
            vlm_calls.append(1)
            return dict(vision_model.DEFAULT_MOCK_VLM_RESPONSE)

    monkeypatch.setattr(extraction, "HAS_PADDLE", True)
    monkeypatch.setattr(extraction, "PrintedOCREngine", FakePrintedEngine)
    monkeypatch.setattr(extraction, "TextLlmParserEngine", FakeTextLlmEngine)
    monkeypatch.setattr(extraction, "VisionModelEngine", FakeVlmEngine)
    monkeypatch.setattr(extraction, "_resolve_gemini_api_key", lambda: "test-key")
    img = Image.new("RGB", (60, 60), color=(255, 255, 255))

    # 1. Clean local printed prescription -> stays Tier 1 local, neither Text-LLM nor VLM called
    FakePrintedEngine.lines_to_return = [
        {"text": "1) Paracetamol 500mg", "confidence": 0.92},
        {"text": "SL: 10 Viên", "confidence": 0.95},
        {"text": "Sáng 1 Viên", "confidence": 0.90},
    ]
    res_clean = extraction.extract_prescription(img, mode="hybrid", preprocess=False, use_mock=False)
    assert res_clean.fallback_triggered is False
    assert len(text_llm_calls) == 0 and len(vlm_calls) == 0
    assert res_clean.stage_timings_ms and "total" in res_clean.stage_timings_ms

    # 2. Blurry/handwritten low-conf empty -> skips Tier 2 Text-LLM, goes straight to Tier 3 Image VLM
    FakePrintedEngine.lines_to_return = [{"text": "chữ viết tay mờ", "confidence": 0.40}]
    res_empty = extraction.extract_prescription(img, mode="hybrid", preprocess=False, use_mock=False)
    assert res_empty.fallback_triggered is True
    assert res_empty.fallback_reason == "empty_medications"
    assert len(text_llm_calls) == 0 and len(vlm_calls) == 1

    # 3. Low confidence meds -> skips Tier 2 Text-LLM, goes straight to Tier 3 Image VLM
    FakePrintedEngine.lines_to_return = [
        {"text": "1) Paracetamol 500mg", "confidence": 0.45},
        {"text": "SL: 10 Viên", "confidence": 0.50},
    ]
    res_low = extraction.extract_prescription(img, mode="hybrid", preprocess=False, use_mock=False)
    assert res_low.fallback_triggered is True
    assert (res_low.fallback_reason or "").startswith("low_confidence:")
    assert len(text_llm_calls) == 0 and len(vlm_calls) == 2

    # 4. Crisp high-conf OCR with structural anomaly (or unfamiliar table) -> Tier 2 Text-LLM solves it (NO Image VLM!)
    FakePrintedEngine.lines_to_return = [
        {"text": "1) Amoxicilin 500mg", "confidence": 0.90},
        {"text": "SL: 16 Viên", "confidence": 0.92},
        {"text": "Uống Sáng 2 Viên; Paracetamol 500mg", "confidence": 0.90},
    ]
    res_anom = extraction.extract_prescription(img, mode="hybrid", preprocess=False, use_mock=False)
    assert res_anom.fallback_triggered is True
    assert (res_anom.fallback_reason or "").startswith("text_llm:structural_anomaly:")
    assert len(text_llm_calls) == 1 and len(vlm_calls) == 2
    assert "text_llm" in (res_anom.stage_timings_ms or {})

    # 5. High-conf OCR unfamiliar table where Tier 2 Text-LLM fails -> escalates cleanly to Tier 3 Image VLM
    FakeTextLlmEngine.should_fail = True
    FakePrintedEngine.lines_to_return = [
        {"text": "Tên thuốc | ĐVT | Số lượng | Cách dùng", "confidence": 0.93},
        {"text": "Augmentin | Viên | 14 | Sáng 1 Chiều 1", "confidence": 0.91},
    ]
    res_escalate = extraction.extract_prescription(img, mode="hybrid", preprocess=False, use_mock=False)
    assert res_escalate.fallback_triggered is True
    assert res_escalate.fallback_reason == "empty_medications"
    assert len(text_llm_calls) == 2 and len(vlm_calls) == 3


def test_hybrid_mode_degrades_gracefully_when_vlm_quota_exceeded(monkeypatch):
    from app.services.ocr import extraction, vision_model

    class FakePrintedEngine:
        def __init__(self, **kwargs):
            pass

        def extract_lines(self, img):
            return [
                {"text": "1) Paracetamol 500mg", "confidence": 0.45},
                {"text": "SL: 10 Viên", "confidence": 0.50},
            ]

    class QuotaExceededVlmEngine:
        def __init__(self, **kwargs):
            self.model_name = "gemini-flash-test"
            self.last_used_model = None

        def analyze_image(self, img):
            raise vision_model.VlmQuotaExceededError("VLM budget limit reached")

    monkeypatch.setattr(extraction, "HAS_PADDLE", True)
    monkeypatch.setattr(extraction, "PrintedOCREngine", FakePrintedEngine)
    monkeypatch.setattr(extraction, "VisionModelEngine", QuotaExceededVlmEngine)
    monkeypatch.setattr(extraction, "_resolve_gemini_api_key", lambda: "test-key")
    img = Image.new("RGB", (60, 60), color=(255, 255, 255))

    res = extraction.extract_prescription(img, mode="hybrid", preprocess=False, use_mock=False)
    assert res.fallback_triggered is False
    assert (res.fallback_reason or "").startswith("vlm_quota_skipped:")
    assert len(res.medications) == 1
    assert res.medications[0].drug_name == "Paracetamol"


def test_vlm_budget_guard_enforces_rpm_and_daily_caps():
    from app.services.ocr.vision_model import VlmBudgetGuard

    guard = VlmBudgetGuard()
    assert guard.try_acquire(max_per_minute=2, max_per_day=5) == (True, None)
    assert guard.try_acquire(max_per_minute=2, max_per_day=5) == (True, None)
    ok, reason = guard.try_acquire(max_per_minute=2, max_per_day=5)
    assert ok is False and reason == "vlm_rpm_limit:2"

    guard.reset()
    assert guard.try_acquire(max_per_minute=10, max_per_day=1) == (True, None)
    ok2, reason2 = guard.try_acquire(max_per_minute=10, max_per_day=1)
    assert ok2 is False and reason2 == "vlm_daily_quota:1"


def test_service_strength_equivalence():
    from app.modules.medication.service import _extract_strength_parts

    assert _extract_strength_parts("0,5g") == _extract_strength_parts("500mg")
    assert _extract_strength_parts("150mg+20mg") == _extract_strength_parts("20mg+150mg")
    assert _extract_strength_parts("500mg") != _extract_strength_parts("500mcg")


def test_printed_ocr_engine_records_granular_stage_timings(monkeypatch):
    from types import SimpleNamespace
    from app.services.ocr import extraction, ocr

    class FakePaddleOCR:
        def __init__(self, **kwargs):
            pass

        def predict(self, input):
            return [SimpleNamespace(json={"res": {
                "rec_texts": ["1) Paracetamol 500mg", "SL: 10 Vien"],
                "rec_scores": [0.95, 0.96],
                "rec_boxes": [[10, 10, 180, 30], [10, 40, 120, 60]],
            }})]

    monkeypatch.setattr(ocr, "HAS_PADDLE", True)
    monkeypatch.setattr(ocr, "HAS_VIETOCR", False)
    monkeypatch.setattr(ocr, "PaddleOCR", FakePaddleOCR, raising=False)
    monkeypatch.setattr(extraction, "HAS_PADDLE", True)

    img = Image.new("RGB", (200, 100), color=(255, 255, 255))
    rx = extraction.extract_prescription(img, mode="printed", preprocess=False, use_mock=False)
    assert rx.stage_timings_ms is not None
    for key in ("paddle_ms", "vietocr_ms", "vietocr_crops", "paddle_lines", "img_w", "img_h", "total"):
        assert key in rx.stage_timings_ms
    assert rx.stage_timings_ms["paddle_lines"] == 2.0
    assert rx.stage_timings_ms["img_w"] == 200.0


def test_local_ocr_timeout_unblocks_fast_and_escalates_in_hybrid(monkeypatch):
    import time
    from app.core.config import settings
    from app.services.ocr import extraction, vision_model

    class HungPrintedEngine:
        def __init__(self, **kwargs):
            pass

        def extract_lines(self, img):
            time.sleep(0.5)
            return []

    class FakeVlmEngine:
        def __init__(self, **kwargs):
            self.model_name = "gemini-flash-test"
            self.last_used_model = "gemini-flash-test"

        def analyze_image(self, img):
            return dict(vision_model.DEFAULT_MOCK_VLM_RESPONSE)

    monkeypatch.setattr(extraction, "HAS_PADDLE", True)
    monkeypatch.setattr(extraction, "PrintedOCREngine", HungPrintedEngine)
    monkeypatch.setattr(extraction, "VisionModelEngine", FakeVlmEngine)
    monkeypatch.setattr(extraction, "_resolve_gemini_api_key", lambda: "test-key")
    monkeypatch.setattr(settings, "OCR_LOCAL_TIMEOUT_SECONDS", 0.08)

    img = Image.new("RGB", (60, 60), color=(255, 255, 255))

    # In printed mode: fails fast with TimeoutError instead of waiting 0.5s
    t0 = time.perf_counter()
    with pytest.raises(TimeoutError):
        extraction.extract_prescription(img, mode="printed", preprocess=False, use_mock=False)
    assert (time.perf_counter() - t0) < 0.35

    # In hybrid mode: escalates to VLM cleanly
    t1 = time.perf_counter()
    rx = extraction.extract_prescription(img, mode="hybrid", preprocess=False, use_mock=False)
    assert (time.perf_counter() - t1) < 0.35
    assert rx.fallback_triggered is True
    assert rx.fallback_reason == "engine_error:TimeoutError"
    assert len(rx.medications) >= 1


def test_strict_zone_slicing_handles_paddle_vowel_drops_in_header_and_footer():
    from app.services.ocr.ocr import _select_vietocr_indices

    entries = [
        {"text": "Khoa Khám bệnh", "confidence": 0.60, "bbox": [10, 10, 200, 30]},
        {"text": "Bốc khám Nội", "confidence": 0.55, "bbox": [10, 35, 180, 55]},
        {"text": "Th bo him y t", "confidence": 0.62, "bbox": [10, 60, 220, 80]},
        {"text": "Mch: 80", "confidence": 0.60, "bbox": [10, 85, 120, 105]},
        {"text": "Chn doan: E11 - Đái tháo đường", "confidence": 0.70, "bbox": [10, 110, 400, 130]},
        {"text": "1) EBITAC 12.5 10mg+12,5mg", "confidence": 0.90, "bbox": [10, 150, 350, 170]},
        {"text": "SL: 20 Vien", "confidence": 0.94, "bbox": [10, 180, 140, 200]},
        {"text": "Sáng 1 Viên", "confidence": 0.88, "bbox": [10, 210, 160, 230]},
        {"text": "Cng khon: 1 khon", "confidence": 0.65, "bbox": [10, 250, 200, 270]},
        {"text": "Li dn đơn thuc: tái khám", "confidence": 0.60, "bbox": [10, 280, 300, 300]},
    ]
    selected = [entries[i]["text"] for i in _select_vietocr_indices(entries)]
    assert selected == [
        "Chn doan: E11 - Đái tháo đường",
        "1) EBITAC 12.5 10mg+12,5mg",
        "Sáng 1 Viên",
    ]


def test_text_llm_pii_redaction_and_hallucination_grounding():
    from app.services.ocr.extraction import _filter_grounded_medications, _redact_pii_for_text_llm
    from app.services.ocr.schemas import MedicationItem

    raw = (
        "Họ tên: Nguyễn Văn A\n"
        "Điện thoại: 0912345678\n"
        "Thẻ bảo hiểm y tế: GD4791234567890\n"
        "Địa chỉ: 123 Nguyễn Văn Cừ, Q5\n"
        "1) Paracetamol 500mg\n"
        "SL: 10 Viên\n"
        "Sáng 1 Viên Chiều 1 Viên\n"
    )
    redacted = _redact_pii_for_text_llm(raw)
    assert "Nguyễn Văn A" not in redacted
    assert "0912345678" not in redacted
    assert "GD4791234567890" not in redacted
    assert "Paracetamol 500mg" in redacted

    meds = [
        MedicationItem(drug_name="Paracetamol", strength="500mg", quantity=10, unit="Viên", confidence=0.9),
        MedicationItem(drug_name="Metformin", strength="500mg", quantity=30, unit="Viên", confidence=0.9),
    ]
    grounded = _filter_grounded_medications(meds, raw)
    assert [m.drug_name for m in grounded] == ["Paracetamol"]


def test_inline_x_qty_unit_bullets_and_ky_ten_footer_cleaned():
    rx = parse_ocr_lines_to_prescription(
        _lines(
            "1/ Augmentin 625mg x 14 Viên",
            "Sáng 1 viên, Chiều 1 viên",
            "2/ Acetylcystein 200mg x 10 Gòi",
            "Sáng 1 gói, Chiều 1 gói",
            "BS. Kỳ tên",
        )
    )
    assert len(rx.medications) == 2
    assert rx.medications[0].drug_name == "Augmentin"
    assert rx.medications[0].strength == "625mg"
    assert rx.medications[0].quantity == 14
    assert rx.medications[0].unit == "Viên"

    assert rx.medications[1].drug_name == "Acetylcystein"
    assert rx.medications[1].strength == "200mg"
    assert rx.medications[1].quantity == 10
    assert rx.medications[1].unit == "Gói"
    assert "kỳ tên" not in (rx.medications[1].instructions or "").lower()

    bullet_med = parse_medication_line("• Atorvastatin 20mg x 30 Vién")
    assert bullet_med is not None
    assert bullet_med.drug_name == "Atorvastatin"
    assert bullet_med.strength == "20mg"
    assert bullet_med.quantity == 30
    assert bullet_med.unit == "Viên"


def test_should_fallback_triggers_when_table_layout_misses_quantities():
    from app.services.ocr.extraction import should_fallback_to_vlm, should_try_text_llm_first
    from app.services.ocr.schemas import MedicationItem, PrescriptionData

    table_parsed = PrescriptionData(
        raw_text="STT | Tên thuốc | ĐVT | SL | Cách dùng\n1 | Esomeprazol 40mg | Viên | 10 | Sáng 1 viên\n2 | Paracetamol 500mg | Viên | 15 | Khi sốt",
        medications=[
            MedicationItem(drug_name="Esomeprazol", strength="40mg", quantity=None, unit=None, confidence=0.89),
            MedicationItem(drug_name="Paracetamol", strength="500mg", quantity=None, unit=None, confidence=0.87),
        ],
    )
    reason = should_fallback_to_vlm(table_parsed)
    assert reason == "incomplete_fields:missing_qty_2/2"
    assert should_try_text_llm_first(reason, table_parsed.raw_text, 0.88) is True

    clean_parsed = PrescriptionData(
        raw_text="1) Esomeprazol 40mg\nSL: 10 Viên\n2) Paracetamol 500mg\nSL: 15 Viên",
        medications=[
            MedicationItem(drug_name="Esomeprazol", strength="40mg", quantity=10, unit="Viên", confidence=0.89),
            MedicationItem(drug_name="Paracetamol", strength="500mg", quantity=15, unit="Viên", confidence=0.87),
        ],
    )
    assert should_fallback_to_vlm(clean_parsed) is None
