# Tài liệu VitaP

## Bắt đầu từ đâu

| Nhu cầu | Tài liệu |
|---|---|
| Giới thiệu, trạng thái chức năng và khởi động nhanh | [README dự án](../README.md) |
| Kiến trúc và ranh giới module | [architecture.md](architecture.md) |
| Dashboard M1, số đo gốc, thống kê và bộ lọc ngày | [m1-dashboard.md](m1-dashboard.md) |
| Cấu hình, migration, worker và kiểm thử | [development.md](development.md) |
| Kế hoạch triển khai local & public demo (Sprint 7) | [DEPLOYMENT_PLAN.md](DEPLOYMENT_PLAN.md) |
| Bàn giao phân hệ M3 AI Assistant | [m3/HANDOFF-M3.md](m3/HANDOFF-M3.md) |
| Báo cáo kiểm thử M3 & Milestone 4 | [m3/M3_TESTING_AND_MILESTONE4_REPORT.md](m3/M3_TESTING_AND_MILESTONE4_REPORT.md) |
| Làm task và mở PR theo quy trình dev → main | [CONTRIBUTING](../CONTRIBUTING.md) |
| Hợp đồng API đã triển khai | [Hướng dẫn contract](../contracts/README.md), [OpenAPI](../contracts/openapi.json) |
| Ghi nhận quyết định kỹ thuật | [decisions/](decisions/README.md) |
| Tài liệu lịch sử (Đợt A/B/C, M2/M3 plans, migration) | [m1-phase-a.md](history/m1-phase-a.md), [m1-phase-b-c.md](history/m1-phase-b-c.md), [M2_OCR_LASA_UPGRADE_PLAN.md](history/M2_OCR_LASA_UPGRADE_PLAN.md), [M3_PLAN_PHONG.md](history/M3_PLAN_PHONG.md), [M3_PLAN_TRI.md](history/M3_PLAN_TRI.md), [codebase-migration.md](history/codebase-migration.md) |

## Tài liệu repo và tài liệu Drive

[Drive chung](https://drive.google.com/drive/folders/1_ik5G4XIdZu2JeFgXxFPTC7FoMAGTaZg)
lưu tài liệu làm việc, thiết kế, báo cáo và dataset/snapshot lớn. Repo lưu hướng dẫn
vận hành, quyết định đã review, hợp đồng API và kết quả kiểm chứng cô đọng.

## Quy ước đặt tài liệu

- Đặt hướng dẫn cấp dự án trong `docs/`; giữ `README.md`/`CONTRIBUTING.md` ở root để dễ tìm.
- Giữ README mô tả riêng một module cạnh code; giữ OpenAPI cùng `contracts/`.
- Đặt quyết định mới trong `decisions/`, ghi rõ trạng thái và link PR review.
- Đặt tài liệu lịch sử trong `history/`; không dùng bản cũ làm hướng dẫn hiện hành.
- Cập nhật mục lục và relative links khi thêm hoặc di chuyển file.
- `docs/private/` và `docs/_exports/` bị ignore; kiểm tra dữ liệu nhạy cảm trước khi stage.

AI agent đọc [AGENTS.md](../AGENTS.md) và đối chiếu trực tiếp code, routes, OpenAPI và test trong repo.
