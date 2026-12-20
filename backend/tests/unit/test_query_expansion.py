"""Unit tests for diacritic-aware Vietnamese -> English medical query expansion."""
from __future__ import annotations

from app.modules.ai_assistant.rag.query_expansion import expand_bilingual_query


def test_expand_bilingual_query_maps_symptoms_and_preserves_latin_tokens() -> None:
    cold = expand_bilingual_query("Bị cảm cúm nên chăm sóc như thế nào?")
    assert cold == "common cold"

    abd = expand_bilingual_query("Đau bụng nên làm gì?")
    assert abd == "abdominal pain"

    drug_food = expand_bilingual_query("Uống Atorvastatin ăn bưởi được không?")
    assert drug_food is not None
    assert "Atorvastatin" in drug_food
    assert "grapefruit" in drug_food
    assert "Uống" not in drug_food
    assert "bưởi" not in drug_food

    assert expand_bilingual_query("What is common cold?") is None


def test_expand_bilingual_query_rejects_diacritic_false_positives() -> None:
    # 'buổi' must NOT match 'bưởi'
    assert expand_bilingual_query("Uống thuốc buổi sáng hay buổi tối?") is None
    # 'hồ'/'hỗ' must NOT match 'ho', 'gần' must NOT match 'gan', 'sửa' must NOT match 'sữa'
    assert expand_bilingual_query("Hồ sơ gần đây cần hỗ trợ sửa đơn") is None
    # 'thân'/'thận trọng' must NOT match 'thận', 'sót' must NOT match 'sốt', 'khớp' must NOT match 'khớp xương'
    assert expand_bilingual_query("Bản thân cần thận trọng tránh bỏ sót không khớp thuốc") is None
    # 'cẩn thận' must NOT trigger 'kidney disease'
    assert expand_bilingual_query("Uống thuốc cần cẩn thận gì?") is None


def test_expand_bilingual_query_filters_vietnamese_ascii_words_and_dedups_targets() -> None:
    preg_alc = expand_bilingual_query("Uống bia khi mang thai")
    assert preg_alc is not None
    assert "alcohol" in preg_alc
    assert "pregnancy" in preg_alc
    for leaked in ("bia", "thai", "khi", "mang"):
        assert leaked not in preg_alc.lower().split()

    cough_liver = expand_bilingual_query("Ho khan, men gan cao")
    assert cough_liver is not None
    assert "cough" in cough_liver
    assert "liver function" in cough_liver
    assert "disease" not in cough_liver.lower().split()
    for leaked in ("khan", "men", "gan", "cao", "ho"):
        assert leaked not in cough_liver.lower().split()

    unaccented = expand_bilingual_query("Dau bung nen lam gi?")
    assert unaccented == "abdominal pain"
    caps = expand_bilingual_query("DAU BUNG NEN LAM GI?")
    assert caps == "abdominal pain"

    dedup_fever = expand_bilingual_query("Thuốc hạ sốt dùng khi bị sốt")
    assert dedup_fever == "fever reducer"

    ibu = expand_bilingual_query("Uống ibuprofen khi bị đau đầu")
    assert ibu == "ibuprofen headache"

    labs = expand_bilingual_query("Chỉ số HbA1c và LDL cao khi bị tiểu đường")
    assert labs == "HbA1c LDL diabetes"

    zinc = expand_bilingual_query("Uống zinc khi bị cảm cúm")
    assert zinc == "zinc common cold"
