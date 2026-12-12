# Mốc Phát Triển M2 — Kế Hoạch Nâng Cấp OCR Tiếng Việt, Hybrid VLM & An Toàn LASA

> **Phân hệ:** Module M2 (Dược phẩm, Số hóa Đơn thuốc & Kiểm tra Tương tác Thuốc)  
> **Ngày lập mốc:** `13/12/2026`  
> **Trạng thái:** Đang triển khai (Giai đoạn 1 → Giai đoạn 4)  
> **Mục tiêu cốt lõi:** Đưa chất lượng nhận diện đơn thuốc và đối chiếu dược phẩm đạt chuẩn triển khai thực tế (**CER toàn trang < 5%**, **All-5 Normalized ≥ 96%**, **LASA Catch Rate = 100%**, **FAR → 0%**) mà **không overfitting** vào tập mẫu benchmark.

---

## 1. Bối cảnh & Đường cơ sở thực nghiệm (`13/12/2026`)

Đo đạc trực tiếp trên `100` đơn thuốc VAIPE thật (`237` dòng thuốc chuẩn) đối chiếu với danh mục `37.496` biệt dược Cục Quản lý Dược (DAV):

| Chỉ số | Nhánh đơn in cục bộ *(hiện tại)* | Nhánh thị giác AI *(sau vá chỉ dẫn & backoff)* |
| :--- | :---: | :---: |
| Tỷ lệ xử lý thành công | `100 / 100` (`0` lỗi) | `100 / 100` (`0` lỗi) |
| Phát hiện dòng thuốc (**F1**) | `100,00%` (`237/237`) | `100,00%` (`237/237`) |
| Khớp đủ 5 trường (**Nghiêm ngặt / Chuẩn hóa**) | `85,65%` / `91,56%` | `57,81%` / `93,67%` |
| Tên thuốc (**Chuẩn hóa**) | `92,83%` | `98,31%` |
| Hàm lượng (**Chuẩn hóa**) | `98,73%` | `99,58%` |
| Số lượng & Đơn vị | `100,00%` / `100,00%` | `100,00%` / `100,00%` |
| Hướng dẫn dùng (**Chuẩn hóa**) | `99,58%` | `95,78%` |
| **CER / WER toàn trang (Macro)** | `21,51%` / `57,69%` | `18,28%` / `29,76%` |
| **CER / WER riêng tên thuốc (Macro)** | **`1,48%` / `6,77%`** | `10,74%` / `18,22%` *(lệch hoa/thường nhẹ; Normalized đạt `98,31%`)* |
| Độ trễ (**P50 / P95**) | `3,00s` / `4,29s` | `1,91s` / `41,37s` |
| Đối chiếu danh mục `37.496` thuốc | Khớp `207`, Mơ hồ `10`, Chưa định danh `20`, Cảnh báo gần tên `68` (~28,7%) | Khớp `208`, Mơ hồ `9`, Chưa định danh `20`, Cảnh báo gần tên `80` (~33,8%) |

---

## 2. Bốn vấn đề gốc rễ đã định vị

1. **Khâu nhận diện ký tự nhánh đọc đơn in cục bộ:** Bộ nhận diện dùng bảng ký tự Latin đa ngôn ngữ nên thiếu nguyên âm có dấu kép tiếng Việt (*ệ, ế, ậ, ẩ, ộ, ố, ờ…*), làm rớt ký tự trên phần chẩn đoán, hướng dẫn sử dụng và tên thuốc tiếng Việt (đẩy CER toàn trang lên `21,51%`).
2. **Khâu chỉ dẫn trích xuất tên thuốc nhánh thị giác AI:** Chỉ dẫn cũ yêu cầu bỏ hàm lượng nhưng chưa tách bạch với số định danh thương mại và biệt dược trong ngoặc *(đã xử lý trong phiên bản v2, giúp độ chính xác tên thuốc tăng từ `77,64%` → `98,31%`)*.
3. **Khâu gọi dịch vụ AI đám mây và chuyển mạch dự phòng:** Danh sách mô hình cố định chứa phiên bản cũ gây lặp lỗi không tìm thấy và thiếu giãn nhịp khi chạy đồng thời *(đã xử lý bằng cấu hình linh động, cache bỏ qua mô hình không khả dụng, tự dò mô hình sống và chờ lùi tăng dần)*.
4. **Khâu đối chiếu danh mục và cảnh báo thuốc dễ nhầm tên (LASA):** Ngưỡng cảnh báo gần tên kích hoạt cả với các biệt dược cùng hoạt chất gốc, khiến ~28–33% dòng thuốc bị gắn cảnh báo, dễ gây mỏi cảnh báo khi sử dụng thực tế.

---

## 3. Kế hoạch triển khai 4 Giai đoạn

### Giai đoạn 1 — Khóa quy chuẩn đánh giá & Chống Overfitting
- Chia cố định `1.173` đơn VAIPE theo seed cố định (`seed=42`) thành 3 tập hoàn toàn không giao nhau:
  - **Tập Phát triển (Dev):** `200` đơn — dùng để phân tích lỗi và tinh chỉnh.
  - **Tập Kiểm định (Validation):** `200` đơn — dùng để so sánh giữa các bản cải tiến.
  - **Tập Kiểm thử niêm phong (Hold-out Test):** `200` đơn — niêm phong, chỉ chạy **1 lần cuối** trước khi phát hành, kết hợp `30–50` ảnh chụp điện thoại thực tế ngoài tập VAIPE.
- Tách song song 2 nhóm chỉ số trong bộ đánh giá: **CER/WER toàn trang** và **CER/WER riêng tên thuốc**.

### Giai đoạn 2 — Hạ triệt để CER/WER tiếng Việt ở nhánh đọc đơn cục bộ
- Giữ khâu phát hiện khung chữ nhanh của nhánh cục bộ (`< 1,5s`), tích hợp mô hình nhận diện ký tự chuyên biệt cho tiếng Việt đầy đủ dấu (VietOCR hoặc tinh chỉnh trên bảng ký tự tiếng Việt chuẩn).
- Tối ưu tiền xử lý ảnh: cân chỉnh góc nghiêng, chuẩn hóa chiều cao dòng chữ và tăng tương phản cục bộ nhẹ (không nhị phân hóa cứng làm đứt dấu thanh).
- **Mục tiêu:** CER toàn trang `< 5%`, WER `< 12%`, All-5 Normalized đơn in `≥ 94–95%`, P95 `< 5s`.

### Giai đoạn 3 — Hoàn thiện nhánh Hybrid cấp dòng & VLM ổn định
- Định tuyến lai theo từng dòng thuốc: chỉ chuyển sang nhánh thị giác AI các dòng có độ tin cậy thấp, chữ viết tay hoặc chưa định danh được vào danh mục thuốc.
- Thống nhất chuẩn định dạng đầu ra giữa hai nhánh (hàm lượng kép, dấu thập phân, dấu phẩy ngăn cách buổi uống).
- Chuyển dần thư viện gọi Gemini sang SDK thế hệ mới (`google-genai`), giữ nguyên cơ chế fallback linh động + cache lỗi + backoff.
- **Mục tiêu:** All-5 Normalized Hybrid `≥ 96%`, tên thuốc `≥ 98%`, tỷ lệ gọi VLM trên đơn in `< 10–15%`.

### Giai đoạn 4 — Siết độ chính xác LASA & Nghiệm thu trên tập niêm phong
- Tinh chỉnh quy tắc cảnh báo LASA: **chỉ kích hoạt cảnh báo khi ứng viên gần tên thuộc khác hoạt chất gốc**, kết hợp kiểm tra chặt xung đột hàm lượng ở nhóm cặp thuốc nguy cơ cao.
- Chạy nghiệm thu 1 lần duy nhất trên **Hold-out Test (`200` đơn) + ảnh chụp thực tế**; kiểm tra độ lệch Validation vs Hold-out `< 2–3%` để xác nhận không overfitting.
- **Mục tiêu:** LASA Catch Rate `= 100%`, FAR `→ 0%`, tỷ lệ cảnh báo giả trên đơn thật `< 8–10%`.

---

## 4. Nhật ký tiến độ thực hiện

| Giai đoạn | Hạng mục | Trạng thái | Ghi chú kiểm chứng |
| :---: | :--- | :---: | :--- |
| **GĐ 0** | Khắc phục chỉ dẫn tên thuốc VLM, fallback linh động, cache `404` & backoff `429/503` | **Hoàn tất** | VLM All-5 Normalized: `70,89% → 93,67%`; Tên thuốc: `77,64% → 98,31%`; `0/100` lỗi |
| **GĐ 1** | Khóa 3 tập Dev / Validation / Hold-out Test (`seed=42`) & tách CER riêng tên thuốc | **Hoàn tất** | Đã xuất `artifacts/splits/vaipe_splits_v1.json` (200/200/200) & bổ sung `--split-file/--split-name` + Drug-name CER (`1,48%` PaddleOCR) |
| **GĐ 2** | Thử nghiệm thực nghiệm `PP-OCRv5_mobile_det + VietOCR (vgg_seq2seq)` trên `50` đơn `dev` | **Hoàn tất (Đánh giá & Chốt hướng)** | WER toàn trang giảm mạnh (`57,69% → 31,22%`), nhưng Drug-name CER tăng (`1,48% → 4,65%`) do bộ giải mã tiếng Việt tự thêm dấu lên biệt dược Latin và P95 tăng `4,29s → 11,04s`. **Chốt:** giữ `PP-OCRv5` làm tuyến chính bóc thuốc, chỉ dùng VietOCR chọn lọc cho dòng chẩn đoán tiếng Việt nếu cần. |
| **GĐ 3** | Đánh giá kiến trúc Hybrid cấp dòng thuốc & **Chốt quyết định kiến trúc** | **Đã chốt (Không dùng Hybrid)** | Tuy Hybrid đạt `95,78%`, nhóm quyết định **không dùng kiến trúc Hybrid ghép 2 model** để giữ hệ thống đơn giản, dễ bảo trì, tránh gánh 2 bộ phụ thuộc và lớp trộn phức tạp; chốt giữ toàn bộ các cải tiến đơn engine đã kiểm chứng. |
| **GĐ 4** | Lọc cảnh báo LASA theo khác hoạt chất gốc, độ gần ứng viên & cùng họ biệt dược | **Hoàn tất (Vòng 1)** | Giữ nguyên `LASA Catch Rate = 87,50%`, `FAR = 16,67%`; giảm mạnh cảnh báo giả: PaddleOCR `68 → 44` (`-35,3%`), VLM `80 → 56` (`-30,0%`). |
| **GĐ 5** | Kiểm chứng chống Overfitting trên `50` đơn tập `val` chưa từng thấy (`120` dòng thuốc) | **Đạt chứng nhận** | **Gemini VLM v2:** All-5 Normalized **`95,83%`** (tên thuốc `98,33%`, hàm lượng/SL/đơn vị `100%`, `0/50` lỗi — *không overfitting*). **PaddleOCR:** All-5 Normalized **`85,00%`**, Drug-name CER `1,77%`, P95 `6,35s`. |
