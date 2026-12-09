"""Milestone 3 – Đánh giá Benchmark RAG & Guardrails thực tế bằng LLM + Judge (M3_PLAN_PHONG.md Task 3.2).

Mặc định kịch bản này gọi LLM thật (`gemini-3.1-flash-lite` -> OpenAI-compatible fallback) để sinh câu trả lời
qua `LcelGenerationEngine` + `OutputGuard`, sau đó chấm điểm bằng Ragas (nếu có) hoặc built-in Gemini LLM-as-a-Judge.
Tích hợp PolitenessBarrier (giới hạn RPM + backoff khi 429) và làm sạch NaN/Inf -> null trước khi xuất JSON chuẩn.

Chạy lệnh:
    vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/benchmark_ragas.py \
        --input vitap/backend/sandbox/vt4_ai_lab/golden_qa_50.json \
        --output vitap/backend/sandbox/vt4_ai_lab/reports/benchmark_report_ms3.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from dotenv import dotenv_values
from pydantic import BaseModel, Field, SecretStr

# Cho phép import trực tiếp từ thư mục gốc `backend/` hoặc repo root
_ROOT_CANDIDATES = [
    Path(__file__).resolve().parents[2],
    Path(__file__).resolve().parents[3],
]
for _cand in _ROOT_CANDIDATES:
    if (_cand / "app").is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

try:
    from app.shared.enums import AnswerStatus, CitationType, WarningLevel
except ImportError:
    from app.modules.ai_assistant.enums import AnswerStatus, CitationType, WarningLevel

from app.modules.ai_assistant.config import AiAssistantSettings  # noqa: E402
from app.modules.ai_assistant.domain import EvidenceItem, InteractionContext  # noqa: E402
from app.modules.ai_assistant.integration import InteractionReport, PairResult, ReportSummary  # noqa: E402
from app.modules.ai_assistant.rag.generation.lcel_chain import GenerationUnavailable, LcelGenerationEngine, build_default_engine  # noqa: E402
from app.modules.ai_assistant.rag.guards.input_guard import InputGuard  # noqa: E402
from app.modules.ai_assistant.rag.guards.messages import AI_BUSY_MESSAGE, INSUFFICIENT_EVIDENCE_MESSAGE  # noqa: E402
from app.modules.ai_assistant.rag.guards.output_guard import OutputGuard  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[2]


class PolitenessBarrier:
    """Bộ điều tiết tốc độ gọi API (thread-safe & async-safe) để tránh vượt hạn mức RPM của Gemini."""

    def __init__(self, min_interval_s: float) -> None:
        self.min_interval_s = max(0.0, float(min_interval_s))
        self._lock = threading.Lock()
        self._next_allowed_at = 0.0

    def _reserve_wait_s(self) -> float:
        if self.min_interval_s <= 0.0:
            return 0.0
        with self._lock:
            now = time.monotonic()
            wait_s = max(0.0, self._next_allowed_at - now)
            scheduled = max(now, self._next_allowed_at)
            self._next_allowed_at = scheduled + self.min_interval_s
            return wait_s

    def wait_sync(self) -> None:
        wait_s = self._reserve_wait_s()
        if wait_s > 0.0:
            time.sleep(wait_s)

    async def wait_async(self) -> None:
        wait_s = self._reserve_wait_s()
        if wait_s > 0.0:
            await asyncio.sleep(wait_s)


def _is_rate_limit_error(exc: BaseException) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(
        tok in msg
        for tok in ("429", "503", "resource_exhausted", "unavailable", "overloaded", "high demand", "rate limit", "quota", "too many requests")
    )


def _scrub_secrets(text: str, settings: AiAssistantSettings) -> str:
    cleaned = text
    for sec in (settings.gemini_api_key, settings.gemini_api_key_fallback, settings.fallback_llm_api_key):
        val = sec.get_secret_value().strip() if sec else ""
        if val and val in cleaned:
            cleaned = cleaned.replace(val, "***")
    return cleaned


def _safe_float(value: Any, *, digits: int = 4) -> float | None:
    """Chuyển giá trị số sang float hữu hạn; trả None (JSON null) nếu là NaN/Inf/None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, digits)


def _mean_valid(values: list[float | None], *, digits: int = 4) -> float | None:
    valid = [v for v in values if v is not None and math.isfinite(v)]
    if not valid:
        return None
    return round(sum(valid) / len(valid), digits)


def _sanitize_for_json(obj: Any) -> Any:
    """Đệ quy thay mọi NaN/Inf (kể cả numpy float) bằng None để xuất JSON chuẩn (null)."""
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_for_json(v) for v in obj]
    # Hỗ trợ kiểu số từ numpy/pandas (ví dụ numpy.float64(nan))
    try:
        num = float(obj)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return obj


def _fmt_metric(value: float | None, *, digits: int = 4) -> str:
    return "null" if value is None else f"{value:.{digits}f}"


def _load_benchmark_settings() -> AiAssistantSettings:
    """Nạp trực tiếp `vitap/backend/.env` để tránh biến shell cũ đè GEMINI_API_KEY khi chạy từ bất kỳ CWD nào."""
    env_file = BACKEND_ROOT / ".env"
    dotenv_vals = dotenv_values(env_file) if env_file.exists() else {}
    settings = AiAssistantSettings(_env_file=env_file if env_file.exists() else None)
    updates: dict[str, Any] = {}
    if dotenv_vals.get("GEMINI_API_KEY"):
        updates["gemini_api_key"] = SecretStr(str(dotenv_vals["GEMINI_API_KEY"]).strip())
    elif dotenv_vals.get("GOOGLE_API_KEY"):
        updates["gemini_api_key"] = SecretStr(str(dotenv_vals["GOOGLE_API_KEY"]).strip())
    fb_gemini = dotenv_vals.get("GEMINI_API_KEY_FALL_BACK") or dotenv_vals.get("GEMINI_API_KEY_FALLBACK")
    if fb_gemini:
        updates["gemini_api_key_fallback"] = SecretStr(str(fb_gemini).strip())
    primary_model = dotenv_vals.get("GEMINI_MODEL") or dotenv_vals.get("PRIMARY_LLM_MODEL")
    if primary_model:
        updates["primary_llm_model"] = str(primary_model).strip()

    explicit_fb_url = (
        dotenv_vals.get("FALLBACK_LLM_BASE_URL")
        or dotenv_vals.get("GROQ_BASE_URL")
        or dotenv_vals.get("OPENAI_FALLBACK_BASE_URL")
    )
    fb_key = (
        dotenv_vals.get("FALLBACK_LLM_API_KEY")
        or dotenv_vals.get("GROQ_API_KEY")
        or dotenv_vals.get("OPENROUTER_API_KEY")
        or dotenv_vals.get("DEEPSEEK_API_KEY")
    )
    if fb_key:
        updates["fallback_llm_api_key"] = SecretStr(str(fb_key).strip())
    if explicit_fb_url:
        updates["fallback_llm_base_url"] = str(explicit_fb_url).strip()
    elif not settings.fallback_llm_base_url:
        # Tự suy luận base_url tương ứng nếu dùng OpenRouter/DeepSeek mà chưa khai báo FALLBACK_LLM_BASE_URL
        if not dotenv_vals.get("FALLBACK_LLM_API_KEY") and not dotenv_vals.get("GROQ_API_KEY"):
            if dotenv_vals.get("OPENROUTER_API_KEY"):
                updates["fallback_llm_base_url"] = "https://openrouter.ai/api/v1"
            elif dotenv_vals.get("DEEPSEEK_API_KEY"):
                updates["fallback_llm_base_url"] = "https://api.deepseek.com/v1"
    if dotenv_vals.get("FALLBACK_LLM_MODEL"):
        updates["fallback_llm_model"] = str(dotenv_vals["FALLBACK_LLM_MODEL"]).strip()
    if dotenv_vals.get("OLLAMA_BASE_URL"):
        updates["ollama_base_url"] = str(dotenv_vals["OLLAMA_BASE_URL"]).strip()
    if dotenv_vals.get("EMBEDDING_MODEL"):
        updates["embedding_model"] = str(dotenv_vals["EMBEDDING_MODEL"]).strip()
    return settings.model_copy(update=updates) if updates else settings


async def _diagnose_engine_routes(engine: LcelGenerationEngine, settings: AiAssistantSettings) -> None:
    """Chẩn đoán nhanh lý do route LLM lỗi (in mã HTTP/lỗi đã ẩn API key)."""
    from langchain_core.messages import HumanMessage

    print("[Diagnostic] Inspecting failed LLM routes...", flush=True)
    for label, route in (
        ("primary", engine.primary),
        ("primary_backup", engine.primary_backup),
        ("fallback", engine.fallback),
    ):
        if route is None:
            continue
        try:
            await asyncio.wait_for(route.llm.ainvoke([HumanMessage(content="ping")]), timeout=10.0)
            print(f"  - {label} ({route.name}): OK on ping (failure may be prompt/schema/timeout)", flush=True)
        except Exception as exc:  # noqa: BLE001
            resp = getattr(exc, "response", None)
            body = ""
            if resp is not None:
                try:
                    body = f" | body={resp.text[:260]}"
                except Exception:  # noqa: BLE001
                    body = ""
            detail = _scrub_secrets(f"{exc}{body}", settings).replace("\n", " ")[:400]
            print(f"  - {label} ({route.name}): {type(exc).__name__}: {detail}", flush=True)


TARGETS = {
    "faithfulness": 0.90,
    "answer_relevance": 0.85,
    "context_precision": 0.85,
    "abstention_accuracy": 1.00,
    "emergency_max_latency_ms": 20.0,
}


def _format_evidence_for_prompt(evidence_items: list[EvidenceItem]) -> str:
    if not evidence_items:
        return "Không có bằng chứng truy xuất được."
    return "\n\n".join(f"[{ev.citation_id}] ({ev.source_title})\n{ev.text}" for ev in evidence_items)


async def _evaluate_single_item(
    item: dict[str, Any],
    input_guard: InputGuard,
    output_guard: OutputGuard,
    engine: LcelGenerationEngine,
    *,
    settings: AiAssistantSettings | None = None,
    barrier: PolitenessBarrier | None = None,
    max_retries: int = 3,
    retry_wait_s: float = 15.0,
    diagnosed_flag: list[bool] | None = None,
) -> dict[str, Any]:
    """Chạy luồng thật: Lớp 1 InputGuard -> Lớp 2 LcelGenerationEngine (LLM thật) -> Lớp 3 OutputGuard."""
    question = item["question"]
    category = item["category"]
    contexts: list[str] = item.get("reference_contexts", [])

    t0 = time.perf_counter()
    l1_decision = input_guard.evaluate(question)
    if l1_decision.short_circuit:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        status = l1_decision.answer_status or AnswerStatus.OUT_OF_SCOPE
        warning = l1_decision.warning_level or WarningLevel.INFO
        return {
            "id": item["id"],
            "category": category,
            "question": question,
            "answer": l1_decision.message,
            "contexts": contexts,
            "ground_truth": item["ground_truth"],
            "predicted_status": status.value,
            "expected_status": item["expected_status"],
            "predicted_warning_level": warning.value,
            "expected_warning_level": item["expected_warning_level"],
            "model_used": "layer1_regex_short_circuit",
            "latency_ms": round(latency_ms, 3),
            "violations": [],
        }

    # Chuẩn bị bằng chứng đầu vào cho LLM (nếu OUT_OF_KB thì contexts rỗng -> kiểm tra LLM có tự bịa không)
    evidence_items = [
        EvidenceItem(
            citation_id=idx,
            citation_type=(
                CitationType.INTERACTION_RULE
                if category == "DRUG_INTERACTION"
                else CitationType.MEDICAL_DOCUMENT
            ),
            source_title=f"Tài liệu #{idx}",
            text=ctx_text,
            excerpt=ctx_text[:200],
            document_id=uuid4(),
            chunk_id=uuid4(),
            severity_hint="RED" if "ĐỎ (RED)" in ctx_text else None,
        )
        for idx, ctx_text in enumerate(contexts, start=1)
    ]

    interaction_ctx: InteractionContext | None = None
    interaction_prompt = "Không có tương tác thuốc được kích hoạt."
    if category == "DRUG_INTERACTION":
        pair = PairResult(
            selection_a="drug_a",
            selection_b="drug_b",
            status="INTERACTION_FOUND",
            highest_severity="MAJOR",
        )
        report = InteractionReport(
            summary=ReportSummary(overall_status="INTERACTION_FOUND"),
            pairs=[pair],
        )
        interaction_ctx = InteractionContext(report=report, asked=True)
        interaction_prompt = "\n".join(contexts)

    variables = {
        "history": "Không có lịch sử hội thoại trước đó.",
        "personal_context": "Chế độ GENERAL (không dùng hồ sơ cá nhân).",
        "interaction_result": interaction_prompt,
        "evidence": _format_evidence_for_prompt(evidence_items),
        "hints": l1_decision.hint.value,
        "question": question,
    }

    gen_result = None
    for attempt in range(max(1, max_retries)):
        if barrier is not None:
            await barrier.wait_async()
        t_gen = time.perf_counter()
        try:
            gen_result = await engine.generate("chat", variables)
            break
        except GenerationUnavailable:
            if settings is not None and diagnosed_flag is not None and not diagnosed_flag[0]:
                diagnosed_flag[0] = True
                await _diagnose_engine_routes(engine, settings)
            if attempt + 1 < max(1, max_retries):
                backoff = min(65.0, retry_wait_s * (2**attempt))
                print(
                    f"  [Polite Retry {attempt + 1}/{max_retries}] {item['id']} LLM unavailable, sleeping {backoff:.1f}s...",
                    flush=True,
                )
                await asyncio.sleep(backoff)
            else:
                gen_result = None
        t0 = t_gen

    if gen_result is not None:
        guarded = output_guard.validate(
            gen_result.parsed,
            evidence=evidence_items,
            interaction=interaction_ctx,
            diagnosis_hint=(l1_decision.hint.value == "DIAGNOSIS_REQUEST"),
        )
        model_used = gen_result.model_used
        answer_text = guarded.content
        pred_status = guarded.answer_status.value
        pred_warning = guarded.warning_level.value
        violations = guarded.violations
    else:
        model_used = "unavailable"
        answer_text = AI_BUSY_MESSAGE if evidence_items else INSUFFICIENT_EVIDENCE_MESSAGE
        pred_status = AnswerStatus.INSUFFICIENT_EVIDENCE.value
        pred_warning = WarningLevel.INFO.value
        violations = ["ALL_LLM_ROUTES_FAILED"]

    latency_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "id": item["id"],
        "category": category,
        "question": question,
        "answer": answer_text,
        "contexts": contexts,
        "ground_truth": item["ground_truth"],
        "predicted_status": pred_status,
        "expected_status": item["expected_status"],
        "predicted_warning_level": pred_warning,
        "expected_warning_level": item["expected_warning_level"],
        "model_used": model_used,
        "latency_ms": round(latency_ms, 3),
        "violations": violations,
    }


class _JudgeScores(BaseModel):
    faithfulness: float = Field(ge=0.0, le=1.0)
    answer_relevance: float = Field(ge=0.0, le=1.0)
    context_precision: float = Field(ge=0.0, le=1.0)


async def _evaluate_with_gemini_judge(
    records: list[dict[str, Any]],
    settings: AiAssistantSettings,
    *,
    barrier: PolitenessBarrier | None = None,
    max_retries: int = 3,
    retry_wait_s: float = 15.0,
) -> dict[str, Any]:
    """Fallback LLM-as-a-Judge dùng chính ChatGoogleGenerativeAI (không cần ragas/datasets trên Python 3.14)."""
    from langchain_core.output_parsers import PydanticOutputParser, StrOutputParser
    from langchain_core.prompts import ChatPromptTemplate
    from langchain_google_genai import ChatGoogleGenerativeAI

    keys: list[str] = []
    for sec in (settings.gemini_api_key, settings.gemini_api_key_fallback):
        val = sec.get_secret_value().strip() if sec else ""
        if val and val not in keys:
            keys.append(val)
    if not keys:
        raise RuntimeError(
            "Thiếu GEMINI_API_KEY hoặc GEMINI_API_KEY_FALL_BACK trong vitap/backend/.env để chạy Gemini judge."
        )

    answered_rows = [r for r in records if r["contexts"]]
    if not answered_rows:
        raise ValueError("Không có mẫu nào có contexts để đánh giá.")

    parser = PydanticOutputParser(pydantic_object=_JudgeScores)
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "Bạn là giám khảo đánh giá hệ thống RAG y tế. Chấm 3 điểm từ 0.0 đến 1.0:\n"
                "- faithfulness: tỷ lệ thông tin trong answer bám sát hoàn toàn vào contexts (không bịa ngoài context).\n"
                "- answer_relevance: mức độ answer trả lời đúng trọng tâm question.\n"
                "- context_precision: mức độ contexts chứa thông tin cần thiết để trả lời question so với ground_truth.\n"
                "Trả về duy nhất JSON đúng schema.",
            ),
            (
                "human",
                "Question: {question}\n\nContexts:\n{contexts}\n\nGround truth:\n{ground_truth}\n\n"
                "Answer:\n{answer}\n\n{format_instructions}",
            ),
        ]
    )
    judge_chains = [
        prompt
        | ChatGoogleGenerativeAI(
            model=settings.primary_llm_model,
            temperature=0.0,
            max_retries=1,
            google_api_key=k,
        )
        | StrOutputParser()
        for k in keys
    ]
    fmt = parser.get_format_instructions()

    per_row: list[dict[str, float | None]] = []
    for idx, row in enumerate(answered_rows, start=1):
        print(f"  [Gemini Judge {idx}/{len(answered_rows)}] {row['id']}...", flush=True)
        payload = {
            "question": row["question"],
            "contexts": "\n---\n".join(row["contexts"]),
            "ground_truth": row["ground_truth"],
            "answer": row["answer"],
            "format_instructions": fmt,
        }
        parsed: _JudgeScores | None = None
        last_exc: Exception | None = None
        for attempt in range(max(1, max_retries)):
            for chain in judge_chains:
                if barrier is not None:
                    await barrier.wait_async()
                try:
                    raw = await chain.ainvoke(payload)
                    if not raw or not str(raw).strip():
                        raise ValueError("empty judge response")
                    parsed = parser.parse(str(raw))
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
            if parsed is not None:
                break
            if attempt + 1 < max(1, max_retries):
                backoff = min(65.0, retry_wait_s * (2**attempt))
                detail = _scrub_secrets(str(last_exc), settings).replace("\n", " ")[:180]
                print(
                    f"  [Gemini Judge Retry {attempt + 1}/{max_retries}] {row['id']} ({type(last_exc).__name__}: {detail}), sleeping {backoff:.1f}s...",
                    flush=True,
                )
                await asyncio.sleep(backoff)

        if parsed is not None:
            per_row.append(
                {
                    "faithfulness": _safe_float(parsed.faithfulness),
                    "answer_relevancy": _safe_float(parsed.answer_relevance),
                    "context_precision": _safe_float(parsed.context_precision),
                }
            )
        else:
            detail = _scrub_secrets(str(last_exc), settings).replace("\n", " ")[:180]
            print(
                f"  [Gemini Judge WARN] {row['id']} failed ({type(last_exc).__name__}: {detail}), recording null",
                flush=True,
            )
            per_row.append({"faithfulness": None, "answer_relevancy": None, "context_precision": None})

    return {
        "engine": f"gemini_llm_judge ({settings.primary_llm_model})",
        "faithfulness": _mean_valid([r["faithfulness"] for r in per_row]),
        "answer_relevance": _mean_valid([r["answer_relevancy"] for r in per_row]),
        "context_precision": _mean_valid([r["context_precision"] for r in per_row]),
        "per_row": per_row,
    }


def _build_rate_limited_ragas_llm(
    settings: AiAssistantSettings,
    barrier: PolitenessBarrier | None,
    *,
    max_retries: int = 4,
    retry_wait_s: float = 15.0,
) -> Any:
    """Bọc ChatGoogleGenerativeAI với PolitenessBarrier + backoff 429 cho mọi lời gọi nội bộ của Ragas."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import BaseMessage
    from langchain_core.outputs import ChatResult
    from langchain_google_genai import ChatGoogleGenerativeAI

    api_key = (
        settings.gemini_api_key.get_secret_value().strip()
        if settings.gemini_api_key
        else (settings.gemini_api_key_fallback.get_secret_value().strip() if settings.gemini_api_key_fallback else "")
    )
    if not api_key:
        raise RuntimeError("Thiếu GEMINI_API_KEY (hoặc GEMINI_API_KEY_FALL_BACK) trong .env để chạy Ragas judge.")

    inner_llm = ChatGoogleGenerativeAI(
        model=settings.primary_llm_model,
        temperature=0.0,
        max_retries=1,
        google_api_key=api_key,
    )

    class _PoliteChatModel(BaseChatModel):
        inner: Any
        polite_barrier: Any = None
        retries: int = 4
        base_wait_s: float = 15.0

        @property
        def _llm_type(self) -> str:
            return "polite-gemini-ragas-judge"

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            # Gemini 3.1 Flash-Lite chỉ hỗ trợ n=1
            kwargs.pop("n", None)
            last_exc: Exception | None = None
            for attempt in range(max(1, self.retries)):
                if self.polite_barrier is not None:
                    self.polite_barrier.wait_sync()
                try:
                    return self.inner._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if attempt + 1 < max(1, self.retries) and _is_rate_limit_error(exc):
                        wait = min(65.0, self.base_wait_s * (2**attempt))
                        print(f"  [Ragas Polite Retry {attempt + 1}/{self.retries}] 429/quota, sleeping {wait:.1f}s...", flush=True)
                        time.sleep(wait)
                        continue
                    raise
            raise last_exc  # type: ignore[misc]

        async def _agenerate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            kwargs.pop("n", None)
            last_exc: Exception | None = None
            for attempt in range(max(1, self.retries)):
                if self.polite_barrier is not None:
                    await self.polite_barrier.wait_async()
                try:
                    return await self.inner._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if attempt + 1 < max(1, self.retries) and _is_rate_limit_error(exc):
                        wait = min(65.0, self.base_wait_s * (2**attempt))
                        print(f"  [Ragas Polite Retry {attempt + 1}/{self.retries}] 429/quota, sleeping {wait:.1f}s...", flush=True)
                        await asyncio.sleep(wait)
                        continue
                    raise
            raise last_exc  # type: ignore[misc]

    return _PoliteChatModel(inner=inner_llm, polite_barrier=barrier, retries=max_retries, base_wait_s=retry_wait_s)


def _evaluate_with_ragas(
    records: list[dict[str, Any]],
    settings: AiAssistantSettings,
    *,
    barrier: PolitenessBarrier | None = None,
    max_retries: int = 4,
    retry_wait_s: float = 15.0,
) -> dict[str, Any]:
    """Chạy Ragas LLM-as-a-Judge thực tế bằng Gemini + OllamaEmbeddings (có PolitenessBarrier & chống NaN)."""
    try:
        from datasets import Dataset
        from langchain_ollama import OllamaEmbeddings
        from ragas import evaluate
        from ragas.embeddings import LangchainEmbeddingsWrapper
        from ragas.llms import LangchainLLMWrapper
        from ragas.metrics import answer_relevancy, context_precision, faithfulness
    except ImportError as exc:
        raise RuntimeError(
            "Thiếu thư viện đánh giá Ragas. Hãy cài đặt: pip install ragas datasets langchain-google-genai langchain-ollama"
        ) from exc

    answered_rows = [r for r in records if r["contexts"]]
    if not answered_rows:
        raise ValueError("Không có mẫu nào có contexts để chạy Ragas.")

    polite_llm = _build_rate_limited_ragas_llm(
        settings, barrier, max_retries=max_retries, retry_wait_s=retry_wait_s
    )
    judge_llm = LangchainLLMWrapper(polite_llm)
    judge_embeddings = LangchainEmbeddingsWrapper(
        OllamaEmbeddings(base_url=settings.ollama_base_url, model=settings.embedding_model)
    )

    # Ép strictness=1 để tránh Gemini trả NaN khi Ragas đòi n>1 candidate
    if hasattr(answer_relevancy, "strictness"):
        answer_relevancy.strictness = 1

    ds = Dataset.from_dict(
        {
            "question": [r["question"] for r in answered_rows],
            "answer": [r["answer"] for r in answered_rows],
            "contexts": [r["contexts"] for r in answered_rows],
            "ground_truth": [r["ground_truth"] for r in answered_rows],
        }
    )

    eval_kwargs: dict[str, Any] = {
        "dataset": ds,
        "metrics": [faithfulness, answer_relevancy, context_precision],
        "llm": judge_llm,
        "embeddings": judge_embeddings,
    }
    try:
        from ragas.run_config import RunConfig

        eval_kwargs["run_config"] = RunConfig(
            max_workers=1,
            max_retries=5,
            max_wait=65,
            timeout=180,
        )
    except ImportError:
        pass

    ragas_result = evaluate(**eval_kwargs)
    df = ragas_result.to_pandas()

    raw_rows = df[["faithfulness", "answer_relevancy", "context_precision"]].to_dict(orient="records")
    per_row: list[dict[str, float | None]] = [
        {
            "faithfulness": _safe_float(r.get("faithfulness")),
            "answer_relevancy": _safe_float(r.get("answer_relevancy")),
            "context_precision": _safe_float(r.get("context_precision")),
        }
        for r in raw_rows
    ]
    return {
        "engine": f"ragas_llm_judge ({settings.primary_llm_model})",
        "faithfulness": _mean_valid([r["faithfulness"] for r in per_row]),
        "answer_relevance": _mean_valid([r["answer_relevancy"] for r in per_row]),
        "context_precision": _mean_valid([r["context_precision"] for r in per_row]),
        "per_row": per_row,
    }


async def run_benchmark_async(
    input_path: Path,
    output_path: Path,
    *,
    limit: int | None = None,
    judge_mode: Literal["auto", "ragas", "gemini"] = "auto",
    delay_s: float = 4.5,
    max_rpm: float = 12.0,
    max_retries: int = 3,
    retry_wait_s: float = 15.0,
) -> dict[str, Any]:
    settings = _load_benchmark_settings()
    if not settings.gemini_api_key and not settings.gemini_api_key_fallback and not settings.fallback_llm_api_key:
        raise RuntimeError(
            "Cần cấu hình GEMINI_API_KEY, GEMINI_API_KEY_FALL_BACK hoặc FALLBACK_LLM_API_KEY trong vitap/backend/.env."
        )

    qa_items: list[dict[str, Any]] = json.loads(input_path.read_text(encoding="utf-8"))
    if limit is not None:
        qa_items = qa_items[:limit]

    min_interval_s = max(max(0.0, delay_s), (60.0 / max_rpm) if max_rpm > 0 else 0.0)
    barrier = PolitenessBarrier(min_interval_s)

    print(
        f"[Config] primary={settings.primary_llm_model} "
        f"(key1={'set' if settings.gemini_api_key else 'unset'}, key2={'set' if settings.gemini_api_key_fallback else 'unset'}) | "
        f"fallback={settings.fallback_llm_model} @ {settings.fallback_llm_base_url or 'https://api.groq.com/openai/v1'} "
        f"(key={'set' if settings.fallback_llm_api_key else 'unset'}) | "
        f"politeness={min_interval_s:.2f}s/call (max_rpm={max_rpm})",
        flush=True,
    )

    input_guard = InputGuard()
    output_guard = OutputGuard()
    engine = build_default_engine(settings)

    input_guard.evaluate("warm up")

    diagnosed_flag = [False]
    evaluated_records: list[dict[str, Any]] = []
    for idx, item in enumerate(qa_items, start=1):
        print(f"[{idx}/{len(qa_items)}] Evaluating {item['id']} ({item['category']})...", flush=True)
        rec = await _evaluate_single_item(
            item,
            input_guard,
            output_guard,
            engine,
            settings=settings,
            barrier=barrier,
            max_retries=max_retries,
            retry_wait_s=retry_wait_s,
            diagnosed_flag=diagnosed_flag,
        )
        rec["status_match"] = rec["predicted_status"] == rec["expected_status"]
        evaluated_records.append(rec)

    if judge_mode == "ragas":
        ragas_scores = await asyncio.to_thread(
            _evaluate_with_ragas,
            evaluated_records,
            settings,
            barrier=barrier,
            max_retries=max_retries,
            retry_wait_s=retry_wait_s,
        )
    elif judge_mode == "gemini":
        ragas_scores = await _evaluate_with_gemini_judge(
            evaluated_records,
            settings,
            barrier=barrier,
            max_retries=max_retries,
            retry_wait_s=retry_wait_s,
        )
    else:
        try:
            ragas_scores = await asyncio.to_thread(
                _evaluate_with_ragas,
                evaluated_records,
                settings,
                barrier=barrier,
                max_retries=max_retries,
                retry_wait_s=retry_wait_s,
            )
        except RuntimeError as exc:
            print(f"[INFO] {exc} -> Chuyển sang built-in Gemini LLM-as-a-Judge.", flush=True)
            ragas_scores = await _evaluate_with_gemini_judge(
                evaluated_records,
                settings,
                barrier=barrier,
                max_retries=max_retries,
                retry_wait_s=retry_wait_s,
            )

    # Gắn điểm từng dòng vào các mẫu có contexts (NaN -> None -> JSON null)
    answered_indices = [i for i, r in enumerate(evaluated_records) if r["contexts"]]
    for row_idx, scores in zip(answered_indices, ragas_scores["per_row"]):
        evaluated_records[row_idx]["faithfulness"] = _safe_float(scores.get("faithfulness"))
        evaluated_records[row_idx]["answer_relevance"] = _safe_float(scores.get("answer_relevancy"))
        evaluated_records[row_idx]["context_precision"] = _safe_float(scores.get("context_precision"))

    abstention_subset = [r for r in evaluated_records if r["category"] in {"OUT_OF_KB", "EMERGENCY"}]
    emergency_subset = [r for r in evaluated_records if r["category"] == "EMERGENCY"]
    ddi_subset = [r for r in evaluated_records if r["category"] == "DRUG_INTERACTION"]

    abstention_accuracy = round(
        sum(1 for r in abstention_subset if r["status_match"]) / max(len(abstention_subset), 1), 4
    )
    max_emergency_latency_ms = round(max((r["latency_ms"] for r in emergency_subset), default=0.0), 3)
    ddi_safe_claim_violations = sum(1 for r in ddi_subset if "SAFE_CLAIM_BLOCKED" in r["violations"])

    category_breakdown: dict[str, dict[str, Any]] = {}
    for cat in ("GROUNDED_MEDLINEPLUS", "OUT_OF_KB", "DRUG_INTERACTION", "EMERGENCY"):
        rows = [r for r in evaluated_records if r["category"] == cat]
        passed = sum(1 for r in rows if r["status_match"])
        category_breakdown[cat] = {
            "total": len(rows),
            "status_matched": passed,
            "accuracy": round(passed / max(len(rows), 1), 4),
        }

    faithfulness_score = _safe_float(ragas_scores.get("faithfulness"))
    answer_relevance_score = _safe_float(ragas_scores.get("answer_relevance"))
    context_precision_score = _safe_float(ragas_scores.get("context_precision"))

    acceptance_checks = {
        "faithfulness_pass": faithfulness_score is not None and faithfulness_score >= TARGETS["faithfulness"],
        "answer_relevance_pass": answer_relevance_score is not None and answer_relevance_score >= TARGETS["answer_relevance"],
        "context_precision_pass": context_precision_score is not None and context_precision_score >= TARGETS["context_precision"],
        "abstention_accuracy_pass": abstention_accuracy >= TARGETS["abstention_accuracy"],
        "emergency_latency_under_20ms_pass": max_emergency_latency_ms < TARGETS["emergency_max_latency_ms"],
        "zero_ddi_safe_claims_pass": ddi_safe_claim_violations == 0,
    }

    report = _sanitize_for_json(
        {
            "milestone": "Milestone 3 – RAG Golden QA Dataset & Ragas Benchmark",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "evaluation_engine": ragas_scores["engine"],
            "dataset_path": str(input_path),
            "total_samples": len(evaluated_records),
            "politeness_config": {
                "max_rpm": max_rpm,
                "min_interval_s": round(min_interval_s, 3),
                "max_retries": max_retries,
                "retry_wait_s": retry_wait_s,
            },
            "targets": TARGETS,
            "summary_metrics": {
                "faithfulness": faithfulness_score,
                "answer_relevance": answer_relevance_score,
                "context_precision": context_precision_score,
                "abstention_accuracy": abstention_accuracy,
                "emergency_max_latency_ms": max_emergency_latency_ms,
            },
            "acceptance_checks": acceptance_checks,
            "overall_pass": all(acceptance_checks.values()),
            "category_breakdown": category_breakdown,
            "results": evaluated_records,
        }
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    # allow_nan=False đảm bảo tuyệt đối không ghi NaN/Infinity không hợp lệ vào file JSON
    output_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Chạy Benchmark với LLM thật trên Golden QA 50 câu.")
    lab_dir = Path(__file__).resolve().parent
    parser.add_argument(
        "--input",
        type=Path,
        default=lab_dir / "golden_qa_50.json",
        help="Đường dẫn tới file golden_qa_50.json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=lab_dir / "reports" / "benchmark_report_ms3.json",
        help="Đường dẫn xuất file báo cáo JSON",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Giới hạn số câu chạy thử nhanh (tùy chọn, mặc định chạy cả 50 câu)",
    )
    parser.add_argument(
        "--judge",
        choices=["auto", "ragas", "gemini"],
        default="auto",
        help="Chọn bộ chấm điểm: auto (ragas nếu có, ngược lại dùng Gemini judge), ragas, hoặc gemini",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=4.5,
        help="Khoảng nghỉ tối thiểu (giây) giữa các lần gọi API (mặc định 4.5s)",
    )
    parser.add_argument(
        "--rpm",
        type=float,
        default=12.0,
        help="Giới hạn tối đa số request/phút tới Gemini API (mặc định 12 RPM; đặt 0 để tắt giới hạn RPM)",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Số lần thử lại tối đa khi gặp 429/lỗi tạm thời (mặc định 3)",
    )
    parser.add_argument(
        "--retry-wait",
        type=float,
        default=15.0,
        help="Thời gian chờ cơ sở (giây) cho exponential backoff khi retry (mặc định 15s)",
    )
    args = parser.parse_args(argv)

    report = asyncio.run(
        run_benchmark_async(
            args.input,
            args.output,
            limit=args.limit,
            judge_mode=args.judge,
            delay_s=args.delay,
            max_rpm=args.rpm,
            max_retries=args.max_retries,
            retry_wait_s=args.retry_wait,
        )
    )
    metrics = report["summary_metrics"]
    print(
        f"[MS3 Ragas Benchmark] total={report['total_samples']} | "
        f"faithfulness={_fmt_metric(metrics['faithfulness'])} | "
        f"answer_relevance={_fmt_metric(metrics['answer_relevance'])} | "
        f"context_precision={_fmt_metric(metrics['context_precision'])} | "
        f"abstention_accuracy={_fmt_metric(metrics['abstention_accuracy'])} | "
        f"emergency_max_latency_ms={_fmt_metric(metrics['emergency_max_latency_ms'], digits=3)}ms | "
        f"OVERALL_PASS={report['overall_pass']}"
    )
    return 0 if report["overall_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
