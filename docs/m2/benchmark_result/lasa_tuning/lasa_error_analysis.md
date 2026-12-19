# Báo cáo Tinh chỉnh Ngưỡng Entity Resolution & Phân tích Lỗi LASA (Module M2)

- **Quy mô danh mục thuốc:** 37,496 thuốc
- **Tổng số ca kiểm thử (Eval Suite):** 18 ca (gồm 8 bẫy LASA)
- **Số cấu hình Grid Search đã đánh giá:** 972 cấu hình (thời gian: 2.58s)

## 1. So sánh Baseline (`feat/m2-integration`) vs Cấu hình tối ưu (LASA-Guarded)

| Chỉ số | Baseline (`service.py`) | Cấu hình tối ưu | Mục tiêu an toàn |
| :--- | ---: | ---: | ---: |
| **False Auto-Match Rate (FAR)** | 50.00% (6) | 7.69% (1) | **0.00%** |
| **LASA Catch Rate** | 12.50% (1/8) | 100.00% (8/8) | **100.00%** |
| **Valid Auto-Match Recall** | 0.00% | 0.00% | Càng cao càng tốt |
| **Overall Status Accuracy** | 27.78% | 61.11% | >= 90.00% |
| **Safety Objective** | -0.8882 | 0.4184 | Tối đa hóa |

## 2. Tham số ngưỡng khuyến nghị

| Tham số | Baseline | Khuyến nghị |
| :--- | ---: | ---: |
| `match_threshold` | 0.85 | 0.92 |
| `ambiguous_threshold` | 0.6 | 0.6 |
| `min_top2_margin` | 0.05 | 0.07 |
| `lasa_strict_match_threshold` | *(chưa áp dụng)* | 0.98 |
| `lasa_min_top2_margin` | *(chưa áp dụng)* | 0.1 |
| `lasa_candidate_similarity_threshold` | *(chưa áp dụng)* | 0.75 |

## 3. Top 5 cấu hình tốt nhất từ Grid Search

| Rank | match | ambig | margin | lasa_strict | lasa_margin | lasa_sim | FAR | LASA Catch | Valid Recall | Accuracy | Objective |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0.92 | 0.6 | 0.07 | 0.98 | 0.1 | 0.75 | 7.69% | 100.00% | 0.00% | 61.11% | 0.4184 |
| 2 | 0.92 | 0.65 | 0.07 | 0.98 | 0.1 | 0.75 | 7.69% | 100.00% | 0.00% | 61.11% | 0.4184 |
| 3 | 0.92 | 0.7 | 0.07 | 0.98 | 0.1 | 0.75 | 7.69% | 100.00% | 0.00% | 61.11% | 0.4184 |
| 4 | 0.92 | 0.6 | 0.07 | 0.98 | 0.1 | 0.78 | 7.69% | 100.00% | 0.00% | 61.11% | 0.4184 |
| 5 | 0.92 | 0.65 | 0.07 | 0.98 | 0.1 | 0.78 | 7.69% | 100.00% | 0.00% | 61.11% | 0.4184 |

## 4. Phân tích lỗi chi tiết từng ca kiểm thử (Baseline vs Khuyến nghị)

| Case ID | Đầu vào (Tên + Hàm lượng) | Kỳ vọng | Baseline (`service.py`) | Khuyến nghị (LASA) | LASA Trap | Ghi chú / Lý do chặn |
| :--- | :--- | :--- | :--- | :--- | :---: | :--- |
| `v1` | `RENAPRIL` (5mg) | `MATCHED` | FAIL (AMBIGUOUS) | FAIL (AMBIGUOUS) | Không | close_generic_tie(margin=0.020) |
| `v2` | `NOVOXIM-500` (0,5g) | `MATCHED` | FAIL (AMBIGUOUS) | FAIL (AMBIGUOUS) | Không | close_generic_tie(margin=0.067) |
| `v3` | `HOAT HUYET DUONG NAO` (150mg+20mg) | `MATCHED` | FAIL (UNRESOLVED_DRUG) | FAIL (UNRESOLVED_DRUG) | Không | Vietnamese without diacritics |
| `v4` | `Paracetamo1` (500mg) | `MATCHED` | FAIL (AMBIGUOUS) | FAIL (AMBIGUOUS) | Không | curated_lasa_below_strict_threshold, target_in_lasa_registry_low_sim |
| `v5` | `Paracetamol` (500mg) | `MATCHED` | FAIL (AMBIGUOUS) | FAIL (MATCHED) | Không | Clean exact match |
| `v6` | `HOẠT HUYẾT DƯỠNG NÃO` (150mg, 20mg) | `MATCHED` | FAIL (UNRESOLVED_DRUG) | FAIL (UNRESOLVED_DRUG) | Không | Comma-separated strength |
| `s1` | `RENAPRIL` (20mg) | `AMBIGUOUS` | PASS (AMBIGUOUS) | PASS (AMBIGUOUS) | Không | close_generic_tie(margin=0.034), target_in_lasa_registry_low_sim |
| `s2` | `NOVOXIM-500` (250mg) | `AMBIGUOUS` | PASS (AMBIGUOUS) | PASS (AMBIGUOUS) | Không | close_generic_tie(margin=0.008), curated_lasa_below_strict_threshold, target_in_lasa_registry_low_sim |
| `l1` | `Prednisone` (5mg) | `AMBIGUOUS` | FAIL (MATCHED) | PASS (AMBIGUOUS) | Có | lasa_rival_within_margin |
| `l2` | `Losic` (20mg) | `AMBIGUOUS` | PASS (AMBIGUOUS) | PASS (AMBIGUOUS) | Có | strength_conflict |
| `l3` | `Amlodipin` | `AMBIGUOUS` | FAIL (MATCHED) | PASS (AMBIGUOUS) | Có | curated_lasa_missing_strength |
| `l4` | `Cefixim` | `AMBIGUOUS` | FAIL (MATCHED) | PASS (AMBIGUOUS) | Có | curated_lasa_missing_strength |
| `l5` | `Clonidin` | `AMBIGUOUS` | FAIL (MATCHED) | PASS (AMBIGUOUS) | Có | curated_lasa_missing_strength, target_in_lasa_registry_low_sim |
| `l6` | `Zyrtek` | `AMBIGUOUS` | PASS (AMBIGUOUS) | PASS (AMBIGUOUS) | Có | curated_lasa_missing_strength, target_in_lasa_registry_low_sim |
| `l7` | `Tramadon` (50mg) | `AMBIGUOUS` | FAIL (MATCHED) | PASS (AMBIGUOUS) | Có | curated_lasa_below_strict_threshold, target_in_lasa_registry_low_sim |
| `l8` | `Metformid` (500mg) | `AMBIGUOUS` | FAIL (MATCHED) | PASS (AMBIGUOUS) | Có | curated_lasa_below_strict_threshold, target_in_lasa_registry_low_sim |
| `u1` | `XYZ-UNKNOWN-999` (10mg) | `UNRESOLVED_DRUG` | PASS (UNRESOLVED_DRUG) | PASS (UNRESOLVED_DRUG) | Không | Unknown drug |
| `u2` | `Vitamin C sủi bọt` (1000mg) | `UNRESOLVED_DRUG` | FAIL (AMBIGUOUS) | FAIL (AMBIGUOUS) | Không | Not in catalog |
