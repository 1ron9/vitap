# EV-03 — Kết quả Đánh giá DDI Rule Engine (`POST /api/v1/interactions/check`)

- **Thời điểm chạy:** `2026-12-11T13:42:46.695280+00:00`
- **Nhánh / Commit:** `feat/m2-integration` (`141ed1d`)
- **Bộ dữ liệu nguồn:** `m2-data-v1.0.0` (nạp qua `backend/data_seed/import_m2_v1.py`: 37,496 thuốc, 1,293 hoạt chất, 21,442 luật DDI)
- **Script tái lập:** `backend\.venv\Scripts\python.exe scripts\eval_ev03_ev05.py`
- **File JSON chi tiết:** `docs/testing/ev03_ddi_evaluation.json`

## 1. Bảng tổng hợp chỉ số (30 ca Ground Truth)

| Chỉ số | Giá trị | Ghi chú |
| :--- | :---: | :--- |
| **Tổng số ca kiểm thử** | **30** | 20 ca khoa học (DDInter v1.0 + DAV) + 10 ca kỹ thuật rào chắn an toàn |
| **Độ khớp trạng thái 4 mức (`Status Accuracy`)** | **30/30 (100.0%)** | `INTERACTION_FOUND`, `UNRESOLVED_DRUG`, `INSUFFICIENT_DATA`, `NO_KNOWN_INTERACTION_IN_DATABASE` |
| **Precision (`INTERACTION_FOUND`)** | **100.0%** | `TP=20, FP=0` |
| **Recall (`INTERACTION_FOUND`)** | **100.0%** | `TP=20, FN=0` |
| **F1-Score (`INTERACTION_FOUND`)** | **100.0%** | 0 False Negative trên 20 ca tương tác có bằng chứng |
| **Độ chính xác mức độ nghiêm trọng (`Severity`)** | **20/20 (100.0%)** | Khớp chính xác `MAJOR`, `MODERATE`, `MINOR` (kể cả cặp đảo thứ tự & thuốc đa hoạt chất) |
| **Tỷ lệ `UNRESOLVED_DRUG`** | **2/2 ca kỹ thuật (6.7% toàn tập)** | Chặn 100% ca chưa định danh, không kết luận an toàn giả |

## 2. Phân tích ngắn (ghép vào PA04 & Báo cáo cuối kỳ)
- **False Negative (FN = 0):** Toàn bộ 20 ca tương tác có bằng chứng (bao gồm cặp đảo thứ tự `canonical_order_reversed` và thuốc phối hợp đa hoạt chất `multi_ingredient_combo`) đều được Rule Engine phát hiện đầy đủ, không bỏ sót cảnh báo.
- **Rào chắn an toàn:** 2/2 ca `UNRESOLVED_DRUG`, 6/6 ca `INSUFFICIENT_DATA` (thiếu mapping DDInter, cặp severity `Unknown` đã loại, thiếu negative coverage, trùng hoạt chất) và 2/2 ca fixture `NO_KNOWN_INTERACTION_IN_DATABASE` đều trả đúng trạng thái, tuân thủ tuyệt đối nguyên tắc *không suy diễn an toàn khi thiếu bằng chứng*.
- **Giới hạn đã ghi nhận:** 20 ca khoa học trùng nguồn với tập active `ddi_rules.csv` (DDInter v1.0) nên chỉ số phản ánh *tính đúng đắn tất định (deterministic verification)* của Rule Engine, không báo cáo như đánh giá độc lập ngoài mẫu.
