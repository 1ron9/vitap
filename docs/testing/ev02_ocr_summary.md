# Báo cáo Kết quả Benchmark OCR VAIPE — Phiên bản Mới (501 Đơn thuốc / 1.191 Thuốc GT)

- **Phạm vi đánh giá:** **501 đơn thuốc VAIPE** với tổng cộng **1.191 dòng thuốc Ground Truth (GT)** (gấp 5 lần tập 100 đơn trước đó).
- **Trạng thái thực thi:** **501/501 đơn thành công** (`failed_samples = 0`, `ocr_runtime_errors = 0`, `fallback_rate = 0.00%`, 100% chạy tuyến `printed` / `PaddleOCR`).

## 1. Bảng Kết quả Tổng hợp & So sánh với Lần chạy Trước (100 đơn)

| Nhóm chỉ số | Chỉ số | Lần trước (100 đơn / 212 thuốc) | Phiên bản mới (501 đơn / 1.191 thuốc) | Thay đổi |
| :--- | :--- | ---: | ---: | ---: |
| **Phát hiện thuốc** | Precision / Recall / F1 | 99.07% / 100.00% / 99.53% | **99.92%** / **99.92%** / **99.92%** | **+0.39% F1** (1.190/1.191 khớp) |
| **Phát hiện thuốc** | Thuốc bỏ sót / Thuốc dư | 0 / 2 | **1 / 1** *(trên 1.191 thuốc)* | Tỷ lệ lỗi chỉ 0.08% |
| **Exact Match 5 trường** | **All-5 (Normalized)** | 80.66% | **91.10%** | **+10.44 điểm %** |
| **Exact Match 5 trường** | All-5 (Strict) | 4.25% | **11.25%** | **+7.00 điểm %** |
| **Chất lượng văn bản** | CER (Micro / Macro) | **10.83%** / 11.05% | 14.80% / 14.91% | +3.97 điểm % |
| **Chất lượng văn bản** | WER (Micro / Macro) | **18.77%** / 18.91% | 44.34% / 44.81% | +25.57 điểm % |
| **Tên thuốc** | CER / WER Tên thuốc (Macro) | **0.81%** / **3.63%** | 1.97% / 7.37% | Vẫn giữ `drug_name` Norm **97.98%** |
| **Độ trễ (CPU)** | **Mean / P50** | 5.95s / 5.13s | **1.89s** / **1.75s** | **Nhanh hơn 3.1×** |
| **Độ trễ (CPU)** | **P95 / Max** | 9.42s / 13.20s | **2.91s** / **8.42s** | **P95 dưới 3 giây** |

## 2. Exact Match & Phân loại Lỗi theo Từng Trường (trên 1.191 thuốc GT)

| Trường | Exact Match (Strict) | Exact Match (Normalized) | Số lỗi (Normalized trên 1.190 thuốc khớp) | Đánh giá |
| :--- | ---: | ---: | ---: | :--- |
| `drug_name` | 90.01% | **97.98%** | 23 | Ổn định gần 98% trên quy mô 501 đơn |
| `strength` | 94.04% | **95.30%** | 55 | Nhóm lỗi lớn nhất còn lại (4.6% tổng số thuốc) |
| `quantity` | **99.92%** | **99.92%** | **0** | **100% chính xác** trên toàn bộ 1.190 thuốc đã căn chỉnh |
| `unit` | **99.92%** | **99.92%** | **0** | **100% chính xác** trên toàn bộ 1.190 thuốc đã căn chỉnh |
| `instructions` | 15.37% | **96.31%** | 43 | Cải thiện vượt bậc (+11.40 điểm % so với 84.91%) |

## 3. Phân tích Chuyên sâu Kết quả Phiên bản Mới

1. **Bước tiến lớn về Độ chính xác Trích xuất Cấu trúc & Tốc độ:**
   - Dù mở rộng quy mô kiểm thử gấp **5 lần** (501 đơn / 1.191 thuốc), **Medication F1 đạt 99.92%** (chỉ 1 thuốc sót và 1 thuốc dư) và **All-5 Exact Match (Normalized) vượt mốc 90%, đạt 91.10%**.
   - Hai trường định lượng quan trọng cho an toàn liều dùng là **`quantity`** và **`unit`** đạt **0 lỗi** trên toàn bộ 1.190 dòng thuốc căn chỉnh (**99.92%** trên tổng 1.191 GT).
   - **Tốc độ xử lý nhanh gấp ~3.1 lần:** trung bình **1.89 giây/đơn**, trung vị **1.75 giây**, và **P95 chỉ 2.91 giây** — đáp ứng rất tốt trải nghiệm thời gian thực mà không cần gọi API cloud (`0%` fallback, `0` lỗi runtime).
2. **Đánh đổi giữa CER/WER toàn văn và Độ chính xác 5 trường:**
   - WER toàn văn tăng lên **44.34%** (so với **18.77%** ở bản VietOCR chạy chậm 5.95s), nhưng độ chính xác cấu trúc 5 trường lại **cao hơn hẳn (+10.44 điểm %)** nhờ bộ parser trích xuất `drug_name`, `quantity`, `unit`, `instructions` xử lý tốt hơn và bỏ qua nhiễu ở các vùng header/footer ngoài vùng thuốc.
3. **Điểm còn thiếu & Hướng tối ưu kế tiếp:**
   - **Chưa chạy kiểm định Entity Resolution & LASA (`evaluated_items = 0`):** Lần chạy 501 đơn này chưa truyền cờ `--catalog` và `--config`. Có thể chạy bổ sung offline trên file `ocr_predictions.json` vừa sinh trong < 2 giây để có đầy đủ số liệu `MATCHED` / `AMBIGUOUS` / `UNRESOLVED` / `LASA_WARN` cho 1.191 thuốc.
   - **Tập trung xử lý 55 lỗi `strength` và 43 lỗi `instructions`:** Đây là 2 nhóm lỗi chiếm hơn 80% tổng số sai lệch Normalized còn lại (98/121 lỗi trường).