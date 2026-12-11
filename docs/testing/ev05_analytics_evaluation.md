# EV-05 — Kết quả Kiểm chứng Quy đổi Đường huyết & Analytics M1

- **Thời điểm chạy:** `2026-12-11T13:42:47.134798+00:00`
- **Nhánh / Commit:** `feat/m2-integration` (`141ed1d`)
- **Endpoint kiểm chứng:** `POST /api/v1/health/entries`, `GET /api/v1/health/analytics`
- **Script tái lập:** `backend\.venv\Scripts\python.exe scripts\eval_ev03_ev05.py`
- **File JSON chi tiết:** `docs/testing/ev05_analytics_evaluation.json`

## 1. Bảng tổng hợp kết quả (5/5 PASS — 100.0%)

| Mã kiểm chứng | Hạng mục | Kết quả | Chi tiết |
| :---: | :--- | :---: | :--- |
| **EV-05-CONV** | Quy đổi đường huyết `mg/dL → mmol/L` & loại đơn vị lạ | **PASS** | Sai số tuyệt đối lớn nhất: `0.0 mmol/L`; `excluded_reasons = {'UNKNOWN_UNIT': 1}` |
| **EV-05-DAY** | Gom nhóm theo **Ngày** (qua năm nhuận 29/02 & ranh giới UTC+7) | **PASS** | Khớp chính xác 4 bucket liên tục, trung bình đúng theo `measured_at` |
| **EV-05-WEEK** | Gom nhóm theo **Tuần** (chuẩn ISO thứ Hai) | **PASS** | Bắt đầu đúng `2020-02-24`, tổng số mẫu khớp `3` |
| **EV-05-MONTH** | Gom nhóm theo **Tháng** (chuyển giao Tháng 2 → Tháng 3) | **PASS** | `2020-02-01`: 1 mẫu · `2020-03-01`: 2 mẫu |
| **EV-05-BP** | Huyết áp 2 chuỗi (tâm thu/tâm trương) & loại mẫu thiếu | **PASS** | TB `125.0 / 83.0 mmHg`; loại 1 mẫu thiếu `secondary_value` (`INCOMPLETE_BLOOD_PRESSURE: 1`) |

## 2. Bảng chi tiết quy đổi đường huyết (`mg/dL → mmol/L`)

| Giá trị nhập (`mg/dL`) | Kỳ vọng (`mmol/L`) | Thực tế API (`mmol/L`) | Sai số tuyệt đối | Trạng thái |
| :---: | :---: | :---: | :---: | :---: |
| 90.0 | 5.0 | 5.0 | 0.0 | **PASS** |
| 108.0 | 6.0 | 6.0 | 0.0 | **PASS** |
| 126.0 | 7.0 | 7.0 | 0.0 | **PASS** |
| 180.0 | 10.0 | 10.0 | 0.0 | **PASS** |
