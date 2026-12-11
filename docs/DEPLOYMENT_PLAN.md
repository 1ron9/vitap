# Kế Hoạch Triển Khai & Vận Hành Demo — Hệ Thống VitaP

> **Tài liệu phối hợp:** Trọng (`@1ron9` — Backend/DevOps Lead) & Minh Trí (`@takryudor` — AI/Frontend Lead)  
> **Cơ sở hạ tầng hiện có:** [`compose.yaml`](../compose.yaml), [`.env.example`](../.env.example), [`backend/.env.example`](../backend/.env.example)  
> **Cập nhật:** 09/12/2026

---

## 1. Mục tiêu & Phạm vi triển khai

Tài liệu này chốt phương án triển khai phục vụ đồng thời **2 chế độ**:

1. **Chế độ A — Local / Vấn đáp tái lập 1 lệnh:** Dựng sạch toàn bộ stack (`PostgreSQL 16 + pgvector`, migration Alembic, seed dữ liệu mẫu, FastAPI Backend, OCR Worker, Frontend Vite) bằng Docker Compose.
2. **Chế độ B — Public Demo cho người dùng thử tạo tài khoản & test:** Mở link HTTPS công khai để thử nghiệm các luồng chính (đăng ký/Guest, quét đơn thuốc OCR, tra cứu DDI, nhật ký sức khỏe, hỏi đáp AI M3) nhưng **có kiểm soát spam, chống cháy API key và chống treo RAM/CPU**.

---

## 2. Kiến trúc triển khai (2 phương án ngân sách 0 đồng)

Ưu tiên tận dụng gói **Azure for Students** (`$100` credit + 12 tháng dịch vụ miễn phí) kết hợp **Vercel** (miễn phí cho Frontend SPA):

### Phương án 1 — Khuyến nghị số 1 (0đ trọn vẹn mọi tính năng): Vercel FE + Azure VM `B2s` Docker (`4 GB RAM`)
Phù hợp nhất để mở link thử nghiệm đầy đủ mọi luồng (kể cả PaddleOCR & Ollama embedding) mà không bị giới hạn RAM hay cold start:

```text
Người dùng (Browser)
  ├──► Vercel (Static React/Vite SPA) ──► VITE_API_URL=https://api.<domain>/api/v1
  └──► Cloudflare DNS/WAF ──► Azure VM Standard_B2s (2 vCPU / 4 GB RAM, Ubuntu)
                                  └── Caddy/Nginx Reverse Proxy (Auto HTTPS + IP limit)
                                        ├── backend (FastAPI, uvicorn --workers 1, :8000)
                                        ├── worker  (PaddleOCR + Gemini VLM fallback)
                                        ├── ollama  (nomic-embed-text-v2-moe, 768d)
                                        └── db      (pgvector/pgvector:0.8.1-pg16)
```

> **Cơ chế tính phí Azure VM (`$100` credit sinh viên):**
> - Azure tính **Pay-as-you-go theo giờ sử dụng thực tế**, không trừ một cục `$30` đầu tháng (`~$30/tháng` chỉ là ước tính khi bật VM chạy `24/7` suốt 730 giờ).
> - Khi chưa demo hoặc ban đêm, bấm **Stop (Deallocated)** trên Azure Portal (kèm **Auto-shutdown** hằng ngày): phí compute lúc tắt là **`$0/giờ`**, chỉ tốn rất nhỏ chi phí lưu trữ đĩa (`~$1–2/tháng`).

- **Ưu điểm:** Chạy nguyên [`compose.yaml`](../compose.yaml) 1 lệnh, đủ `4 GB RAM` cho PaddleOCR + `nomic-embed-text-v2-moe`, dữ liệu ảnh đơn thuốc nằm gọn trong volume nội bộ `private_storage`.

### Phương án 2 — Không quản trị VM (0đ thuần PaaS): Vercel FE + Render Free (`512 MB`) + Azure Database for PostgreSQL (`B1ms` Free)
Dùng nếu không muốn SSH cấu hình Linux VM / Docker:
- **Backend:** Render Web Service gói Free (`512 MB RAM`, tự ngủ sau 15 phút không truy cập → cold start ~30–50s).
- **Database:** Azure Database for PostgreSQL Flexible Server gói **Burstable `B1ms`** (miễn phí 12 tháng trong Azure for Students, bật sẵn extension `vector` / `pgvector`).
- **Đánh đổi bắt buộc trên gói Free `512 MB RAM`:**
  - Không chạy `worker` PaddleOCR local (dễ OOM ngay khi nạp model); đặt `OCR_MODE` dùng tuyến **Gemini VLM fallback** với ảnh nhỏ.
  - Không tự host được Ollama trên Render Free; cần `OLLAMA_BASE_URL` trỏ ra host ngoài (hoặc chấp nhận `USE_MOCK_AI=true` / fallback phù hợp khi demo).
- **Lưu ý bảo mật DB:** Bật SSL (`sslmode=require`) khi nối từ Render sang Azure PostgreSQL và chỉ mở `CORS_ORIGINS` cho domain Vercel chính thức.

---

## 3. Ma trận biến môi trường & Secrets (`.env` mẫu)

> **Quy tắc bất biến:** Tuyệt đối **không commit** `.env` thật hay API key lên Git; chỉ cập nhật `.env.example` với giá trị giả lập/để trống.

| Nhóm | Biến môi trường | Giá trị mẫu / Quy ước triển khai | Bắt buộc |
| :--- | :--- | :--- | :---: |
| **Database** | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | `db` / `5432` / `vitap` / `vitap` / `<mật khẩu mạnh ngẫu nhiên>` | Có |
| **Auth & CORS** | `SECRET_KEY` | Chuỗi random `>= 32` bytes (`openssl rand -hex 32`), thay giá trị local | Có |
| | `CORS_ORIGINS` | `["https://<app>.vercel.app","http://localhost:5173"]` (cấm `"*"` khi mở public) | Có |
| | `ACCESS_TOKEN_EXPIRE_MINUTES`, `REFRESH_TOKEN_EXPIRE_DAYS`, `GUEST_TOKEN_EXPIRE_HOURS` | `15` / `7` / `24` | Có |
| **AI M3 (RAG)** | `USE_MOCK_AI` | `false` (public demo thật) / `true` (chạy offline không key) | Có |
| | `GEMINI_API_KEY`, `GEMINI_API_KEY_FALL_BACK` | Key 1 & Key 2 cho tuyến `Gemini 3.1 Flash-Lite` | Khi live |
| | `GROQ_API_KEY` *(hoặc `FALLBACK_LLM_API_KEY` + `FALLBACK_LLM_BASE_URL`)* | Key dự phòng khi Gemini trả `429`/lỗi | Khuyến nghị |
| | `GEMINI_MODEL`, `EMBEDDING_MODEL`, `OLLAMA_BASE_URL`, `RERANKER_URL` | `gemini-3.1-flash-lite`, `nomic-embed-text-v2-moe`, `http://ollama:11434`, `""` | Có |
| **OCR M2** | `OCR_MODE`, `OCR_LANG`, `OCR_PADDLE_DEVICE`, `OCR_TIMEOUT_SECONDS`, `GEMINI_VISION_MODEL`, `STORAGE_ROOT` | `printed`, `vi`, `cpu`, `180`, `gemini-3.8-flash`, `/app/storage` | Có |
| **Chống Spam Public** *(bổ sung)* | `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` | Khóa Cloudflare Turnstile xác minh khi đăng ký / login / tạo Guest | Public demo |
| | `MAX_REGISTERED_USERS`, `DAILY_CHAT_QUOTA`, `DAILY_OCR_QUOTA`, `DEMO_INVITE_CODE` *(tùy chọn)* | Gợi ý: `100` user / `25` câu chat/user/ngày / `5` lượt OCR/user/ngày | Public demo |

---

## 4. Cơ chế chống Spam, Rate Limiting, Quota & Chịu tải

Khi mở link cho người dùng ngoài tự tạo tài khoản và trải nghiệm, hệ thống áp dụng các lớp bảo vệ sau:

1. **Chống bot đăng ký & tạo Guest hàng loạt:**
   - Gắn **Cloudflare Turnstile** ở `POST /api/v1/auth/register`, `POST /api/v1/auth/login` và `POST /api/v1/guest-sessions`.
   - Giới hạn IP (`5 req/phút/IP`) tại reverse proxy (Nginx/Caddy) hoặc middleware FastAPI; có thể bật thêm `MAX_REGISTERED_USERS` / `DEMO_INVITE_CODE` để đóng cổng khi đủ lượt test.
2. **Rate Limiting theo Endpoint:**
   - **AI Chat & Explain (`/api/v1/ai/*`):** Đã có sẵn [`SlidingWindowRateLimiter`](../backend/app/modules/ai_assistant/rate_limit.py) trả `HTTP 429` + header `Retry-After`.
   - **Auth & OCR:** Áp dụng bộ đếm trượt tương tự cho `/api/v1/auth/*` (theo IP) và `POST /api/v1/prescriptions/ocr` (`3–5 ảnh/phút/user`, đã có trần dung lượng `10 MiB`).
   - *Lưu ý triển khai:* `SlidingWindowRateLimiter` chạy in-memory nên backend Docker **giữ `--workers 1`**. Nếu scale nhiều worker, chuyển state sang Redis hoặc đặt rate limit ở Cloudflare/Nginx.
3. **Giới hạn Quota ngày chống cháy API Key LLM:**
   - Truy vấn trực tiếp số bản ghi trong 24h gần nhất ở bảng `chat_messages` (theo `session_id` của user) và `ocr_jobs` (theo `user_id`/`guest_session_id`) trước khi gọi LLM/VLM; vượt ngưỡng trả lỗi thân thiện yêu cầu quay lại ngày hôm sau.
4. **Xử lý khi nhiều người dùng truy cập cùng lúc:**
   - **Tầng LLM:** Định tuyến 1 chiều `Gemini Key 1 → Gemini Key 2 → Groq → HTTP 200 (answer_status="INSUFFICIENT_EVIDENCE", AI_BUSY_MESSAGE)` giúp giao diện không sập `500` dù hết quota LLM.
   - **Tầng OCR Worker:** Đã tách bất đồng bộ (`202 Accepted` + polling `GET /api/v1/ocr-jobs/{job_id}`); cấu hình worker chạy tuần tự hoặc tối đa `1–2` job song song để không OOM trên VPS nhỏ.
   - **Tầng Database:** Giữ connection pool gọn (`pool_size=5, max_overflow=5`); M3 đã dời write transaction ra ngoài lời gọi LLM để không giữ khóa DB khi chờ API ngoài.
5. **Quyền riêng tư & Dọn rác tự động:**
   - Ảnh đơn thuốc lưu trong volume nội bộ `private_storage:/app/storage`, xóa EXIF GPS trước khi lưu, không có URL public.
   - Background job dọn các `ocr_jobs` và tệp ảnh của phiên Guest đã quá TTL `24h`; vô hiệu hóa ngay AI/OCR khi người dùng rút consent (`UserConsent.revoked_at`).

---

## 5. Hạng mục cần cập nhật vào `compose.yaml` & `.env.example`

1. **Bổ sung biến thiếu vào `backend` trong [`compose.yaml`](../compose.yaml):** Truyền thêm `CORS_ORIGINS`, `GEMINI_API_KEY_FALL_BACK`, `GROQ_API_KEY` (hoặc `FALLBACK_LLM_API_KEY` + `FALLBACK_LLM_BASE_URL`), `TURNSTILE_SECRET_KEY`, và các biến quota/rate-limit; gỡ biến cũ `KAGGLE_MEDGEMMA_NGROK_URL`.
2. **Đồng bộ `backend-init`:** Đảm bảo command khởi tạo chạy đủ `alembic upgrade head`, seed danh mục thuốc/DDI M2 và `python -m data_seed.seed_m3_fixture` (idempotent khi restart container).
3. **Bổ sung service `ollama` (profile `live-ai`):** Để chế độ Docker Compose chạy được embedding `nomic-embed-text-v2-moe` hoàn toàn khép kín bằng 1 lệnh khi bật chế độ live.
4. **Cập nhật [`.env.example`](../.env.example):** Đồng bộ đầy đủ các biến mới để môi trường mới chỉ cần `cp .env.example .env`.

---

## 6. Quy trình chạy tái lập, Backup & Checklist nghiệm thu

### A. Chạy tái lập 1 lệnh trên môi trường sạch
```bash
cp .env.example .env   # Điền POSTGRES_PASSWORD, SECRET_KEY và các API key cần thiết
docker compose -f compose.yaml --profile worker up -d --build
curl -sf http://127.0.0.1:8000/ready
```
- Kỳ vọng `/ready` trả HTTP `200` với trạng thái database & `pgvector` sẵn sàng; kiểm tra `docker compose -f compose.yaml logs backend-init` thấy migration và seed hoàn tất không lỗi.

### B. Backup & Restore nhanh PostgreSQL
```bash
# Backup trước khi nâng cấp hoặc trước giờ demo
docker compose -f compose.yaml exec -T db \
  pg_dump -U vitap -d vitap --clean --if-exists > backup_vitap_$(date +%F).sql

# Restore lại trạng thái sạch
docker compose -f compose.yaml exec -T db \
  psql -U vitap -d vitap < backup_vitap_YYYY-MM-DD.sql
```

### C. Checklist nghiệm thu trước khi mở link demo
- [ ] Không có `.env` thật hay API key bị commit trong lịch sử git (`git status` sạch).
- [ ] `CORS_ORIGINS` khớp đúng domain HTTPS của Frontend (Vercel), không để `*`.
- [ ] Cloudflare Turnstile chặn thành công request đăng ký / tạo Guest thiếu token hợp lệ.
- [ ] Spam liên tiếp vào `/api/v1/auth/*`, `POST /api/v1/prescriptions/ocr` và `/api/v1/ai/chat/...` trả đúng `429` kèm `Retry-After`.
- [ ] Vượt quota ngày trả thông báo giới hạn thân thiện, không làm sập API (`500`).
- [ ] Khi tạm ngắt key Gemini chính, M3 tự fallback sang Key 2 / Groq hoặc trả `AI_BUSY_MESSAGE` (HTTP `200`).
- [ ] Ảnh đơn thuốc lưu trong `private_storage`, không có đường dẫn HTTP tĩnh public; job Guest hết hạn TTL `24h` được dọn sạch.
- [ ] Chạy thông suốt kịch bản End-to-End (Guest OCR → Tra cứu/DDI → Đăng ký → Profile/Journal/Dashboard → Chat AI M3 có trích dẫn `[n]` & cảnh báo cấp cứu `115`).
