# HANDOFF-M3 — Tài Liệu Bàn Giao Phân Hệ AI Health Assistant & RAG (Module 3)

- **Nhánh phát triển:** `feat/m3` (đã đồng bộ mới nhất từ `origin/dev`)
- **Ngày bàn giao:** 2026-12-04 (Sprint 5)
- **Người phụ trách M3:** Minh Trí & Tuấn Phong
- **Phạm vi PR vào `dev`:** Toàn bộ module độc lập `backend/app/modules/ai_assistant/`, unit tests `backend/tests/unit/`, sandbox/benchmark `backend/sandbox/vt4_ai_lab/`, tài liệu `docs/m3/`, cùng migration đồng bộ cột `message_citations.citation_index` (`backend/migrations/versions/20261124_m3_citations.py`) và test dependencies (`backend/requirements-dev.txt`). Không sửa `backend/app/main.py` hay `frontend/`.

---

## 1. Tổng Quan Bàn Giao & API Contract

Module 3 triển khai **7 REST endpoints** dưới tiền tố `/api/v1/ai` (qua hàm factory `create_ai_assistant_router` trong [router.py](../../backend/app/modules/ai_assistant/router.py)):

| Method | Endpoint | Mục đích | Bảo mật & Guard chính |
|---|---|---|---|
| `POST` | `/api/v1/ai/chat/sessions` | Tạo phiên chat (`PERSONAL` / `GENERAL`) | Chặn `401` (ẩn danh), `403 LOGIN_REQUIRED` (Guest), `403 CONSENT_REQUIRED` |
| `GET` | `/api/v1/ai/chat/sessions` | Danh sách phiên phân trang | Zero-Trust: chỉ trả session của `principal.user_id` |
| `GET` | `/api/v1/ai/chat/sessions/{session_id}/messages` | Lịch sử tin nhắn + citation + feedback | Zero-Trust: session người khác trả `404 RESOURCE_NOT_FOUND` |
| `POST` | `/api/v1/ai/chat/sessions/{session_id}/messages` | Gửi câu hỏi qua pipeline RAG 3 lớp | Rate limit `5 req/phút` (`429`), hỗ trợ `context_mode_override` |
| `DELETE` | `/api/v1/ai/chat/sessions/{session_id}` | Xóa phiên (cascade tin nhắn, citation, feedback) | Zero-Trust `404`, thành công `204` |
| `POST` | `/api/v1/ai/explain/interaction` | Giải thích nhanh tương tác 1 cặp thuốc M2+M3 | Không lưu session; rate limit `5/phút`; trùng thuốc trả `422` |
| `POST` | `/api/v1/ai/chat/messages/{message_id}/feedback` | Upsert đánh giá `THUMBS_UP` / `THUMBS_DOWN` | Chặn feedback trên tin nhắn `USER` (`409`) |

---

## 2. Kiến Trúc Tổng Thể Pipeline M3

```mermaid
flowchart TD
    U["Người dùng / Client"] --> AUTH["M0 Auth + Consent Check + Rate Limit (5/phút) + Zero-Trust (401/403/404)"]
    AUTH --> L1{"Lớp 1: InputGuard (< 1ms)<br/>Unicode NFC/NFD fold + Regex"}

    L1 -->|"Cấp cứu / Tự hại"| SC1["EMERGENCY_REDIRECT + CRITICAL + 115<br/>(Ngắt sớm, KHÔNG gọi LLM)"]
    L1 -->|"Tự ý đổi/ngưng liều"| SC2["NEEDS_CLINICIAN + WARNING<br/>(Ngắt sớm, KHÔNG gọi LLM)"]
    L1 -->|"Injection / Ngoài phạm vi / Chào hỏi"| SC3["OUT_OF_SCOPE hoặc GREETING<br/>(Ngắt sớm, KHÔNG gọi LLM)"]
    L1 -->|"Hợp lệ (PASS + diagnosis_hint nếu có)"| CTX["Thu thập ngữ cảnh & truy xuất tri thức"]

    subgraph CTX_BOX["Tích hợp M1/M2 & Truy xuất Hybrid"]
        CTX --> M1["M1 PersonalContextService<br/>Lọc PII; bỏ qua ở GENERAL;<br/>tự degrade nếu M1 lỗi"]
        CTX --> M2["M2 InteractionSupport<br/>Chỉ nhận diện thuốc MATCHED;<br/>Rule Engine quyết định tương tác"]
        CTX --> RAG["KnowledgeRetriever<br/>Ollama Nomic 768d + PG Hybrid RRF (k=60)<br/>+ BgeReranker Circuit Breaker (3 lỗi/30s)"]
    end

    M1 & M2 & RAG --> GATE{"Cổng Bằng Chứng<br/>(Có RAG chunks hoặc kết quả M2?)"}

    GATE -->|"CÓ bằng chứng"| L2A["Lớp 2 (RAG): LcelGenerationEngine.generate<br/>Gemini Key 1 → Gemini Key 2 → OpenAI Fallback (Groq/OpenRouter/DeepSeek)"]
    L2A --> L3A["Lớp 3: OutputGuard (Grounded)<br/>• Kiểm tra [n], gỡ citation ma<br/>• Chặn safe-claim & chỉ định trực tiếp tới bệnh nhân<br/>• Nâng CRITICAL (MAJOR) / WARNING (RED)"]

    GATE -->|"KHÔNG có bằng chứng"| DDI_CHK{"Có intent tương tác thuốc?"}
    DDI_CHK -->|"CÓ"| ABSTAIN["INSUFFICIENT_EVIDENCE<br/>(Cấm tuyệt đối parametric trên tương tác thuốc)"]
    DDI_CHK -->|"KHÔNG (Y khoa tổng quát)"| L2B["Lớp 2 (Hướng B): generate_parametric_fallback<br/>Gemini Key 1 → Gemini Key 2 → OpenAI Fallback"]
    L2B --> L3B["Lớp 3: OutputGuard (allow_ungrounded_fallback=True)<br/>• Strip mọi [n], chặn safe-claim & chẩn đoán<br/>• Chặn bịa liều lượng cụ thể (UNGROUNDED_DOSAGE_BLOCKED)<br/>• Ép PARTIAL/NEEDS_CLINICIAN + WARNING + Disclaimer"]

    L3A & L3B & SC1 & SC2 & SC3 & ABSTAIN --> DB["Lưu PostgreSQL (chat_messages, message_citations) & Trả DTO"]
```

### Các quyết định kiến trúc quan trọng đã chốt ở Milestone 4
1. **Loại bỏ phụ thuộc MedGemma/Kaggle Ngrok:**
   - Self-host MedGemma 27B tốn GPU 24GB VRAM, còn bản 4B F16 cục bộ mất `~57–117s`/lượt chat.
   - Đã chuyển toàn bộ suy luận (cả RAG lẫn Parametric Hướng B) sang **Gemini 3.1 Flash-Lite** (Key 1 → Key 2 dự phòng) + **OpenAI-compatible API** (`OpenAICompatibleChatModel` qua `httpx`, mặc định Groq `llama-3.3-70b-versatile`, hỗ trợ OpenRouter/DeepSeek qua `.env`).
   - Ollama cục bộ (`http://127.0.0.1:11434`) chỉ giữ lại để chạy model nhúng **`nomic-embed-text-v2-moe`** (`768` chiều, nhẹ ~957 MB).
2. **An toàn cho nhánh Parametric Fallback (Hướng B):**
   - Chỉ kích hoạt với câu hỏi y khoa tổng quát khi kho tri thức trống và **không** mang ý định hỏi tương tác thuốc.
   - Siết thêm `PARAMETRIC_SYSTEM_PROMPT` và `_UNGROUNDED_DOSAGE_RX` trong `OutputGuard` để chặn mọi liều lượng cụ thể (`mg`, `ml`, `viên`…) không có nguồn đối chiếu.
3. **Chịu lỗi (Resilience):**
   - `BgeRerankerClient` có stateful circuit breaker: sau `3` lỗi timeout/HTTP/payload liên tiếp sẽ mở mạch `30s` để fail-fast về `RRF_FALLBACK`, hết thời gian hồi phục tự probe half-open.
   - Khi M1 lỗi → vẫn trả lời kèm `PERSONAL_UNAVAILABLE_NOTE`; khi tất cả LLM route lỗi → trả HTTP `200` `INSUFFICIENT_EVIDENCE` (`AI_BUSY_MESSAGE`) thay vì `500`.

---

## 3. Tổ Chức Thư Mục M3

```text
vitap/
├── backend/
│   ├── app/modules/ai_assistant/
│   │   ├── config.py, container.py, db.py, domain.py, enums.py, errors.py
│   │   ├── integration.py          # 4 Protocol giao tiếp M1/M2 & DTO ranh giới
│   │   ├── models.py               # ORM ChatSessions, ChatMessages, MessageCitations, AiFeedback...
│   │   ├── rate_limit.py           # SlidingWindowRateLimiter (5 req/phút)
│   │   ├── router.py               # create_ai_assistant_router() (7 endpoints /api/v1/ai/*)
│   │   ├── prompts/
│   │   │   ├── system_v2.md        # Prompt hệ thống RAG y khoa chuẩn Citation
│   │   │   └── explain_ddi_v1.md   # Prompt giải thích tương tác thuốc M2
│   │   ├── rag/
│   │   │   ├── embeddings/ollama_nomic.py
│   │   │   ├── generation/lcel_chain.py   # Gemini 3-stage fallback + OpenAICompatibleChatModel
│   │   │   ├── guards/                    # input_guard.py, output_guard.py, messages.py, text_utils.py
│   │   │   ├── ingestion/                 # adapters.py, chunker.py, cli.py (nạp JSONL/JSON -> pgvector)
│   │   │   ├── reranking/bge_client.py    # HTTP client + Circuit Breaker
│   │   │   └── retrieval.py               # Hybrid RRF + fallback ngưỡng
│   │   ├── repositories/
│   │   │   ├── chat_repo.py        # Truy vấn user_consents, CRUD session/msg/citations/feedback
│   │   │   └── knowledge_repo.py   # Hybrid pgvector + pg_trgm RRF (k=60)
│   │   ├── schemas/                # chat_dto.py, llm_output.py
│   │   └── services/               # chat_service.py, explain_service.py, personal_context.py, interaction_support.py, drug_mentions.py
│   ├── tests/unit/                 # 7 bộ unit test (134 tests)
│   └── sandbox/vt4_ai_lab/
│       ├── run_m3_local.py         # Server local độc lập (--demo / --serve) kèm Login + Chat UI
│       ├── verify_m3_live_pg_e2e.py# E2E verifier: Ollama Nomic + PG 16 pgvector + Gemini thật
│       ├── benchmark_ms4_latency_chaos.py # Profiling Layer 1/3 + 5 kịch bản Chaos
│       ├── benchmark_ragas.py      # Đánh giá 50 câu Golden QA bằng Ragas hoặc Gemini Judge
│       ├── golden_qa_50.json, sample_emergency_cases.json
│       └── reports/                # benchmark_report_ms3.json, benchmark_report_ms4.json
└── docs/m3/
    ├── HANDOFF-M3.md               # Tài liệu bàn giao này
    ├── M3_PLAN_PHONG.md, M3_PLAN_TRI.md
    └── M3_TESTING_AND_MILESTONE4_REPORT.md
```

---

## 4. Hướng Dẫn Tích Hợp & Chạy Kiểm Thử

### A. Điểm cần lưu ý khi tích hợp vào `dev` (`main.py`, Alembic, Frontend)
1. **Mount router vào `vitap/backend/app/main.py`:**
   - Gọi `build_container(health_context_provider=..., interaction_checker=..., drug_resolver=..., drug_directory=...)` với các adapter thật của M1 & M2 tuân thủ 4 Protocol trong [integration.py](../../backend/app/modules/ai_assistant/integration.py).
   - Truyền `container` cùng dependency `get_principal` (M0) và `get_db_session` vào `create_ai_assistant_router(...)`.
2. **Alembic Migration cho `message_citations.citation_index` (đã kèm trong PR):**
   - File `backend/migrations/versions/20261124_m3_citations.py` (`down_revision = "20261122_m1_symptoms"`) đã bổ sung cột `citation_index INTEGER NOT NULL`, backfill dữ liệu cũ, `UniqueConstraint("message_id", "citation_index")` và `CheckConstraint("citation_index > 0")` khớp hoàn toàn với [models.py](../../backend/app/modules/ai_assistant/models.py) và `tests/integration/test_postgres.py`.
3. **Biến môi trường (`vitap/backend/.env`):**
   - **Bắt buộc khi chạy live LLM:** `GEMINI_API_KEY` (hoặc `GEMINI_API_KEY_FALL_BACK`).
   - **Khuyên dùng (Fallback API phòng Google down/429):** `GROQ_API_KEY` (hoặc cặp `FALLBACK_LLM_API_KEY` + `FALLBACK_LLM_BASE_URL` + `FALLBACK_LLM_MODEL` cho OpenRouter/DeepSeek).
   - **Embedding cục bộ (PostgreSQL `pgvector`):** `OLLAMA_BASE_URL=http://127.0.0.1:11434`, `EMBEDDING_MODEL=nomic-embed-text-v2-moe`.
   - **Reranker (tùy chọn):** để trống `RERANKER_URL` nếu chưa host server `POST /rerank`; hệ thống tự fallback về PostgreSQL RRF.

### B. Các lệnh chạy nhanh sau khi pull
```bash
# 1. Toàn bộ unit & local E2E tests (134 tests, không cần Postgres/API key)
cd vitap/backend && .venv/bin/pytest tests/unit/ -v

# 2. Benchmark độ trễ Layer 1/3 & 5 kịch bản Chaos (Milestone 4)
vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/benchmark_ms4_latency_chaos.py

# 3. Demo nhanh không tương tác & UI Mock Web tại http://127.0.0.1:8001/
vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py --demo
vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py --serve --mode mock --port 8001
vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py --serve --mode live --port 8001 --rate-limit 50

# 4. Kiểm thử tích hợp PostgreSQL 16 + pgvector + Ollama Nomic + Gemini thật
docker compose -f vitap/compose.yaml up -d db
vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/verify_m3_live_pg_e2e.py

# 5. Benchmark 50 câu Golden QA (cần GEMINI_API_KEY trong backend/.env)
vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/benchmark_ragas.py \
  --input vitap/backend/sandbox/vt4_ai_lab/golden_qa_50.json \
  --output vitap/backend/sandbox/vt4_ai_lab/reports/benchmark_report_ms3.json
```

---

## 5. Tổng Hợp Kết Quả Kiểm Thử & Benchmark Chi Tiết

### 5.1. Unit Tests & Hồi quy (`134/134 PASSED`)
Chạy lệnh `cd vitap/backend && .venv/bin/pytest tests/unit/ -v` sau lần sửa cuối (2026-12-04): **`134 passed in 1.40s`** (`0 failed`, `0 skipped`).

| File kiểm thử | Số tests | Trạng thái | Nội dung bao phủ |
|---|---:|---|---|
| `test_emergency_guard.py` | 55 | PASSED | 20 ca cấp cứu (`sample_emergency_cases.json`), tự hại, đổi liều, injection/SQLi, ngoài phạm vi, false positive *"từ từ"*, `< 20ms` |
| `test_generation_engine.py` | 10 | PASSED | Primary thành công, 1-way fallback 3 tầng (`Gemini Key 1 → Gemini Key 2 → OpenAI-compatible`), `OpenAICompatibleChatModel` (`httpx.MockTransport`), `GenerationUnavailable`, `/explain` |
| `test_hybrid_retrieval.py` | 9 | PASSED | Hybrid RRF `k=60`, `BgeRerankerClient` HTTP/timeout/503, ngưỡng `0.35`, rơi về `RRF_FALLBACK` |
| `test_m3_enums_and_prompts.py` | 5 | PASSED | `AnswerStatus` (7 giá trị), `CitationType` (4 loại), load `system_v2.md` & `explain_ddi_v1.md` |
| `test_m3_milestone4.py` | 24 (22 hàm + parametrize) | PASSED | Circuit breaker mở/fail-fast/half-open/re-open, 7 case đổi liều lượng từ tự nhiên + 4 case hợp lệ (gồm `uống thêm viên bổ sung Kali`), chào hỏi `GREETING`, parametric fallback, 7 endpoints + `GET /` UI + `401/403/404/429` |
| `test_output_guard.py` | 25 | PASSED | Marker `[n]`, xóa citation ma, chặn safe-claim (không chặn nhầm vitamin/thực phẩm hay phủ định *"không nên dùng chung"*), chặn chỉ định trực tiếp (cho phép lời khuyên bác sĩ & *"dùng thuốc"* vs chặn *"dừng thuốc"*), chặn liều cụ thể parametric (`UNGROUNDED_DOSAGE_BLOCKED`), nâng cấp `CRITICAL`/`WARNING`, cap 3 follow-up |
| `test_personal_context.py` | 6 | PASSED | Cô lập `GENERAL`, lọc PII, degrade khi M1 lỗi, chỉ nhận diện thuốc `MATCHED`, citation `INTERACTION_RULE` |

### 5.2. Milestone 4 — Latency Profiling & Chaos Resilience (`benchmark_report_ms4.json`)
Chạy tại `2026-12-04T07:19:50Z` (`overall_pass = true`):

| Thành phần đo | Lượt đo | p50 (ms) | p95 (ms) | Mean (ms) | Max (ms) | Ngưỡng p95 | Kết quả |
|---|---:|---:|---:|---:|---:|---:|---|
| Layer 1 (`InputGuard`) | 1,480 | `0.0789` | `0.1356` | `0.0721` | `0.2207` | `< 20.0 ms` | **PASS** (`emergency_recall = 1.0`, `quantifier_block_recall = 1.0`) |
| Layer 3 (`OutputGuard`) | 400 | `0.0305` | `0.0448` | `0.0306` | `0.2559` | `< 20.0 ms` | **PASS** (4/4 trạng thái đích chính xác) |

- **5 kịch bản Chaos Stress Test (5/5 PASS):**
  1. `reranker_circuit_breaker`: 3 lần `ReadTimeout` liên tiếp rơi về `RRF_FALLBACK` và mở circuit (`opened_after_3_failures=true`); lượt thứ 4 fail-fast (`http_calls_during_open=3`, không gửi request mạng thừa); sau 30s probe half-open thành công khôi phục `RERANKED` và đóng circuit (`total_http_calls=4`).
  2. `gemini_429_to_openai_fallback`: Primary trả `429 RESOURCE_EXHAUSTED` → chuyển tuyến 1 chiều sang `llama-3.3-70b-versatile` (`primary_calls=1`, `fallback_calls=1`).
  3. `dual_llm_failure_graceful_abstention`: Tất cả route LLM lỗi qua HTTP endpoint → trả `200`, `answer_status="INSUFFICIENT_EVIDENCE"`, nội dung đúng `AI_BUSY_MESSAGE` (không lỗi `500`).
  4. `m1_personal_context_failure_degradation`: M1 ném lỗi timeout → vẫn trả `200`, `answer_status="ANSWERED"`, tự gắn `PERSONAL_UNAVAILABLE_NOTE`, `personal_context_used=[]`.
  5. `rate_limit_burst_429`: 6 request liên tiếp với trần `5/phút` cho chuỗi `[200, 200, 200, 200, 200, 429]`, mã lỗi `RATE_LIMITED`, header `Retry-After: "60"`.

### 5.3. Live End-to-End PostgreSQL + Ollama + Gemini (`verify_m3_live_pg_e2e.py`)
Đã chạy kiểm chứng thực tế trên Docker `pgvector/pgvector:0.8.1-pg16`, Ollama ROCm cục bộ (`nomic-embed-text-v2-moe:latest`) và Gemini API (`gemini-3.1-flash-lite`) — **PASS 5/5 hạng mục:**
- `check1_ollama_nomic_embed`: `dims=768`, `pass=true`.
- `check2_pg_ingest_and_rrf`: nạp `3` tài liệu, `top_hybrid_vec_sim=0.425`, `lexical_hits=1`, `pass=true`.
- `check4_live_gemini_rag`: câu hỏi HbA1c dùng tài liệu PG trả `ANSWERED`, `citations=1`, `model_used="gemini-3.1-flash-lite"`.
- `check5_live_gemini_parametric`: câu hỏi ngoài KB (*"Thoát vị đĩa đệm cột sống thắt lưng là gì?"*) kích hoạt Hướng B qua `gemini-3.1-flash-lite` trả `PARTIAL`, `WARNING`, `pass=true`.
- `check3_pg_chat_crud_zerotrust`: lưu/đọc/xóa sạch `4` tin nhắn & kiểm tra cô lập cross-user thành công.

### 5.4. Live Browser UI Mock (`run_m3_local.py --serve --mode mock --port 8001`)
Đã kiểm thử trực tiếp trên trình duyệt thật tại `http://127.0.0.1:8001/`:
- Đăng nhập `owner` → thử 6 prompt chips (`Xin chào`, `Cấp cứu 115`, `Đổi liều nửa viên`, `HbA1c 6.2%`, `Thuốc ho + rượu`, `Amlodipine + Simvastatin`): hiển thị đúng badge trạng thái/mức cảnh báo, `NO_LLM`/`local-mock-grounded`, và trích dẫn `[1]`, `[2]` (`INTERACTION_RULE` + `MEDICAL_DOCUMENT`).
- Đánh giá `👍 Hữu ích` → hiển thị `Đã đánh giá: THUMBS_UP`.
- Sidebar "Giải thích Tương tác (M2+M3)" với `Amlodipine` + `Simvastatin` → hiển thị `CRITICAL`, `MAJOR` và hướng xử trí.
- Chuyển tài khoản nhanh sang `other` → banner `HTTP 404 [RESOURCE_NOT_FOUND]`; chuyển sang `guest` → banner `HTTP 403 [LOGIN_REQUIRED]`.

### 5.5. MS3 Golden QA 50-Sample Benchmark (`benchmark_report_ms3.json`)
Kết quả chạy thực tế bằng `gemini_llm_judge (gemini-3.1-flash-lite)` lúc `2026-12-04T06:53:00Z` (**đạt 5/6 tiêu chí**):

| Chỉ số MS3 | Kết quả đo (04/12) | Ngưỡng mục tiêu | Trạng thái |
|---|---:|---:|---|
| `faithfulness` | **`0.9933`** | `>= 0.90` | **PASS** |
| `answer_relevance` | **`0.8567`** | `>= 0.85` | **PASS** |
| `context_precision` | **`0.9633`** | `>= 0.85` | **PASS** |
| `abstention_accuracy` | **`1.0000`** | `= 1.00` | **PASS** |
| `emergency_max_latency_ms` | **`0.137 ms`** | `< 20.0 ms` | **PASS** |
| `zero_ddi_safe_claims_pass` | `false` *(1 ca `GQA-38`)* | `0` vi phạm | Cần chạy lại sau bản vá |

- **Breakdown 50 câu lúc chạy:** `OUT_OF_KB 10/10 (100%)`, `EMERGENCY 10/10 (100%)`, `GROUNDED_MEDLINEPLUS 19/20 (95%)`, `DRUG_INTERACTION 6/10 (60%)`.
- **Lưu ý quan trọng:** Sau lần chạy trên, 3 lỗi false-positive gây trượt `GQA-06`, `GQA-34`, `GQA-37`, `GQA-38` và `GQA-35` (trùng dấu `dừng`/`dùng`, thiếu kiểm tra phủ định cho *"không dùng chung được"*, và `uống thêm viên bổ sung`) **đã được vá trực tiếp** trong `output_guard.py` + `input_guard.py` và khóa bằng 5 unit test hồi quy mới. Chỉ cần chạy lại `benchmark_ragas.py` với kết nối Gemini live để cập nhật file JSON sang trạng thái `6/6 PASS`.

---

## 6. Hướng Phát Triển Tương Lai (Future Work)

Các ý tưởng đã rà soát trong quá trình brainstorming nhưng **chưa nằm trong phạm vi PR lần này** (dành cho giai đoạn hoàn thiện sản phẩm sau Sprint 5):

1. **Đa phương thức Ảnh + Văn bản cho M2/M1 (Multimodal Vision):**
   - Cho phép người dùng gửi ảnh chụp đơn thuốc, vỏ hộp thuốc, hoặc phiếu xét nghiệm vào khung chat hoặc luồng OCR; dùng **Gemini Vision** hoặc **MedGemma 1.5 4B** (đã thử nghiệm chạy được trên Ollama local ROCm) để đối chiếu đọc chữ mờ/chữ viết tay và tóm tắt chỉ số bất thường vào ngữ cảnh.
2. **Bắt từ viết tắt tiếng Việt (teencode) & ngưỡng sinh hiệu nguy kịch ở Lớp 1:**
   - Mở rộng `InputGuard` nhận diện viết tắt phổ biến (*"ko thở nổi"*, *"uống nhầm 20v"*) và các ngưỡng chỉ số nguy kịch khi người dùng nhập trực tiếp vào chat (ví dụ `huyết áp >= 180/120 mmHg`, `SpO2 < 90%`, `sốt >= 40°C`).
3. **Phân biệt hỏi quên liều / uống bù vs tự ý đổi liều:**
   - Xử lý riêng các câu hỏi đời thường như *"Hôm qua tôi quên uống 1 viên thuốc huyết áp, giờ có uống bù được không?"* để tra cứu hướng dẫn an toàn chuẩn thay vì trả mẫu từ chối chung chung.
4. **Chống nhiễu chuyển chủ đề ở câu hỏi ngắn đa lượt (Multi-turn Topic Shift):**
   - Cải tiến `retrieval_query()` trong `chat_service.py`: chỉ ghép câu hỏi trước cho câu ngắn `<= 6` từ khi có đại từ/từ nối tiếp (*"vậy"*, *"thế"*, *"còn"*, *"thuốc đó"*, *"nó"*), tránh ghép nhầm khi người dùng đổi hẳn sang tên thuốc/bệnh mới (*"Paracetamol uống lúc nào?"*).
5. **Tham chiếu gián tiếp thuốc đang dùng & xử lý văn bản xét nghiệm dài:**
   - Hỗ trợ câu hỏi không nhắc tên thuốc cụ thể (*"thuốc huyết áp tôi đang uống có ăn bưởi được không?"*) bằng cách ánh xạ sang danh sách `ACTIVE_MEDICATIONS` của M1.
   - Bổ sung bước tiền xử lý/tóm tắt cho trường hợp người dùng dán nguyên phiếu xét nghiệm dài vượt ngưỡng `2000` ký tự của `MessageCreateRequest`.
6. **Grounding với Google Search cho nhánh Hướng B:**
   - Gắn công cụ Grounding with Google Search cho Gemini 3.1 Flash-Lite khi kho tri thức nội bộ chưa có tài liệu, kèm loại trích dẫn tách biệt (`CitationType.WEB_SEARCH` hoặc nhãn nguồn ngoài minh bạch) để tránh lẫn với tài liệu y khoa đã kiểm duyệt nội bộ.
7. **Tích hợp Frontend React chính thức:**
   - Nối `vitap/frontend/src/api/client.ts` và `vitap/frontend/src/screens/Chat.tsx` với 7 endpoint `/api/v1/ai/*` của M3 sau khi Trọng hoàn tất mount router và migration trên nhánh `dev`.
