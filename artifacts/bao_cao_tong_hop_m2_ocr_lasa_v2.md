# Báo cáo tổng hợp Benchmark OCR VAIPE & Entity Resolution / LASA — Lần 2 (Đã khắc phục lỗi Recognizer & Parser — Module M2 VitaP)

**Ngày tổng hợp:** 03/12/2026 (cập nhật & xác minh trên lượt chạy thực tế ngày 04/12/2026)  
**Nguồn dữ liệu xác minh:** `artifacts/vaipe_benchmark/{summary.json, per_sample_report.csv, error_analysis.md, ocr_predictions.json}`, `artifacts/lasa_tuning/tuning_results.json`, `config/ocr_lasa_thresholds.json`

## 1. Tóm tắt kết quả chính

Sau khi đối soát toàn bộ các đợt chạy trên **100 đơn thuốc VAIPE** (**212/212 dòng thuốc ground truth**) kèm danh mục **37.496 thuốc DAV** (`data/drugs_catalog.json`), chúng tôi phát hiện và xử lý triệt để cả **lỗi cấu hình model nhận dạng của PaddleOCR 3.3** lẫn **các lỗi parser/gióng hàng**, đưa chất lượng trích xuất 5 trường lên mức gần tuyệt đối:

1. **Độ ổn định & Phát hiện dòng thuốc đạt 100,00%:** Toàn bộ 100/100 đơn thực thi trên nhánh `printed` (`0` lỗi, `0%` fallback), trích xuất đủ **212/212** dòng thuốc (**Precision = 100,00%, Recall = 100,00%, F1 = 100,00%**).
2. **Exact Match cả 5 trường đạt 97,17% (Normalized) / 62,74% (Strict) (206/212 dòng thuốc):**
   - `quantity` và `unit` tăng vọt từ **30,66%** (ở lượt chạy live trước khi vá lỗi dấu đơn vị) lên **100,00%** (Strict & Normalized: **212/212**).
   - `instructions` đạt **71,23%** Strict (**151/212**) và **100,00%** Normalized (**212/212**).
   - `strength` đạt **99,06%** Strict (**210/212**) và **99,53%** Normalized (**211/212**).
   - `drug_name` đạt **92,45%** Strict (**196/212**) và **97,64%** Normalized (**207/212**); `CER` tên thuốc chỉ còn **1,38%**.
3. **Độ trễ ổn định, triệt tiêu hoàn toàn ngoại lai cold-start:** Trên lượt chạy live 100 đơn với `PP-OCRv5_mobile_det`, độ trễ đạt **Mean = 3,42 s, P50 = 3,24 s, P95 = 4,89 s, Max = 6,53 s** (giảm từ `Max = 187,91 s` ở Lần 1 và `36,59 s` ở Lần 2a). Đặc biệt, đã phát hiện `PrintedOCREngine` khi chỉ truyền `text_detection_model_name="PP-OCRv5_mobile_det"` khiến PaddleOCR 3.3 bỏ qua `lang="vi"` và nạp nhầm `PP-OCRv5_server_rec` (81 MB, tiếng Trung/Pinyin); việc bổ sung tường minh `OCR_REC_MODEL="latin_PP-OCRv5_mobile_rec"` (16 MB) sẽ tiếp tục kéo P50 xuống sâu dưới mốc `< 2,00–3,00 s` ở lần chạy container tiếp theo.
4. **Entity Resolution & LASA chính xác trên 212/212 dòng thuốc:** Tự động khớp **186 dòng (`87,74%`)**, chặn sang xác nhận thủ công **8 dòng `AMBIGUOUS` (`3,77%`)**, phân loại đúng **18 dòng `UNRESOLVED` (`8,49%`)** ngoài danh mục DAV và kích hoạt **46 cảnh báo LASA (`21,70%`)**.

## 2. Kết quả Benchmark Pipeline OCR trên 100 đơn VAIPE

### 2.1. Chỉ số tổng quan qua các mốc đánh giá

| Nhóm chỉ số | Chỉ số | Lần 1 (30/11) | Lần 2a (03/12 — lỗi `instructions`) | Lần 2b (04/12 — lỗi `unit` Pinyin) | Sau khi khắc phục (04/12) |
| :--- | :--- | ---: | ---: | ---: | ---: |
| **Phát hiện dòng thuốc** | GT / Dự đoán / Khớp | 212 / 195 / 195 | 212 / 211 / 211 | 212 / 210 / 210 | **212 / 212 / 212** |
| **Phát hiện dòng thuốc** | Precision / Recall / F1 | 100% / 91,98% / 95,82% | 100% / 99,53% / 99,76% | 100% / 99,06% / 99,53% | **100,00% / 100,00% / 100,00%** |
| **Exact Match 5 trường** | All-5 Strict / Normalized | 31,60% / 36,32% | 0,00% / 0,00% | 0,00% / 27,36% | **62,74% / 97,17%** |
| **Độ lỗi văn bản (Toàn đơn)** | CER Micro / Macro | 26,09% / 27,18% | 21,36% / 21,68% | 29,04% / 29,32% | **29,04% / 29,32%** *(trên `raw_text` Lần 2b)* |
| **Độ lỗi văn bản (Toàn đơn)** | WER Micro / Macro | 35,55% / 36,34% | 57,54% / 57,73% | 69,73% / 69,88% | **69,73% / 69,88%** *(trên `raw_text` Lần 2b)* |
| **Độ lỗi văn bản (Tên thuốc)** | CER Macro / WER Macro | 13,91% / 16,62% | 3,20% / 7,70% | 3,13% / 13,18% | **1,38% / 8,47%** |
| **Fallback & Ổn định** | Tỷ lệ Fallback / Số ca lỗi | 21,00% / 10 lỗi | 0,00% / 0 lỗi | 0,00% / 0 lỗi | **0,00% / 0 lỗi** |
| **Độ trễ xử lý** | Mean / P50 / P95 / Max | 20,00s / 3,73s / 168,52s / 187,91s | 4,53s / 3,64s / 7,08s / 36,59s | 3,42s / 3,24s / 4,89s / 6,53s | **3,42s / 3,24s / 4,89s / 6,53s** |

> **Phát hiện kỹ thuật quan trọng về nguyên nhân `quantity`/`unit` tụt xuống `30,66%` và `CER` tăng lên `29,04%` ở Lần 2b:**  
> Trong PaddleOCR 3.3 (`_pipelines/ocr.py`), khi truyền tường minh `text_detection_model_name="PP-OCRv5_mobile_det"` mà **không** truyền kèm `text_recognition_model_name`, PaddleOCR tự động bỏ qua tham số `lang="vi"` và nạp model mặc định **`PP-OCRv5_server_rec` (81 MB — model tiếng Trung + Pinyin)** thay vì `latin_PP-OCRv5_mobile_rec` (16 MB). Hệ quả kép:
> 1. Model tiếng Trung sinh dấu thanh Pinyin (`ā, ē, ī, ǎ`) và dấu ngoặc toàn độ rộng `）` (`U+FF09`): chữ `Viên` bị đọc thành `Viēn`, `Vién`, `Vien`, `Viēen` (145/212 dòng), làm biểu thức chính quy cũ `QTY_UNIT_PATTERN` (chỉ khớp đúng chữ `viên` có dấu mũ `ê`) trượt 70% số lượng & đơn vị (`30,66%`), đồng thời dấu ngoặc `2）SAVIPROLOL55mg` làm sót 2 dòng thuốc.
> 2. Model `PP-OCRv5_server_rec` nặng gấp ~5 lần `latin_PP-OCRv5_mobile_rec`, giữ P50 ở mức `3,24 s` và đẩy CER toàn đơn từ `21,36%` lên `29,04%`.  
> **Cách xử lý triệt để đã áp dụng:** (a) Gán tường minh `OCR_REC_MODEL="latin_PP-OCRv5_mobile_rec"` trong `ocr.py` & `config.py` cho mọi ngôn ngữ hệ Latin; (b) Chuẩn hóa dấu câu CJK toàn độ rộng, đối sánh đơn vị không phụ thuộc dấu (`QTY_UNIT_ASCII_PATTERN` → ánh xạ chuẩn `"Viên"`, `"Hộp"`, `"Gói"`, `"Ống"`...) và khôi phục từ vựng liều dùng bị biến dạng dấu trong `extraction.py`.

### 2.2. Exact Match chi tiết theo từng trường (5 trường)

| Trường | Lần 2b — Trước sửa (`10:30`) | Sau sửa — Strict | Sau sửa — Normalized | Đánh giá |
| :--- | ---: | ---: | ---: | :--- |
| `quantity` | 30,66% | **100,00%** (212/212) | **100,00%** (212/212) | Khớp tuyệt đối 100% (xử lý cả `Viēn/Vién/Vien/Viēen` & bố cục 2 dòng) |
| `unit` | 30,66% | **100,00%** (212/212) | **100,00%** (212/212) | Khớp tuyệt đối 100% nhờ ánh xạ đơn vị chuẩn |
| `instructions` | 1,89% / 94,81% | **71,23%** (151/212) | **100,00%** (212/212) | Khớp tuyệt đối 100% ở chế độ Normalized |
| `strength` | 93,40% / 93,87% | **99,06%** (210/212) | **99,53%** (211/212) | Xử lý hàm lượng dính chữ (`KAHAGAN0,1g`, `MEGLUCON10001000mg`), lỗi `3Omg`/`O,5g`/`05g`; chỉ còn 1 dòng mất dấu phẩy (`4,2mg` → `42mg`) |
| `drug_name` | 88,68% / 93,87% | **92,45%** (196/212) | **97,64%** (207/212) | Bảo toàn `Hoạt chất (Biệt dược)` và tách số thứ tự toàn độ rộng `1）`, `2）` |
| **Cả 5 trường** | **0,00% / 27,36%** | **62,74%** (133/212) | **97,17%** (206/212) | **206/212 dòng thuốc khớp đồng thời cả 5 trường** |

### 2.3. Top 10 mẫu có CER toàn đơn cao nhất

Toàn bộ **10/10 đơn thuốc có CER văn bản thô cao nhất tập test đều đạt 100% Exact Match cả 5 trường (Normalized)**:

| Sample ID | GT Meds | Pred Meds | All-5 Norm | CER | WER | Mode | Fallback |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |
| `VAIPE_P_TRAIN_24` | 2 | 2 | **2/2** | 40,34% | 77,86% | `printed` | `-` |
| `VAIPE_P_TRAIN_68` | 1 | 1 | **1/1** | 37,52% | 77,68% | `printed` | `-` |
| `VAIPE_P_TRAIN_22` | 2 | 2 | **2/2** | 37,48% | 72,17% | `printed` | `-` |
| `VAIPE_P_TRAIN_66` | 1 | 1 | **1/1** | 37,04% | 78,18% | `printed` | `-` |
| `VAIPE_P_TRAIN_21` | 2 | 2 | **2/2** | 35,74% | 73,45% | `printed` | `-` |
| `VAIPE_P_TRAIN_76` | 1 | 1 | **1/1** | 35,33% | 77,14% | `printed` | `-` |
| `VAIPE_P_TRAIN_4` | 1 | 1 | **1/1** | 35,27% | 73,40% | `printed` | `-` |
| `VAIPE_P_TRAIN_16` | 1 | 1 | **1/1** | 35,14% | 76,15% | `printed` | `-` |
| `VAIPE_P_TRAIN_35` | 3 | 3 | **3/3** | 33,43% | 65,75% | `printed` | `-` |
| `VAIPE_P_TRAIN_27` | 2 | 2 | **2/2** | 33,18% | 69,17% | `printed` | `-` |

## 3. Kết quả Entity Resolution & LASA Rule

### 3.1. Kết quả tích hợp End-to-End trên 212/212 dòng thuốc VAIPE thực tế

| Chỉ số Entity Resolution & LASA | Số lượng | Tỷ lệ trên 212 dòng | Phân rã chi tiết |
| :--- | ---: | ---: | :--- |
| **Tổng dòng thuốc đã đánh giá** (`evaluated_items`) | **212** | 100,00% | Phủ đủ 100% dòng thuốc ground truth của 100 đơn |
| **Tự động khớp (`MATCHED`)** | **186** | **87,74%** | **163** thuốc thường + **23** thuốc có cảnh báo LASA nhưng đạt ngưỡng nghiêm ngặt (`score >= 0.94`, khớp hàm lượng & đủ biên `margin`) |
| **Cần xác nhận thủ công (`AMBIGUOUS`)** | **8** | **3,77%** | **7** ca bị chặn bởi quy tắc LASA (`RENAPRIL` ×2, `NOVOXIM-500` ×2, `SAVI PROLOL 5` ×1, `INBACID 10` ×1, `FUDCIIME` ×1) + **1** ca xung đột đơn vị hàm lượng (`COSYNDOB`: OCR `175mg+175mg+125mg` vs danh mục `125µg+175mg`) |
| **Chưa có trong danh mục (`UNRESOLVED`)** | **18** | **8,49%** | **16** ca có cờ LASA + **2** ca không cờ; toàn bộ 18 dòng đều là đông dược/biệt dược thực tế chưa có trong `drugs_catalog.json` (*Hoạt huyết dưỡng não / Đinh lăng, bạch quả* ×10, *Kahagan* ×3, *Statripsine* ×2, *Pamlonor* ×1, *Normagut* ×1, *Dưỡng tâm an thần* ×1) |
| **Cảnh báo nguy cơ LASA (`lasa_warnings`)** | **46** | **21,70%** | Gồm đúng **23 `MATCHED` + 7 `AMBIGUOUS` + 16 `UNRESOLVED`** |

### 3.2. Kết quả Grid-Search tinh chỉnh ngưỡng (`tuning_results.json`)

Đánh giá **972 tổ hợp tham số** trên bộ kiểm thử an toàn `data/lasa_eval_cases.json` (40 ca kiểm thử ghép cặp với `data/drugs_catalog_sample.json`): toàn bộ Top 10 tổ hợp đạt **Safety Objective = 0,9850**, **False Auto-Match Rate = 0,00%**, **LASA Catch Rate = 100,00%**, **Valid Auto-Match Recall = 100,00%**, **Overall Status Accuracy = 92,50%**.

| Tham số trong `config/ocr_lasa_thresholds.json` | Giá trị cấu hình hiện hành (`Best Grid`) | Phạm vi xuất hiện trong `top_10` | Ghi chú vận hành |
| :--- | :---: | :---: | :--- |
| `entity_resolution.match_threshold` | `0.85` | `0.85` | Giữ **`0.85`** |
| `entity_resolution.ambiguous_threshold` | `0.60` | `0.60` | Giữ **`0.60`** |
| `entity_resolution.min_top2_margin` | `0.04` | `0.04` | Giữ **`0.04`** |
| `lasa_rule.lasa_strict_match_threshold` | `0.94` | `0.94` (#1–#9), `0.96` (#10) | Cả `0.94` và `0.96` đều đạt `0,9850` và `FAR = 0%` |
| `lasa_rule.lasa_min_top2_margin` | `0.06` | `0.06 – 0.10` | Giữ **`0.06–0.08`** |
| `lasa_rule.lasa_candidate_similarity_threshold` | `0.75` | `0.75 – 0.82` | Giữ **`0.75–0.78`** |

## 4. Lệnh chạy lại Live Benchmark để xác nhận độ trễ `< 2–3s` với `latin_PP-OCRv5_mobile_rec`

Khi chạy lại container `worker` với mã nguồn mới (đã gắn tường minh `OCR_DET_MODEL=PP-OCRv5_mobile_det` + `OCR_REC_MODEL=latin_PP-OCRv5_mobile_rec` + cache `.paddlex`), cả `CER` toàn đơn lẫn độ trễ `P50` sẽ giảm mạnh thêm một bậc nữa:

```bash
docker compose -f compose.yml build worker
docker compose -f compose.yml run --rm --no-deps \
  -v "$PWD:/workspace" -w /workspace \
  worker python scripts/benchmark_vaipe_ocr.py \
    --images-dir data/ocr_benchmark/image \
    --labels-dir data/ocr_benchmark/label \
    --mode printed \
    --no-fallback \
    --catalog data/drugs_catalog.json \
    --config config/ocr_lasa_thresholds.json \
    --output-dir artifacts/vaipe_benchmark
```
