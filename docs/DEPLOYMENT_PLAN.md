# Kế Hoạch Triển Khai & Vận Hành Demo — Hệ Thống VitaP (`Sprint 7`)

> **Phụ trách triển khai:** Minh Trí (`@takryudor` — AI/Frontend & Deploy Sprint 7) phối hợp Trọng (`@1ron9` — Backend/DB Review)  
> **Cơ sở hạ tầng hiện có:** [`compose.yaml`](../compose.yaml), [`.env.example`](../.env.example), [`backend/.env.example`](../backend/.env.example)  
> **Cập nhật:** 17/12/2026 (Sprint 7 — đồng bộ Hybrid OCR 3 tầng sau PR `#44`–`#45`, baseline `origin/dev` `bb74ec0`)

---

## 1. Mục tiêu & Phạm vi triển khai

Tài liệu này chốt phương án triển khai phục vụ đồng thời **2 chế độ** trước buổi bảo vệ đồ án:

1. **Chế độ A — Local / Vấn đáp tái lập 1 lệnh (`FD-08`):** Dựng sạch toàn bộ stack (`PostgreSQL 16 + pgvector`, migration Alembic, seed dữ liệu mẫu, FastAPI Backend, OCR Worker, Frontend Vite) trên máy chấm thi hoặc máy thành viên bằng Docker Compose (`compose.yaml`).
2. **Chế độ B — Public Demo cho nhóm & bạn bè test (`FD-09`):** Mở link HTTPS công khai để trải nghiệm trọn luồng (đăng ký/Guest, quét đơn thuốc OCR, tra cứu thuốc & DDI, nhật ký sức khỏe, hỏi đáp AI M3) nhưng **có kiểm soát spam, chống cháy API key và chống treo RAM/CPU**.

---

## 2. Kiến trúc triển khai (Ngân sách 0 đồng)

Ưu tiên tận dụng gói **Azure for Students** (`$100` credit + 12 tháng free services) kết hợp **Vercel** (miễn phí cho Frontend React/Vite SPA) — **không cần thuê thêm Supabase hay Render**:

### Phương án 1 — Kiến trúc chính thức đã chọn: Vercel FE + Azure VM `Standard_B2s_v2` (`8 GiB RAM`) + Caddy Auto HTTPS
Phù hợp nhất để mở link công khai đầy đủ mọi tính năng (gồm cả PaddleOCR & Ollama embedding) mà không bị giới hạn `512 MB` RAM hay cold start:

```text
Người dùng (Browser)
  ├──► Vercel (Static React/Vite SPA) ──► VITE_API_URL=https://<domain>/api/v1
  └──► sslip.io / DuckDNS ──► Azure VM Standard_B2s_v2 (2 vCPU / 8 GiB RAM, Ubuntu 24.04, Japan East)
                                └── Caddy Reverse Proxy (Auto HTTPS :443 + IP Header)
                                      ├── backend (FastAPI, uvicorn --workers 1, :8000)
                                      ├── worker  (Hybrid OCR 3 tầng: PaddleOCR + VietOCR + Text-LLM/Gemini VLM fallback + TTL cleanup)
                                      ├── ollama  (nomic-embed-text-v2-moe, profile live-ai)
                                      └── db      (pgvector/pgvector:0.8.1-pg16)
```

> **Hạ tầng Azure, quy trình Git & cấu hình chịu tải:**
> - **Thông số VM & tiết kiệm `$100` credit:** Resource Group `vitap-rg`, VM `vitap-vm`, Region **`Japan East`**, size **`Standard_B2s_v2`** (`2 vCPU / 8 GiB RAM`, SSD `30 GiB StandardSSD_LRS`), Static Public IP, NSG mở đúng 3 cổng `22 / 80 / 443` (không mở public `5432`, `8000`, `11434`). Bật **Auto-shutdown lúc `23:00` (`UTC+07:00`)** và giữ **`Stopped (deallocated)`** khi chưa demo (`$0/giờ` compute, chỉ tốn rất nhỏ tiền đĩa).
> - **Tài nguyên & tải đồng thời:** Toàn stack khi bật Hybrid OCR (`PyTorch CPU + VietOCR + PaddleOCR` với `OCR_WARMUP_ON_START=true`) + Ollama + Postgres + FastAPI tiêu tốn nền khoảng **`3.5–4.5 GB` RAM**, vì vậy `8 GiB RAM` + `2 GB` Swap đáp ứng ổn định khoảng **`10–30` user đồng thời** (OCR xử lý tuần tự theo hàng đợi `background_jobs`).
> - **Quy trình deploy từ nhánh `dev`:** Azure VM chỉ cần `git pull` nhánh `dev` và chạy `docker compose -f compose.yaml -f compose.prod.yaml --profile live-ai up -d --build` (không cần đóng gói thủ công hay GitHub Actions CD lên VM). Frontend trên Vercel trỏ Production Branch vào **`dev`** (`<project-name>.vercel.app`, vd `vitap.vercel.app` hoặc `vitap-demo.vercel.app`), sau đó khóa `CORS_ORIGINS` đúng URL đó; cuối Sprint 7 mới merge `dev` → `main` một lần khi chốt Feature Freeze.
> - **Tên miền HTTPS miễn phí:** Dùng `<ip-gach-ngang>.sslip.io` (hoặc subdomain **DuckDNS**) trỏ về Static IP của VM để Caddy tự xin và gia hạn chứng chỉ Let's Encrypt, tránh lỗi *Mixed Content* khi Frontend HTTPS trên Vercel gọi API.

### Phương án 2 — Dự phòng không quản trị VM: Vercel FE + Render Free (`512 MB`) + Azure PostgreSQL (`B1ms` Free)
Chỉ dùng nếu cần phương án thuần PaaS dự phòng:
- **Backend:** Render Web Service gói Free (`512 MB RAM`, tự ngủ sau 15 phút → cold start ~30–50s); bắt buộc tắt PaddleOCR local (chỉ dùng VLM fallback với ảnh nhỏ) và đặt Ollama ở host ngoài.
- **Database:** Azure Database for PostgreSQL Flexible Server gói `B1ms` (bật `pgvector`, kết nối `sslmode=require`).

---

## 3. Ma trận biến môi trường & Secrets (`.env` mẫu)

> **Quy tắc bất biến:** Tuyệt đối **không commit** `.env` thật hay API key lên Git; chỉ cập nhật `.env.example` với giá trị giả lập/để trống.

| Nhóm | Biến môi trường | Giá trị mẫu / Quy ước triển khai | Bắt buộc |
| :--- | :--- | :--- | :---: |
| **Database** | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `db` / `5432` / `vitap` / `vitap` / `<mật khẩu mạnh ngẫu nhiên>` | Có |
| **Auth & Proxy** | `SECRET_KEY` | Chuỗi random `>= 32` bytes (`openssl rand -hex 32`), thay giá trị local | Có |
| | `CORS_ORIGINS` | `["https://<app>.vercel.app","http://localhost:5173"]` (cấm `"*"` khi mở public) | Có |
| | `TRUST_PROXY_HEADERS`, `VITAP_API_DOMAIN` | `true` (khi chạy sau Caddy) / `<domain>` cho Caddy Auto HTTPS | Production |
| | `ACCESS_TOKEN_EXPIRE_MINUTES`, `REFRESH_TOKEN_EXPIRE_DAYS`, `GUEST_TOKEN_EXPIRE_HOURS` | `15` / `7` / `24` | Có |
| **AI M3 (RAG)** | `USE_MOCK_AI` | `false` (public demo thật) / `true` (chạy local offline không cần key) | Có |
| | `GEMINI_API_KEY`, `GEMINI_API_KEY_FALL_BACK` | Key 1 & Key 2 cho tuyến `Gemini 3.1 Flash-Lite` | Khi live |
| | `GROQ_API_KEY` *(hoặc `FALLBACK_LLM_API_KEY` + `FALLBACK_LLM_BASE_URL`)* | Key dự phòng khi Gemini trả `429`/lỗi | Khuyến nghị |
| | `GEMINI_MODEL`, `EMBEDDING_MODEL`, `OLLAMA_BASE_URL`, `RERANKER_URL` | `gemini-3.1-flash-lite`, `nomic-embed-text-v2-moe`, `http://ollama:11434`, `""` | Có |
| **OCR M2** | `OCR_MODE`, `OCR_LANG`, `OCR_PADDLE_DEVICE`, `OCR_DET_MODEL`, `OCR_REC_MODEL`, `STORAGE_ROOT` | `hybrid`, `vi`, `cpu`, `PP-OCRv5_mobile_det`, `latin_PP-OCRv5_mobile_rec`, `/app/storage` | Có |
| | `OCR_CPU_THREADS`, `OCR_WARMUP_ON_START`, `OCR_LOCAL_TIMEOUT_SECONDS`, `OCR_TIMEOUT_SECONDS` | Local: `4` / `true` / `25` / `30`; **trên Azure VM (`2 vCPU`) bắt buộc override `OCR_CPU_THREADS=2` & `MKL_NUM_THREADS=2`** | Có |
| | `OCR_ENABLE_TEXT_LLM_FALLBACK`, `OCR_ENABLE_VLM_FALLBACK`, `OCR_VLM_MAX_CALLS_PER_MINUTE`, `OCR_VLM_DAILY_QUOTA` | `true`, `true`, `10`, `200` (đã có `VlmBudgetGuard` trong `vision_model.py`) | Có |
| | `GEMINI_VISION_MODEL`, `GEMINI_VISION_FALLBACK_MODELS` | `gemini-2.5-flash` (thay `gemini-3.8-flash` cũ) và `gemini-2.5-flash-lite,gemini-flash-lite-latest,gemini-flash-latest` | Khi live |
| **Chống Spam & Quota** | `AUTH_LOGIN_RATE_LIMIT_PER_MINUTE`, `AUTH_REGISTER_RATE_LIMIT_PER_MINUTE` | Gợi ý public demo: `10` (`/login`, `/refresh`) & `5` (`/register`) mỗi IP/phút (`429`) | Public demo |
| | `OCR_RATE_LIMIT_PER_MINUTE`, `GUEST_SESSION_RATE_LIMIT_PER_MINUTE` | Gợi ý public demo: `5` (`/prescriptions/ocr`) & `10` (`/guest-sessions`) mỗi IP/phút | Public demo |
| | `MAX_REGISTERED_USERS`, `DAILY_CHAT_QUOTA`, `DAILY_OCR_QUOTA`, `DAILY_AI_GLOBAL_QUOTA` | Gợi ý: `100` user / `30` chat/user/ngày / `5` OCR/user/ngày / `500` tổng AI toàn hệ thống/ngày (`<= 0` = tắt) | Public demo |
| | `DEMO_INVITE_CODE`, `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` *(tùy chọn)* | Mã mời & Cloudflare Turnstile; để trống = bỏ qua tự động (local/CI xanh) | Tùy chọn |

---

## 4. Cơ chế Hardening: Chống Spam, Rate Limiting, Quota & Bảo mật

Khi mở link công khai, hệ thống áp dụng **5 lớp gia cố** (trong đó một phần đã hợp nhất trên `dev`, phần còn lại đóng gói trong **Sprint 7 Phase 1**):

1. **Rate Limiting theo IP & User (`429 RATE_LIMITED` + `Retry-After`):**
   - **Đã có trên `dev`:** [`backend/app/shared/rate_limit.py`](../backend/app/shared/rate_limit.py) đã cài `limit_guest_session` (`/api/v1/guest-sessions`), `limit_ocr_upload` (`/api/v1/prescriptions/ocr`, kèm giới hạn `10 MiB`), đọc rightmost `X-Forwarded-For` khi bật `TRUST_PROXY_HEADERS` và dọn bucket khi vượt `10_000` key; M3 có [`SlidingWindowRateLimiter`](../backend/app/modules/ai_assistant/rate_limit.py).
   - **Bổ sung Sprint 7:** Tách 2 ngưỡng Auth là `limit_auth_login` (`10 req/phút` cho `POST /api/v1/auth/login` & `/refresh`) và `limit_auth_register` (`5 req/phút` cho `POST /api/v1/auth/register`), chuẩn hóa ghi IP thực qua `get_client_ip(request)` khi đăng ký, và bổ sung test dọn bucket `_evict_expired_buckets`.
   - *Lưu ý triển khai:* `SlidingWindowRateLimiter` lưu state in-memory nên backend Docker **giữ `--workers 1`**.
2. **Giới hạn Quota ngày chống cháy API Key LLM/VLM (không thêm bảng DB mới):**
   - Truy vấn trực tiếp số bản ghi tính từ `00:00:00+07:00` (`Asia/Ho_Chi_Minh`) trên bảng sẵn có: `chat_messages` (`DAILY_CHAT_QUOTA=30`/user/ngày), `ocr_jobs` (`DAILY_OCR_QUOTA=5`/principal/ngày), trần tổng toàn hệ thống (`DAILY_AI_GLOBAL_QUOTA=500` lượt AI/ngày gồm cả chat + OCR) và tổng số `users` (`MAX_REGISTERED_USERS=100`); vượt ngưỡng trả `429` kèm `Retry-After` đến `00:00` ngày hôm sau (UTC+7), cùng tùy chọn `DEMO_INVITE_CODE` qua header `X-Demo-Invite-Code` nếu chỉ muốn mở cho người có mã.
3. **Cloudflare Turnstile tùy chọn:**
   - Hỗ trợ kiểm tra token qua header `X-Turnstile-Token` / `CF-Turnstile-Response` trên `/register`, `/login`, `/guest-sessions` (giữ nguyên tương thích `StrictDTO(extra="forbid")` của các test hiện tại). Khi `TURNSTILE_SECRET_KEY` để trống thì tự bỏ qua (no-op) để local dev và CI không bị phụ thuộc mạng ngoài.
4. **Xử lý quá tải & suy giảm nhẹ (Graceful Degradation):**
   - **Tầng LLM:** Định tuyến 1 chiều `Gemini Key 1 → Gemini Key 2 → Groq → HTTP 200 (answer_status="INSUFFICIENT_EVIDENCE", AI_BUSY_MESSAGE)` giúp giao diện không bao giờ sập `500` dù hết quota LLM.
   - **Tầng OCR Worker:** Xử lý bất đồng bộ (`202 Accepted` + polling `GET /api/v1/ocr-jobs/{job_id}`) với pipeline Hybrid 3 tầng (`PaddleOCR + VietOCR` → `Text-LLM` → `Gemini VLM`, đạt `F1 = 99.92%`, `All-5 Norm = 91.10%`, `P95 = 2.91s`, `0%` fallback VLM trên 501 đơn VAIPE); trên `Standard_B2s_v2` (`8 GiB RAM`, nền stack ~`3.5–4.5 GB`) kèm `2 GB` Swap dự phòng tránh OOM và giữ cứng bước Confirm thủ công trên UI theo benchmark LASA (`best_lasa_thresholds.json`: `0.92 / 0.65 / 0.07 / 0.98 / 0.10`, cân nhắc đồng bộ vào `medication/service.py`).
   - **Tầng Database:** Giữ connection pool gọn; M3 đã dời write transaction ra ngoài lời gọi LLM để không giữ khóa DB khi chờ API ngoài.
   - **Ranh giới bảo mật tầng mạng:** Rate Limit + Daily Quota + `bcrypt` + M3 Input/Output Guardrails bảo vệ tốt tầng ứng dụng (chống spam, brute-force, cháy API key, prompt injection phổ biến); nếu cần lớp chống DDoS tầng mạng (L3/L4/L7 volumetric) thì gắn thêm **Cloudflare Proxy (Free)** phía trước VM.
5. **Quyền riêng tư, Thu hồi đồng thuận (`AU-02`) & Dọn rác (`PV-03`):**
   - Ảnh đơn thuốc lưu trong volume nội bộ `private_storage:/app/storage`, xóa EXIF GPS trước khi lưu, không có URL public.
   - **Bổ sung Sprint 7 (`AU-02`):** Thêm endpoint `POST /api/v1/auth/consent/revoke` cập nhật `UserConsent.revoked_at` — tái sử dụng các kiểm tra `revoked_at IS NOT NULL` đã có sẵn ở Auth/Health/OCR/M3 để chặn truy cập tức thì ngay sau khi rút đồng thuận.
   - **Xác minh `PV-03`:** Worker (`app/workers/runner.py`) đã có `_queue_expired_prescription_files()` dọn tệp ảnh hết hạn; bổ sung test xác nhận dọn đầy đủ dữ liệu OCR của phiên Guest quá TTL `24h`.

---

## 5. Đóng gói Docker (`compose.yaml`, `compose.prod.yaml`, `Caddyfile` & `.env.example`)

Tách rõ cấu hình local và cấu hình chạy public HTTPS trên Azure VM để chạy tái lập 1 lệnh ở local không bao giờ bị vướng chứng chỉ tên miền:

1. **[`compose.yaml`](../compose.yaml) (Dùng cho Local / máy chấm thi):**
   - **Bỏ `profiles: [worker]`** khỏi `worker` để 1 lệnh `docker compose up -d --build` bật mặc định đầy đủ `db` → `backend-init` → `backend` + `worker`.
   - Truyền đủ biến mới (`CORS_ORIGINS`, `TRUST_PROXY_HEADERS`, `GEMINI_API_KEY_FALL_BACK`, `GROQ_API_KEY` / `FALLBACK_LLM_*`, biến Hybrid OCR 3 tầng gồm `OCR_MODE=hybrid`, `OCR_DET_MODEL`, `OCR_REC_MODEL`, `OCR_CPU_THREADS`, `OCR_ENABLE_*`, `OCR_VLM_*`, `OCR_WARMUP_ON_START=true`, `OCR_LOCAL_TIMEOUT_SECONDS=25`, `OCR_TIMEOUT_SECONDS=30`, `GEMINI_VISION_MODEL` mặc định `gemini-2.5-flash` thay `gemini-3.8-flash` cũ, `GEMINI_VISION_FALLBACK_MODELS`, Turnstile & Quota/Rate-limit) vào `backend` và `worker`; gỡ biến thừa `KAGGLE_MEDGEMMA_NGROK_URL`, giữ cố định 2 volume cache `paddlex_cache:/home/appuser/.paddlex` và `vietocr_cache:/home/appuser/.cache` (tùy chọn `--build-arg PRELOAD_OCR_MODELS=true`).
   - Đồng bộ `backend-init` chạy idempotent `alembic upgrade head`, seed danh mục thuốc/DDI và `python -m data_seed.seed_m3_fixture`.
   - Bổ sung service `frontend` dưới **`profiles: [full]`** (`frontend/Dockerfile` + `docker/nginx/frontend.conf`) và service `ollama` dưới **`profiles: [live-ai]`** để chạy được Web/API/Worker/Embedding cục bộ không cần cài đặt thủ công.
2. **`compose.prod.yaml` & `Caddyfile` (Overlay cho Production trên Azure VM):**
   - Khởi chạy ghép: `docker compose -f compose.yaml -f compose.prod.yaml --profile live-ai up -d --build`.
   - Chạy `backend` với `--workers 1 --proxy-headers --forwarded-allow-ips=*`, bật `TRUST_PROXY_HEADERS=true`, **override `OCR_CPU_THREADS=2` và `MKL_NUM_THREADS=2`** cho `worker` trên VM `2 vCPU`, thêm service `caddy` (`:80`/`:443`) tự cấp TLS Let's Encrypt cho `VITAP_API_DOMAIN`.
3. **[`.env.example`](../.env.example) & [`backend/.env.example`](../backend/.env.example):**
   - Đồng bộ đầy đủ biến mới kèm chú thích rõ ràng; giữ mặc định `USE_MOCK_AI=true` cho môi trường local offline.

---

## 6. Quy trình chạy tái lập, Backup & Checklist nghiệm thu

### A. Chạy tái lập 1 lệnh trên môi trường local sạch
```bash
cp .env.example .env   # Điền POSTGRES_PASSWORD, SECRET_KEY và các API key nếu bật USE_MOCK_AI=false
docker compose -f compose.yaml up -d --build
curl -sf http://127.0.0.1:8000/ready
# Tuỳ chọn dựng luôn Frontend offline qua Nginx:
docker compose -f compose.yaml --profile full up -d --build
```
- Kỳ vọng `/ready` trả HTTP `200` với trạng thái database & `pgvector` sẵn sàng; kiểm tra `docker compose -f compose.yaml logs backend-init` thấy migration và seed hoàn tất không lỗi.

### B. Chiến lược Snapshot 3 trạng thái & Backup / Restore PostgreSQL

> **Nguyên tắc trên VM:** Chế độ **A** (Local) và **B** (Public HTTPS) là **2 môi trường triển khai**, còn 3 trạng thái dữ liệu (**Testing bạn bè / Clean Master / Demo bảo vệ**) được quản lý trên **1 container PostgreSQL duy nhất** bằng snapshot `pg_dump` / `psql` (không cần dựng 3 stack hay 3 container DB):
> - `snapshot_clean_master.sql`: chỉ có Master Data (`import_m2_v1.py` + RAG corpus), `0` user.
> - `snapshot_friends_test_YYYY-MM-DD.sql`: bản sao lưu giai đoạn nhóm & bạn bè test.
> - `snapshot_demo_defense.sql`: Master Data + 2–3 tài khoản demo cố định có sẵn hồ sơ/thuốc/nhật ký phục vụ bảo vệ (trên cùng DB này vẫn đăng ký tài khoản mới hoặc dùng Guest sạch bình thường nhờ Zero-Trust cách ly theo `user_id`).
> - *Tùy chọn tách cứng DB:* nếu muốn tách riêng dữ liệu test và dữ liệu demo trong cùng 1 container Postgres, chỉ cần tạo thêm 1 database và đổi giá trị `POSTGRES_DB` trong `.env` rồi khởi động lại `backend`/`worker`.

```bash
# Backup / tạo snapshot trước khi nâng cấp hoặc trước giờ demo
docker compose -f compose.yaml exec -T db \
  pg_dump -U vitap -d vitap --clean --if-exists > snapshot_friends_test_$(date +%F).sql

# Restore lại trạng thái sạch hoặc bản demo bảo vệ (~5-10 giây)
docker compose -f compose.yaml exec -T db \
  psql -U vitap -d vitap < snapshot_demo_defense.sql
```

### C. Checklist nghiệm thu trước khi mở link demo
- [ ] Không có `.env` thật hay API key bị commit trong lịch sử git (`git status` sạch).
- [ ] `CORS_ORIGINS` khớp đúng domain HTTPS của Frontend (Vercel), không để `*`.
- [ ] Spam liên tiếp vào `/api/v1/auth/*`, `POST /api/v1/prescriptions/ocr` và `/api/v1/ai/chat/...` trả đúng `429` kèm `Retry-After`.
- [ ] Vượt quota ngày trả thông báo giới hạn thân thiện, không làm sập API (`500`).
- [ ] Nếu bật `TURNSTILE_SECRET_KEY`, request thiếu token hợp lệ bị chặn đúng quy định.
- [ ] Khi tạm ngắt key Gemini chính, M3 tự fallback sang Key 2 / Groq hoặc trả `AI_BUSY_MESSAGE` (HTTP `200`).
- [ ] Ảnh đơn thuốc lưu trong `private_storage`, không có URL public; job Guest TTL `24h` được dọn sạch; rút consent (`AU-02`) chặn truy cập ngay.
- [ ] Chạy thông suốt kịch bản **End-to-End (Bước 1→7)** trên bản deploy công khai (Guest OCR → Tra cứu/DDI → Đăng ký → Profile/Journal/Dashboard → Chat AI M3 có trích dẫn `[n]` & cảnh báo cấp cứu `115`).

---

## 7. Lộ trình thực hiện từng Pha (Sprint 7)

| Pha | Nội dung chính | Điểm kiểm tra (`Gate`) |
| :---: | :--- | :--- |
| **Phase 0** | ✅ Đã xong: đồng bộ `dev` lên `origin/dev` (`bb74ec0`) và rẽ nhánh `feat/s7-deploy-production` | `git status` sạch ngoài tài liệu đang cập nhật, đúng base `bb74ec0` |
| **Phase 1** | Code Hardening (Auth rate limit, Daily Quota, Turnstile tùy chọn, `AU-02` + test `PV-03`, vá minor `Result.tsx`/`service.py`) & đồng bộ `compose.yaml` + `compose.prod.yaml` + `Caddyfile` + `.env.example` | Pass `pytest` (SQLite + PG), Vitest, `docker compose config` & dựng local `/ready` `200` trước khi mở PR vào `dev` |
| **Phase 2** | **Start** Azure VM `vitap-vm` đã tạo, thêm Swap `2 GB`, cài Docker, `git pull` `dev`, cấu hình `.env` trên VM (`OCR_CPU_THREADS=2`), gắn `sslip.io` / DuckDNS & chạy `compose.prod.yaml` + `ollama pull nomic-embed-text-v2-moe` | `curl -sf https://<domain>/ready` trả HTTP `200` |
| **Phase 3** | Deploy Frontend (`vitap/frontend`) lên Vercel trỏ trực tiếp nhánh `dev` (`VITE_API_URL=https://<domain>/api/v1`), khóa `CORS_ORIGINS`, nghiệm thu 8/8 mục §6C & chốt Feature Freeze (`dev -> main` ở mốc release cuối) | Toàn bộ User Flow Bước 1→7 xanh trên bản public |
