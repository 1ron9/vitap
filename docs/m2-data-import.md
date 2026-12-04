# Nạp release dữ liệu M2

Release `m2-data-v1.0.0` ghép danh mục DAV với các cặp DDInter v1.0 đã biết mức
độ. Gói gồm 37.496 thuốc, 1.293 hoạt chất, 47.807 liên kết và 21.442 cặp DDI
active. Tải nguyên gói vào thư mục làm việc từ
[Drive dữ liệu M2](https://drive.google.com/drive/folders/1wzOlqe2kI0mqfOY6vq5IzW0jYykwebOd).

Với môi trường backend đã cài phụ thuộc, chạy từ thư mục `backend`.

```sh
python -m data_seed.import_m2_release /path/to/m2-data-v1.0.0
alembic upgrade head
python -m data_seed.import_m2_release /path/to/m2-data-v1.0.0 --apply
```

Lệnh đầu xác minh manifest đã bàn giao và SHA-256, kích thước của 14 file.
`--apply` nạp vào CSDL cấu hình qua `DATABASE_URL` hoặc nhóm biến PostgreSQL
của Compose. Kiểm tra cấu hình đích trước khi chạy. Gói dữ liệu do Drive quản
lý, repo lưu mã importer và checksum chuẩn.

Importer tạo UUID ổn định theo định danh nguồn, lưu hàm lượng gốc và trạng thái
phân tích, giữ nullable cho cơ chế hoặc khuyến nghị không có trong DDInter. Có
thể chạy lại cùng release. Việc nhập release khác vào DB đang dùng release này
cần đối chiếu định danh và liên kết đơn thuốc trước khi chuyển dữ liệu. Cặp
thiếu rule đã được rà soát trả `INSUFFICIENT_DATA` vì release chưa có coverage
âm tính.
