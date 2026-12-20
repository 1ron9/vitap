# VitaP — Sổ tay sức khỏe cá nhân

[![CI](https://github.com/1ron9/vitap/actions/workflows/ci.yml/badge.svg?branch=dev)](https://github.com/1ron9/vitap/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-19%20%2B%20Vite-61DAFB?logo=react&logoColor=111827)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-336791?logo=postgresql&logoColor=white)

VitaP là đồ án Nhập môn Công nghệ Phần mềm tại Trường Đại học Khoa học Tự nhiên,
ĐHQG-HCM. Dự án hướng tới quản lý hồ sơ sức khỏe, số hóa đơn thuốc, tra cứu tương tác
thuốc và trợ lý thông tin y tế có dẫn nguồn.

> **Demo trực tuyến:** Web App tại [`vitap-vn.vercel.app`](https://vitap-vn.vercel.app) · API Docs tại [`vitap-api.duckdns.org/docs`](https://vitap-api.duckdns.org/docs)

## Chức năng và trạng thái

| Phân hệ | Đã triển khai | Ghi chú / Kiểm chứng |
|---|---|---|
| **M0 — Tài khoản & Bảo mật** | Đăng ký/đăng nhập UI, JWT + refresh rotation, logout, phiên Guest (TTL 24h), thu hồi đồng thuận `POST /api/v1/auth/consent/revoke` (`AU-02`), Rate Limiting, Daily Quota (UTC+7), Turnstile tùy chọn | Zero-Trust kiểm tra ownership/consent tại service & repository (`EV-06`) |
| **M1 — Sức khỏe** | Hồ sơ, bệnh nền, dị ứng & khai báo không dị ứng, Journal 4 chỉ số + triệu chứng có cấu trúc, preferences, medication courses, Dashboard số đo gốc & thống kê ngày/tuần/tháng | Quy đổi đường huyết & gom nhóm ngày/tuần/tháng (`EV-05`: 5/5 PASS); dải tham chiếu theo ngữ cảnh thuộc phạm vi mở rộng |
| **M2 — Thuốc, OCR & DDI** | Quét đơn thuốc bất đồng bộ bằng **Hybrid OCR 3 tầng** (`PaddleOCR + VietOCR` → `Text-LLM` → `Gemini VLM`), private storage xóa EXIF GPS, UI review/save đơn riêng tư, tra cứu thuốc/hoạt chất (DAV/DDInter) & Rule Engine DDI 4 trạng thái | DDI Rule Engine (`EV-03`: 30/30 — 100%); dữ liệu đầy đủ nạp qua `data_seed.import_m2_v1` |
| **M3 — Trợ lý AI (RAG)** | 7 endpoint `/api/v1/ai/*` & Chatbot UI đa phiên (`PERSONAL`/`GENERAL`), kết nối ngữ cảnh M1 & tương tác thuốc M2, Hybrid RAG (`pgvector` 768d + `pg_trgm` RRF + BGE reranker circuit breaker), guardrails 3 lớp (cấp cứu 115, chặn đổi liều, citation `[n]`) | Hỗ trợ chạy offline (`USE_MOCK_AI=true`) hoặc live (`Gemini` → `Groq` + `Ollama` `nomic-embed-text-v2-moe`) |

Frontend dùng React/TypeScript/Vite. Đọc thêm [hướng dẫn Dashboard](docs/m1-dashboard.md),
[bàn giao M3](docs/m3/HANDOFF-M3.md) và các tài liệu lưu trữ Đợt A/B/C trong
[docs/history/](docs/README.md). Fixture và dữ liệu demo chỉ phục vụ kiểm thử/trình diễn,
không phải bằng chứng y khoa.

## Chạy dự án

Yêu cầu Git, Docker Engine/Desktop (Linux containers) và Docker Compose v2 hỗ trợ `up --wait`.
Nếu chạy Frontend trực tiếp trên máy host: Node >=22.12 và `pnpm` theo `frontend/package.json`
(CI dùng Python 3.11 và Node 22.13).

### 1. Dựng toàn bộ hệ thống tái lập 1 lệnh (Docker Compose)

Tại thư mục gốc repo, tạo tệp cấu hình `.env` từ mẫu:

```powershell
Copy-Item .env.example .env
```

*(Linux/macOS dùng `cp .env.example .env`. Tệp mẫu đã có giá trị local mặc định với `USE_MOCK_AI=true`; bắt buộc đổi `POSTGRES_PASSWORD`, `SECRET_KEY` và cấu hình API key nếu mở công khai.)*

Khởi chạy **toàn bộ stack** (`PostgreSQL 16 + pgvector`, `backend-init`, `backend`, `worker` Hybrid OCR/TTL cleanup và `frontend` Nginx) bằng một lệnh:

```bash
docker compose --profile full up -d --build --wait
```

- `backend-init` tự động chờ DB healthy, chạy `alembic upgrade head`, nạp fixture M2 (`seed_dev`) và fixture M3 (`seed_m3_fixture`) trước khi `backend` và `worker` khởi động.
- Nếu muốn bật thêm **Ollama** (`nomic-embed-text-v2-moe`) để chạy RAG live tại local, thêm `--profile live-ai`, đặt `USE_MOCK_AI=false`, `OLLAMA_BASE_URL=http://ollama:11434`, `GEMINI_API_KEY` trong `.env`, và tải model nhúng ở lần khởi chạy đầu tiên bằng `docker compose exec ollama ollama pull nomic-embed-text-v2-moe`.
- Với DB có sẵn, đọc [hướng dẫn migration](docs/development.md#database-và-migration) trước khi nâng cấp; xem thêm [hướng dẫn OCR thật](docs/development.md#ocr-thật).

### 2. Chế độ phát triển Frontend hot-reload (tuỳ chọn)

Nếu chỉ cần dựng `db`, `backend` và `worker` trong Docker rồi chạy Vite ở host:

```bash
docker compose up -d --build --wait
```

Mở terminal thứ hai:

```powershell
cd frontend
Copy-Item .env.example .env
pnpm install --frozen-lockfile
pnpm dev
```

*(Linux/macOS dùng `cp .env.example .env`. Mặc định `VITE_USE_MOCK=false` gọi API thật; đổi `true` và khởi động lại Vite để xem offline preview.)*

### 3. Nạp tài khoản & dữ liệu demo cố định

Sau khi stack đã chạy, nạp bộ 3 tài khoản demo chuẩn hóa (idempotent, dùng được ngay sau `seed_dev` hoặc `import_m2_v1`):

```bash
docker compose exec backend python -m data_seed.seed_test_scenarios
```

Mật khẩu dùng chung cho cả 3 tài khoản demo: `Vitap@Dev2026`.

| Tài khoản | Vai trò demo | Dữ liệu có sẵn |
|---|---|---|
| `patient.chronic@vitap.vn` | Bệnh nhân mạn tính (Nguyễn Văn An) | ĐTĐ Type 2 + Tăng huyết áp, dị ứng Penicillin, 30 ngày nhật ký 4 chỉ số, đơn thuốc Metformin + Amlodipine, medication courses (`ACTIVE`/`COMPLETED`/`STOPPED`) |
| `patient.ddi@vitap.vn` | Cảnh báo tương tác thuốc `MAJOR` (Trần Thị Bình) | Bệnh tim thiếu máu cục bộ + GERD, đơn thuốc **Clopidogrel 75mg + Omeprazole 20mg** (tương tác mức `MAJOR`), xác nhận không dị ứng |
| `patient.empty@vitap.vn` | Tài khoản trống (Lê Hoàng Long) | 0 bệnh nền, 0 nhật ký, 0 đơn thuốc — dùng kiểm thử luồng người dùng mới |

### 4. Kiểm tra dịch vụ sau khi khởi chạy

| Địa chỉ | Mục đích |
|---|---|
| http://localhost:5173 | Giao diện web VitaP |
| http://localhost:8000/docs | Swagger / OpenAPI UI |
| http://localhost:8000/health | Liveness check của process backend |
| http://localhost:8000/ready | Readiness check kết nối PostgreSQL + `pgvector` (HTTP `200`) |

`/ready` không xác nhận schema nghiệp vụ đã migrate; kiểm tra khởi tạo bằng `docker compose logs backend-init`. PostgreSQL trong Compose publish `127.0.0.1:5432`, còn `backend`/`worker` kết nối nội bộ qua hostname `db`.

Để triển khai bản public demo HTTPS (`Azure VM + Caddy + Vercel`), xem [Kế hoạch triển khai Sprint 7](docs/DEPLOYMENT_PLAN.md).

## Tài liệu

Bắt đầu từ [mục lục docs/](docs/README.md). Tài liệu cấp dự án được quản lý trong Git;
Drive lưu nguồn làm việc và dataset lớn.

- [Drive chung của nhóm](https://drive.google.com/drive/folders/1_ik5G4XIdZu2JeFgXxFPTC7FoMAGTaZg) (lưu dataset lớn, DB snapshot & tài liệu làm việc)
- [Mục lục tài liệu](docs/README.md) & [tài liệu lịch sử](docs/history/codebase-migration.md)
- [Kiến trúc và ranh giới module](docs/architecture.md)
- [Phát triển, migration và kiểm thử](docs/development.md)
- [Kế hoạch triển khai & vận hành demo (Sprint 7)](docs/DEPLOYMENT_PLAN.md)
- [Đóng góp và quy trình nhánh](CONTRIBUTING.md)
- [Hợp đồng API](contracts/README.md), [OpenAPI hiện hành](contracts/openapi.json)

`main` lưu phiên bản nhóm đã chốt; `dev` là nhánh tích hợp và thử nghiệm lâu dài.
Tính năng mới đi qua PR vào `dev` trước khi phát hành sang `main` qua PR đã duyệt.
