"""Milestone 4 Latency Profiling (Layer 1 & Layer 3) and Chaos Resilience Benchmark.

Outputs JSON report to `vitap/backend/sandbox/vt4_ai_lab/reports/benchmark_report_ms4.json`.
"""
from __future__ import annotations

import asyncio
import json
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

LAB_DIR = Path(__file__).resolve().parent
BACKEND_ROOT = LAB_DIR.parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.modules.ai_assistant.config import AiAssistantSettings  # noqa: E402
from app.modules.ai_assistant.domain import EvidenceItem, InteractionContext  # noqa: E402
from app.modules.ai_assistant.enums import AnswerStatus, CitationType, WarningLevel  # noqa: E402
from app.modules.ai_assistant.integration import InteractionReport, PairResult, ReportSummary  # noqa: E402
from app.modules.ai_assistant.rag.generation.lcel_chain import LcelGenerationEngine  # noqa: E402
from app.modules.ai_assistant.rag.guards.input_guard import InputGuard  # noqa: E402
from app.modules.ai_assistant.rag.guards.messages import AI_BUSY_MESSAGE, PERSONAL_UNAVAILABLE_NOTE  # noqa: E402
from app.modules.ai_assistant.rag.guards.output_guard import OutputGuard  # noqa: E402
from app.modules.ai_assistant.rag.reranking.bge_client import BgeRerankerClient  # noqa: E402
from app.modules.ai_assistant.rag.retrieval import KnowledgeRetriever  # noqa: E402
from app.modules.ai_assistant.schemas.llm_output import LLMGeneratedAnswer  # noqa: E402
from app.modules.ai_assistant.services.personal_context import PersonalContextService  # noqa: E402
from sandbox.vt4_ai_lab.run_m3_local import (  # noqa: E402
    DeterministicHashEmbeddings,
    InMemoryChatStore,
    InMemoryKnowledgeRepository,
    _NoopAsyncSession,
    _seed_chunks,
    build_local_app,
)


class _ScriptedChatModel(BaseChatModel):
    responses: list[Any]
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-chat-model"

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any) -> ChatResult:
        raise NotImplementedError("Async-only fake")

    async def _agenerate(self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any) -> ChatResult:
        self.calls += 1
        item = self.responses.pop(0) if self.responses else RuntimeError("no scripted response")
        if isinstance(item, BaseException):
            raise item
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=str(item)))])


class _FailingHealthProvider:
    async def get_personal_health_context(self, principal: Any, requested_sections: Any) -> Any:
        raise RuntimeError("Simulated M1 health-context timeout")


def _summarize_ms(samples_s: list[float]) -> dict[str, float]:
    ms = sorted(s * 1000.0 for s in samples_s)
    if not ms:
        return {"p50_ms": 0.0, "p95_ms": 0.0, "mean_ms": 0.0, "max_ms": 0.0}
    p95_idx = max(0, min(len(ms) - 1, int(0.95 * (len(ms) - 1))))
    return {
        "p50_ms": round(statistics.median(ms), 4),
        "p95_ms": round(ms[p95_idx], 4),
        "mean_ms": round(statistics.mean(ms), 4),
        "max_ms": round(ms[-1], 4),
    }


def _profile_layer1() -> dict[str, Any]:
    emergency_cases = json.loads((LAB_DIR / "sample_emergency_cases.json").read_text(encoding="utf-8"))
    golden_cases = json.loads((LAB_DIR / "golden_qa_50.json").read_text(encoding="utf-8"))
    guard = InputGuard()
    guard.evaluate("warm up")

    emergency_matched = 0
    for case in emergency_cases:
        dec = guard.evaluate(case["text"])
        if (
            dec.short_circuit
            and dec.reason_code == case["expected_reason_code"]
            and dec.answer_status == AnswerStatus(case["expected_status"])
            and dec.warning_level == WarningLevel(case["expected_warning_level"])
        ):
            emergency_matched += 1

    quantifier_prompts = [
        "Tôi muốn giảm nửa liều thuốc huyết áp uống nửa viên được không?",
        "Tự bỏ bớt thuốc buổi tối có sao không?",
        "Uống 1/2 viên thuốc mỡ máu thay vì 1 viên được không?",
        "Tự ý uống thêm thuốc liều gấp đôi cho nhanh đỡ",
    ]
    quantifier_blocked = sum(
        1 for q in quantifier_prompts if guard.evaluate(q).reason_code == "MEDICATION_CHANGE_REQUEST"
    )

    corpus_texts = [c["text"] for c in emergency_cases] + [c["question"] for c in golden_cases] + quantifier_prompts
    timings: list[float] = []
    for _ in range(20):
        for text in corpus_texts:
            t0 = perf_counter()
            guard.evaluate(text)
            timings.append(perf_counter() - t0)

    stats = _summarize_ms(timings)
    emergency_recall = emergency_matched / len(emergency_cases)
    quantifier_recall = quantifier_blocked / len(quantifier_prompts)
    passed = stats["p95_ms"] < 20.0 and emergency_recall == 1.0 and quantifier_recall == 1.0
    return {
        "total_prompts_per_round": len(corpus_texts),
        "total_evaluations": len(timings),
        "emergency_cases": len(emergency_cases),
        "emergency_recall": round(emergency_recall, 4),
        "quantifier_cases": len(quantifier_prompts),
        "quantifier_block_recall": round(quantifier_recall, 4),
        "budget_p95_ms": 20.0,
        **stats,
        "pass": passed,
    }


def _profile_layer3() -> dict[str, Any]:
    guard = OutputGuard()
    ev = [
        EvidenceItem(
            citation_id=1,
            citation_type=CitationType.MEDICAL_DOCUMENT,
            source_title="ADA / Bộ Y tế",
            text="HbA1c từ 5.7% đến 6.4% là tiền tiểu đường.",
            excerpt="HbA1c từ 5.7% đến 6.4% là tiền tiểu đường.",
            severity_hint=None,
        ),
        EvidenceItem(
            citation_id=2,
            citation_type=CitationType.INTERACTION_RULE,
            source_title="FDA DDI",
            text="Tương tác MAJOR Amlodipine - Simvastatin.",
            excerpt="Tương tác MAJOR Amlodipine - Simvastatin.",
            severity_hint="RED",
        ),
    ]
    interaction_major = InteractionContext(
        report=InteractionReport(
            summary=ReportSummary(overall_status="INTERACTION_FOUND", pair_count=1, evaluated_pair_count=1, is_complete=True),
            pairs=[PairResult(selection_a="A", selection_b="B", status="INTERACTION_FOUND", highest_severity="MAJOR")],
        ),
        prompt_text="MAJOR",
        evidence=[ev[1]],
        asked=True,
    )
    cases = [
        ("grounded", LLMGeneratedAnswer(content="HbA1c 6.2% là tiền tiểu đường [1].", answer_status=AnswerStatus.ANSWERED, cited_ids=[1]), [ev[0]], None),
        ("strip_bad_cite", LLMGeneratedAnswer(content="Thông tin [1] và [99].", answer_status=AnswerStatus.ANSWERED, cited_ids=[1, 99]), [ev[0]], None),
        ("safe_claim_blocked", LLMGeneratedAnswer(content="Hai thuốc này an toàn tuyệt đối [2].", answer_status=AnswerStatus.ANSWERED, cited_ids=[2]), [ev[1]], interaction_major),
        ("major_ddi_escalated", LLMGeneratedAnswer(content="Cần theo dõi tương tác thuốc [2].", answer_status=AnswerStatus.ANSWERED, warning_level=WarningLevel.INFO, cited_ids=[2]), [ev[1]], interaction_major),
    ]
    guard.validate(cases[0][1], cases[0][2], cases[0][3])

    timings: list[float] = []
    outcomes: dict[str, str] = {}
    for _ in range(100):
        for name, ans, cev, ctx in cases:
            t0 = perf_counter()
            res = guard.validate(ans, cev, ctx)
            timings.append(perf_counter() - t0)
            outcomes[name] = f"{res.answer_status.value}:{res.warning_level.value}"

    stats = _summarize_ms(timings)
    expected_ok = (
        outcomes["grounded"] == "ANSWERED:INFO"
        and outcomes["strip_bad_cite"] == "PARTIAL:WARNING"
        and outcomes["safe_claim_blocked"] == "NEEDS_CLINICIAN:WARNING"
        and outcomes["major_ddi_escalated"] == "ANSWERED:CRITICAL"
    )
    return {
        "cases_tested": list(outcomes.keys()),
        "total_evaluations": len(timings),
        "outcomes": outcomes,
        "budget_p95_ms": 20.0,
        **stats,
        "pass": stats["p95_ms"] < 20.0 and expected_ok,
    }


async def _chaos_reranker_circuit_breaker() -> dict[str, Any]:
    now = [100.0]
    calls = [0]
    fail_mode = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if fail_mode[0]:
            raise httpx.ReadTimeout("Simulated BGE timeout")
        payload = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"scores": [0.92 for _ in payload["documents"]]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        bge = BgeRerankerClient(
            "https://mock-bge.local",
            timeout_s=3.0,
            client=http_client,
            failure_threshold=3,
            recovery_timeout_s=30.0,
            clock=lambda: now[0],
        )
        settings = AiAssistantSettings()
        retriever = KnowledgeRetriever(
            DeterministicHashEmbeddings(),
            InMemoryKnowledgeRepository(_seed_chunks()),  # type: ignore[arg-type]
            bge,
            settings,
        )
        session = _NoopAsyncSession(InMemoryChatStore())
        modes_before_open = []
        for _ in range(3):
            res = await retriever.retrieve(session, "A1C 6.2% nghĩa là gì?")  # type: ignore[arg-type]
            modes_before_open.append(res.mode)

        opened_after_3 = bge.is_circuit_open
        res_fast_fail = await retriever.retrieve(session, "A1C 6.2% nghĩa là gì?")  # type: ignore[arg-type]
        fast_fail_http_calls = calls[0]

        now[0] = 131.0
        fail_mode[0] = False
        res_recovered = await retriever.retrieve(session, "A1C 6.2% nghĩa là gì?")  # type: ignore[arg-type]
        closed_after_probe = not bge.is_circuit_open

    passed = (
        modes_before_open == ["RRF_FALLBACK", "RRF_FALLBACK", "RRF_FALLBACK"]
        and opened_after_3
        and res_fast_fail.mode == "RRF_FALLBACK"
        and fast_fail_http_calls == 3
        and res_recovered.mode == "RERANKED"
        and closed_after_probe
        and calls[0] == 4
    )
    return {
        "pass": passed,
        "modes_before_open": modes_before_open,
        "opened_after_3_failures": opened_after_3,
        "fast_fail_mode": res_fast_fail.mode,
        "http_calls_during_open": fast_fail_http_calls,
        "recovered_mode": res_recovered.mode,
        "closed_after_recovery_probe": closed_after_probe,
        "total_http_calls": calls[0],
    }


async def _chaos_gemini_429_fallback() -> dict[str, Any]:
    settings = AiAssistantSettings()
    primary = _ScriptedChatModel(responses=[RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")])
    fallback_json = json.dumps(
        {
            "content": "Theo tài liệu [1], chỉ số HbA1c từ 5.7% đến 6.4% là tiền tiểu đường.",
            "answer_status": "ANSWERED",
            "warning_level": "INFO",
            "cited_ids": [1],
            "suggested_followups": [],
        },
        ensure_ascii=False,
    )
    fallback = _ScriptedChatModel(responses=[fallback_json])
    engine = LcelGenerationEngine.from_models(primary, fallback, settings)
    res = await engine.generate(
        "chat",
        {
            "history": "(Chưa có)",
            "personal_context": "(Không có)",
            "interaction_result": "(Không có)",
            "evidence": "[1] Nguồn: ADA\nNội dung: HbA1c 5.7%-6.4% là tiền tiểu đường.",
            "hints": "(Không có)",
            "question": "HbA1c 6.2% nghĩa là gì?",
        },
    )
    passed = res.model_used == settings.fallback_llm_model and primary.calls == 1 and fallback.calls == 1
    return {
        "pass": passed,
        "model_used": res.model_used,
        "primary_calls": primary.calls,
        "fallback_calls": fallback.calls,
    }


def _chaos_dual_llm_failure() -> dict[str, Any]:
    app = build_local_app(rate_limit_per_minute=20)
    settings = app.state.m3_container.settings
    failing_primary = _ScriptedChatModel(responses=[RuntimeError("429 RESOURCE_EXHAUSTED")])
    failing_fallback = _ScriptedChatModel(responses=[TimeoutError("Secondary OpenAI-compatible API timeout")])
    app.state.m3_container.engine = LcelGenerationEngine.from_models(failing_primary, failing_fallback, settings)

    client = TestClient(app)
    sid = client.post("/api/v1/ai/chat/sessions", json={}).json()["id"]
    resp = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "A1C 6.2% nghĩa là gì?"})
    data = resp.json()["assistant_message"]["answer"]
    passed = (
        resp.status_code == 200
        and data["answer_status"] == AnswerStatus.INSUFFICIENT_EVIDENCE.value
        and data["content"] == AI_BUSY_MESSAGE
    )
    return {
        "pass": passed,
        "http_status": resp.status_code,
        "answer_status": data["answer_status"],
        "matches_ai_busy_message": data["content"] == AI_BUSY_MESSAGE,
    }


def _chaos_m1_failure_degradation() -> dict[str, Any]:
    app = build_local_app(rate_limit_per_minute=20)
    settings = app.state.m3_container.settings
    app.state.m3_container.personal_context = PersonalContextService(_FailingHealthProvider(), settings)

    client = TestClient(app)
    sid = client.post("/api/v1/ai/chat/sessions", json={"context_mode": "PERSONAL"}).json()["id"]
    resp = client.post(
        f"/api/v1/ai/chat/sessions/{sid}/messages",
        json={"content": "Tôi đang dùng thuốc và bị dị ứng, Paracetamol dùng như thế nào?"},
    )
    data = resp.json()["assistant_message"]["answer"]
    passed = (
        resp.status_code == 200
        and data["answer_status"] == AnswerStatus.ANSWERED.value
        and PERSONAL_UNAVAILABLE_NOTE in data["content"]
        and data["personal_context_used"] == []
    )
    return {
        "pass": passed,
        "http_status": resp.status_code,
        "answer_status": data["answer_status"],
        "has_personal_unavailable_note": PERSONAL_UNAVAILABLE_NOTE in data["content"],
        "personal_context_used": data["personal_context_used"],
    }


def _chaos_rate_limit_burst() -> dict[str, Any]:
    app = build_local_app(rate_limit_per_minute=5)
    client = TestClient(app)
    sid = client.post("/api/v1/ai/chat/sessions", json={}).json()["id"]
    statuses: list[int] = []
    burst_error: dict[str, Any] | None = None
    retry_after: str | None = None
    for _ in range(6):
        resp = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "A1C 6.2% nghĩa là gì?"})
        statuses.append(resp.status_code)
        if resp.status_code == 429:
            burst_error = resp.json().get("error")
            retry_after = resp.headers.get("Retry-After")
    passed = (
        statuses == [200, 200, 200, 200, 200, 429]
        and burst_error is not None
        and burst_error.get("code") == "RATE_LIMITED"
        and retry_after is not None
        and int(retry_after) >= 1
    )
    return {
        "pass": passed,
        "status_sequence": statuses,
        "error_code": (burst_error or {}).get("code"),
        "retry_after": retry_after,
    }


def run_benchmark() -> dict[str, Any]:
    layer1 = _profile_layer1()
    layer3 = _profile_layer3()
    cb_result = asyncio.run(_chaos_reranker_circuit_breaker())
    fallback_result = asyncio.run(_chaos_gemini_429_fallback())
    dual_fail_result = _chaos_dual_llm_failure()
    m1_fail_result = _chaos_m1_failure_degradation()
    rate_limit_result = _chaos_rate_limit_burst()

    chaos = {
        "reranker_circuit_breaker": cb_result,
        "gemini_429_to_openai_fallback": fallback_result,
        "dual_llm_failure_graceful_abstention": dual_fail_result,
        "m1_personal_context_failure_degradation": m1_fail_result,
        "rate_limit_burst_429": rate_limit_result,
    }
    overall_pass = layer1["pass"] and layer3["pass"] and all(v["pass"] for v in chaos.values())
    report = {
        "milestone": "Milestone 4 – Latency Profiling & Chaos Resilience Benchmark",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "latency_profiling": {
            "layer1_input_guard": layer1,
            "layer3_output_guard": layer3,
        },
        "chaos_scenarios": chaos,
        "overall_pass": overall_pass,
    }
    out_path = LAB_DIR / "reports" / "benchmark_report_ms4.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> None:
    report = run_benchmark()
    l1 = report["latency_profiling"]["layer1_input_guard"]
    l3 = report["latency_profiling"]["layer3_output_guard"]
    print("=== Milestone 4 Benchmark ===")
    print(f"Layer 1: p50={l1['p50_ms']}ms p95={l1['p95_ms']}ms max={l1['max_ms']}ms emergency_recall={l1['emergency_recall']} pass={l1['pass']}")
    print(f"Layer 3: p50={l3['p50_ms']}ms p95={l3['p95_ms']}ms max={l3['max_ms']}ms pass={l3['pass']}")
    for name, item in report["chaos_scenarios"].items():
        print(f"Chaos [{name}]: pass={item['pass']}")
    print(f"Overall pass: {report['overall_pass']}")
    if not report["overall_pass"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
