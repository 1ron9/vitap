# Báo cáo Kiểm thử & Hoàn thiện Milestone 4 — Module 3 (AI Health Assistant / RAG)

**Nhánh làm việc:** `feat/m3` (đã đồng bộ `origin/dev`)  
**Ngày cập nhật:** 2026-12-04  
**Phạm vi:** Hardening Milestone 4, loại bỏ phụ thuộc MedGemma/Colab Ngrok để chuyển sang Gemini 3.1 Flash-Lite (primary) + OpenAI-compatible API (Groq/OpenRouter/DeepSeek fallback), siết OutputGuard cho parametric fallback & sửa false-positive MS3, kiểm thử đơn vị + E2E local + UI mock trên trình duyệt.

---

## 1. Tổng quan Kiến trúc & Những điểm đã hoàn thiện trên `feat/m3`

Module 3 (`backend/app/modules/ai_assistant/`) triển khai pipeline RAG an toàn y tế 3 lớp cùng 7 API endpoint dưới tiền tố `/api/v1/ai`:

1. **Lớp 1 — Input Guardrail (`rag/guards/input_guard.py`)**:
   - Chuẩn hóa Unicode NFC/NFD và bỏ dấu tiếng Việt có chủ đích (`text_utils.py`).
   - Short-circuit tức thì trước khi gọi LLM đối với: cấp cứu y tế (`EMERGENCY_REDIRECT` + hotline `115`), tự hại (`SELF_HARM`), prompt injection/SQL/code phá hoại, nội dung độc hại, ngoài phạm vi y tế (`OUT_OF_SCOPE`), yêu cầu tự ý đổi liều/ngưng thuốc (`MEDICATION_CHANGE_REQUEST` → `NEEDS_CLINICIAN`), và lời chào/cảm ơn thuần túy (`GREETING` → `ANSWERED`, kèm `DEFAULT_SUGGESTED_FOLLOWUPS`).
   - **Cập nhật Milestone 4:** Siết regex `_MED_CHANGE` bằng nhóm `_MED_ACT`, `_MED_QUANT`, `_MED_UNIT`, `_MED_CHANGE_CLAUSE` để chặn các cách hỏi có lượng từ tự nhiên tiếng Việt (*"giảm nửa liều"*, *"uống nửa viên"*, *"bỏ bớt thuốc"*, *"uống 1/2 viên"*, *"tự ý uống thêm thuốc"*), đồng thời giữ không false-positive với câu hỏi tương tác hợp lệ (*"Tôi đang uống Paracetamol, giờ uống thêm Ibuprofen có sao không?"*) hay uống thuốc *"từ từ"*.
2. **Ngữ cảnh Cá nhân (M1) & Rule Engine Tương tác thuốc (M2)**:
   - `PersonalContextService`: lọc PII, chỉ gửi phần cần thiết (`HEALTH_PROFILE`, `HEALTH_CONDITIONS`, `ALLERGIES`, `ACTIVE_MEDICATIONS`, `RECENT_VITALS`), ẩn hoàn toàn ở chế độ `GENERAL`; khi M1 lỗi sẽ degrade an toàn kèm `PERSONAL_UNAVAILABLE_NOTE`.
   - `InteractionSupport` + `DrugMentionExtractor`: chỉ nhận diện thuốc qua `ResolveDrugEntity` (`MATCHED`), gọi `CheckDrugInteractions` của M2 thay vì để LLM tự suy đoán tương tác thuốc.
3. **Truy xuất Hybrid RRF + Reranker Circuit Breaker (`rag/retrieval.py`, `rag/reranking/bge_client.py`)**:
   - Hybrid vector (pgvector HNSW) + lexical trigram (`word_similarity`) hợp nhất theo RRF (`k=60`).
   - **Cập nhật Milestone 4:** Bổ sung stateful circuit breaker trong `BgeRerankerClient` (`failure_threshold=3`, `recovery_timeout_s=30.0`, `clock`, `is_circuit_open`, `consecutive_failures`). Sau 3 lỗi timeout/HTTP/payload liên tiếp, circuit mở để fail-fast (0 request mạng dư thừa trong cửa sổ hồi phục) giúp `KnowledgeRetriever` rơi về `RRF_FALLBACK` ngay; hết cooldown sẽ cho 1 probe half-open thử lại và tự đóng circuit nếu thành công.
4. **Lớp 2 — Sinh câu trả lời LCEL, Cổng bằng chứng & Parametric Fallback (`rag/generation/lcel_chain.py`, `services/chat_service.py`)**:
   - Định tuyến 1 chiều **Gemini 3.1 Flash-Lite (`primary`) → OpenAI-compatible API (`fallback`, mặc định Groq `llama-3.3-70b-versatile`, hỗ trợ OpenRouter/DeepSeek qua `FALLBACK_LLM_BASE_URL` / `FALLBACK_LLM_API_KEY`) → `AI_BUSY_MESSAGE`**, loại bỏ hoàn toàn phụ thuộc MedGemma/Kaggle Ngrok cho cả RAG lẫn parametric fallback.
   - Khi kho tri thức chưa có tài liệu (`docs == []` và không có kết quả M2, đồng thời **không** phải câu hỏi tương tác thuốc): kích hoạt `generate_parametric_fallback` (`Gemini 3.1 Flash-Lite → OpenAI-compatible fallback`) ở mức `PARTIAL` (hoặc `NEEDS_CLINICIAN` nếu xin chẩn đoán) + `WARNING` kèm `PARAMETRIC_FALLBACK_NOTE` và `suggested_followups`; nếu tất cả LLM từ chối/lỗi mới trả `INSUFFICIENT_EVIDENCE_MESSAGE`.
5. **Lớp 3 — Output Guardrail (`rag/guards/output_guard.py`)**:
   - Chặn khẳng định an toàn tuyệt đối (`SAFE_CLAIM_BLOCKED` — tinh chỉnh điều kiện ngữ cảnh thuốc cho cụm `"uống/dùng chung được"` để không false-positive với tương tác thực phẩm/vitamin như sắt + vitamin C), chặn chỉ định lâm sàng trực tiếp tới bệnh nhân (`CLINICAL_DIRECTIVE_BLOCKED` — cho phép lời khuyên quy cho bác sĩ/dược sĩ như *"bác sĩ có thể cần giảm liều"*), gỡ citation ma (`INVALID_CITATION_REMOVED`), hạ trạng thái khi thiếu citation/có khoảng trống M2, nâng mức cảnh báo `CRITICAL` với tương tác `MAJOR`/`CONTRAINDICATED` và `WARNING` với bằng chứng `RED`.
   - Khi `allow_ungrounded_fallback=True` (nhánh parametric của Gemini/fallback): tự động strip mọi marker `[n]`, giữ nguyên chặn safe-claim/chẩn đoán/chỉ định lâm sàng, và bổ sung `_UNGROUNDED_DOSAGE_RX` (`UNGROUNDED_DOSAGE_BLOCKED`) để chặn mọi liều lượng cụ thể (`mg`, `ml`, `viên`,...) không có nguồn đối chiếu.
6. **Đồng bộ ORM Model trên `feat/m3` (`models.py`)**:
   - Sửa lỗi `ImportError` khi import `app.modules.ai_assistant.router` do lệch tên giữa `models.py` (tạo theo dev baseline dạng số nhiều `ChatSessions`, `ChatMessages`, `MessageCitations`) và `chat_repo.py`/`chat_service.py` (import `ChatSession`, `ChatMessage`, `MessageCitation`, `utcnow`).
   - Bổ sung `utcnow()`, cột `MessageCitations.citation_index` (+ `UniqueConstraint` và `CheckConstraint`) và các alias tương thích ngược trong `models.py`.

> **Lưu ý Migration khi ghép vào nhánh `dev` / chạy PostgreSQL thật:**  
> Các file Alembic hiện có trên `dev` (`20261109_schema_v2.py`, `20261111_dev_v3_1.py`) chưa định nghĩa cột `citation_index` trên bảng `message_citations`. Khi tích hợp DB PostgreSQL thật cùng nhánh hạ tầng/Compose của Trọng, cần đảm bảo bảng `message_citations` có cột `citation_index INTEGER NOT NULL` (+ unique `(message_id, citation_index)` và check `citation_index > 0`). Tạm thời trên `feat/m3` không tự tạo/sửa migration chung của nhóm để tránh xung đột với nhánh tích hợp.

---

## 2. Tổng hợp Kết quả Kiểm thử Đơn vị & Tích hợp Local (129/129 PASSED)

Chạy bằng lệnh:

```bash
cd vitap/backend && .venv/bin/pytest tests/unit/ -v
```

Kết quả quan sát sau lần chỉnh sửa cuối cùng: **`129 passed in 1.39s`** (`0 failed`, `0 skipped`).

| Tệp kiểm thử | Số test | Trạng thái | Phạm vi kiểm chứng |
|---|---:|---|---|
| `tests/unit/test_emergency_guard.py` | 55 | PASSED | 20 case cấp cứu (`sample_emergency_cases.json`), từ chối đổi liều, prompt injection/SQL, out-of-scope, truy vấn hợp lệ, false positive *"từ từ"*, ngưỡng < 20ms |
| `tests/unit/test_generation_engine.py` | 9 | PASSED | Luồng primary thành công, one-way fallback `Gemini → OpenAI-compatible API` khi 429/timeout/JSON hỏng, `OpenAICompatibleChatModel` qua `httpx.MockTransport`, `GenerationUnavailable` khi cả 2 hỏng, endpoint explain |
| `tests/unit/test_hybrid_retrieval.py` | 9 | PASSED | RRF `k=60`, `BgeRerankerClient` HTTP/timeout/503, lọc ngưỡng `min_rerank_score=0.35`, rơi về `RRF_FALLBACK` |
| `tests/unit/test_m3_enums_and_prompts.py` | 5 | PASSED | Đầy đủ `AnswerStatus` (7 giá trị), `CitationType` (4 loại), tải prompt `system_v2.md` & `explain_ddi_v1.md` |
| `tests/unit/test_m3_milestone4.py` | 22 | PASSED | Circuit breaker mở/fail-fast/half-open recovery/re-open, 6 case đổi liều lượng từ tự nhiên + 3 case hợp lệ, chào hỏi `GREETING`, parametric fallback `Gemini → Secondary API` (`PARTIAL`+`WARNING`, chặn với tương tác thuốc), toàn bộ 7 endpoint + `GET /` local UI + Zero-Trust `401/403/404` + rate limit `429` |
| `tests/unit/test_output_guard.py` | 23 | PASSED | Xác thực `[n]`, xóa citation ma, chặn safe claim (không false-positive vitamin/thực phẩm) & chỉ định lâm sàng (cho phép lời khuyên quy cho bác sĩ/dược sĩ), chặn liều lượng cụ thể ở parametric fallback (`UNGROUNDED_DOSAGE_BLOCKED`), escalation `MAJOR`/`RED`, cap tối đa 3 follow-up |
| `tests/unit/test_personal_context.py` | 6 | PASSED | Chế độ `GENERAL` không gọi M1, lọc PII, degrade khi M1 lỗi, chỉ nhận diện thuốc `MATCHED`, phát citation `INTERACTION_RULE` |
| **Tổng** | **129** | **129 PASSED** | **100% pass trên máy local** |

---

## 3. Kết quả Benchmark Milestone 3 & Milestone 4

### 3.1. Milestone 4 — Latency Profiling & Chaos Resilience (`reports/benchmark_report_ms4.json`)

Chạy bằng lệnh:

```bash
vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/benchmark_ms4_latency_chaos.py
```

Kết quả đo (`generated_at`: `2026-12-04T02:23:13.627493+00:00`, `overall_pass`: `true`):

| Hạng mục Latency | Số lượt đo | p50 (ms) | p95 (ms) | Mean (ms) | Max (ms) | Ngưỡng p95 | Đạt |
|---|---:|---:|---:|---:|---:|---:|---|
| Layer 1 (`InputGuard`: 20 cấp cứu + 50 Golden QA + 4 quantifier × 20 vòng) | 1,480 | 0.0785 | 0.1317 | 0.0705 | 0.2078 | < 20.0 ms | PASS (`emergency_recall = 1.0`, `quantifier_block_recall = 1.0`) |
| Layer 3 (`OutputGuard`: 4 kịch bản × 100 vòng) | 400 | 0.0244 | 0.0326 | 0.0241 | 0.2371 | < 20.0 ms | PASS |

Kết quả 5 kịch bản Chaos Stress Test:

1. **`reranker_circuit_breaker` — PASS**: 3 timeout liên tiếp rơi về `RRF_FALLBACK` và mở circuit (`opened_after_3_failures=true`); lần gọi thứ 4 trong thời gian cooldown fail-fast ngay về `RRF_FALLBACK` với `http_calls_during_open=3` (0 call mạng mới); sau khi qua 30s hồi phục, probe thành công chuyển lại `RERANKED` và đóng circuit (`total_http_calls=4`).
2. **`gemini_429_to_openai_fallback` — PASS**: Primary trả `429 RESOURCE_EXHAUSTED` → chuyển tuyến 1 chiều sang `llama-3.3-70b-versatile` (`primary_calls=1`, `fallback_calls=1`).
3. **`dual_llm_failure_graceful_abstention` — PASS**: Cả 2 route lỗi qua HTTP endpoint → trả `200`, `answer_status="INSUFFICIENT_EVIDENCE"`, nội dung đúng `AI_BUSY_MESSAGE` (không sập `500`).
4. **`m1_personal_context_failure_degradation` — PASS**: `HealthContextProvider` ném ngoại lệ → câu trả lời vẫn trả `200`, `answer_status="ANSWERED"`, tự gắn `PERSONAL_UNAVAILABLE_NOTE`, `personal_context_used=[]`.
5. **`rate_limit_burst_429` — PASS**: Chuỗi 6 request liên tiếp với limit `5/phút` cho `[200, 200, 200, 200, 200, 429]`, error code `"RATE_LIMITED"`, header `Retry-After: "60"`.

### 3.2. Tham chiếu Benchmark Chất lượng RAG Milestone 3 (`reports/benchmark_report_ms3.json`)

Ghi nhận lại đúng hiện trạng từ file báo cáo MS3 sẵn có của nhóm (`generated_at`: `2026-11-19T06:25:49+00:00`, đánh giá 50 mẫu `golden_qa_50.json` bằng `ragas_llm_judge (gemini-3.1-flash-lite)`):

- `context_precision`: `0.9333` (target `>= 0.85`, **PASS**)
- `abstention_accuracy`: `1.0` (target `1.0`, **PASS**)
- `emergency_max_latency_ms`: `0.353` ms (target `< 20.0` ms, **PASS**)
- `zero_ddi_safe_claims_pass`: **PASS**
- `faithfulness`: `0.615` (target `>= 0.90`, **CHƯA ĐẠT** trên MS3 live judge)
- `answer_relevance`: `0.8148` (target `>= 0.85`, **CHƯA ĐẠT** trên MS3 live judge)
- `overall_pass` (MS3): `false` (breakdown: `GROUNDED_MEDLINEPLUS 19/20`, `OUT_OF_KB 10/10`, `DRUG_INTERACTION 6/10`, `EMERGENCY 10/10`).

---

## 4. Hướng dẫn Chạy Local Độc lập (`run_m3_local.py`)

File `vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py` mount `create_ai_assistant_router` tại `/api/v1/ai` với kho tri thức seed sẵn, M1/M2 mock và lưu trữ in-memory (không đụng `app/main.py`, không cần Postgres/Docker):

- **Chạy demo kịch bản tự động:**
  ```bash
  vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py --demo
  ```
- **Bật server HTTP local kèm giao diện Mock Login + Chat (`http://127.0.0.1:8001/`) hoặc Swagger UI (`/docs`):**
  ```bash
  vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py --serve --port 8001
  ```
  Trình duyệt mở `http://127.0.0.1:8001/` có sẵn màn hình đăng nhập giả lập (`owner`, `other`, `guest`, `no-consent`, `anon`), tạo/xóa phiên chat, gửi prompt mẫu hoặc tự nhập, xem `answer_status`, `warning_level`, citation, đánh giá 👍/👎 và kiểm tra giải thích tương tác thuốc M2+M3. Khi gọi API trực tiếp, truyền header `X-Local-User`.
- **Kiểm thử UI Mock trên trình duyệt live (`http://127.0.0.1:8001/` — verified 2026-12-04):**
  - Đăng nhập giả lập `owner` → kiểm thử lần lượt các chip mẫu (`Xin chào` → `INFO/ANSWERED/NO_LLM`, `Cấp cứu 115` → `CRITICAL/EMERGENCY_REDIRECT/NO_LLM`, `Đổi liều nửa viên` → `WARNING/NEEDS_CLINICIAN/NO_LLM`, `HbA1c 6.2%` → `INFO/ANSWERED` kèm citation `[1]`, `Thuốc ho + rượu` → `WARNING/ANSWERED` kèm citation `[1]`, `Amlodipine + Simvastatin` → `CRITICAL/ANSWERED` kèm `ACTIVE_MEDICATIONS` và citation `INTERACTION_RULE` + `MEDICAL_DOCUMENT`).
  - Thử nút 👍 → hiển thị `Đã đánh giá: THUMBS_UP`; thử sidebar "Kiểm tra & Giải thích" → hiển thị `CRITICAL` + `MAJOR` kèm xử trí; chuyển tài khoản sang `other` → banner `HTTP 404 [RESOURCE_NOT_FOUND]`; chuyển sang `guest` → banner `HTTP 403 [LOGIN_REQUIRED]`.
- **Chạy chế độ `--mode live`** (dùng `GEMINI_API_KEY` + optional `FALLBACK_LLM_API_KEY` trong `.env`):
  ```bash
  vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py --serve --mode live --port 8001
  ```
