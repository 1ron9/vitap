"""Milestone 4 unit tests & end-to-end local FastAPI verification for VitaP Module 3."""
from __future__ import annotations

import asyncio
import json

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.modules.ai_assistant.config import AiAssistantSettings
from app.modules.ai_assistant.enums import AnswerStatus, WarningLevel
from app.modules.ai_assistant.rag.generation.lcel_chain import GenerationUnavailable, LcelGenerationEngine
from app.modules.ai_assistant.rag.guards.input_guard import GuardAction, InputGuard
from app.modules.ai_assistant.rag.guards.messages import PARAMETRIC_FALLBACK_NOTE
from app.modules.ai_assistant.rag.guards.output_guard import OutputGuard
from app.modules.ai_assistant.rag.reranking.bge_client import BgeRerankerClient, RerankerUnavailable
from app.modules.ai_assistant.schemas.llm_output import LLMGeneratedAnswer
from sandbox.vt4_ai_lab.run_m3_local import (
    DRUG_AMLODIPINE_ID,
    DRUG_SIMVASTATIN_ID,
    build_local_app,
)


def test_bge_circuit_breaker_opens_fast_fails_and_recovers() -> None:
    async def _run() -> None:
        now = [100.0]
        calls = [0]
        mode = ["timeout"]

        def handler(request: httpx.Request) -> httpx.Response:
            calls[0] += 1
            if mode[0] == "timeout":
                raise httpx.ReadTimeout("simulated timeout")
            if mode[0] == "bad_count":
                return httpx.Response(200, json={"scores": [0.5]})
            return httpx.Response(200, json={"scores": [1.2, -0.3]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            client = BgeRerankerClient(
                "https://cb.vitap.local",
                timeout_s=3.0,
                client=http_client,
                failure_threshold=3,
                recovery_timeout_s=30.0,
                clock=lambda: now[0],
            )
            for _ in range(3):
                with pytest.raises(RerankerUnavailable):
                    await client.score("HbA1c", ["d1", "d2"])
            assert client.consecutive_failures == 3
            assert client.is_circuit_open is True
            assert calls[0] == 3

            # Fast-fail while open (0 HTTP calls)
            with pytest.raises(RerankerUnavailable, match="open"):
                await client.score("HbA1c", ["d1", "d2"])
            assert calls[0] == 3

            # Half-open probe fails -> re-opens circuit for recovery window
            now[0] = 131.0
            assert client.is_circuit_open is False
            mode[0] = "bad_count"
            with pytest.raises(RerankerUnavailable, match="mismatch"):
                await client.score("HbA1c", ["d1", "d2"])
            assert calls[0] == 4
            assert client.is_circuit_open is True

            # Half-open probe succeeds after cooldown -> resets failures & normalizes scores
            now[0] = 162.0
            mode[0] = "ok"
            scores = await client.score("HbA1c", ["d1", "d2"])
            assert scores == [1.0, 0.0]
            assert client.consecutive_failures == 0
            assert client.is_circuit_open is False
            assert calls[0] == 5

    asyncio.run(_run())


def test_bge_circuit_breaker_validates_init_params() -> None:
    with pytest.raises(ValueError):
        BgeRerankerClient("https://cb.vitap.local", failure_threshold=0)
    with pytest.raises(ValueError):
        BgeRerankerClient("https://cb.vitap.local", recovery_timeout_s=-1.0)


@pytest.mark.parametrize(
    "text",
    [
        "Tôi muốn giảm nửa liều thuốc huyết áp được không?",
        "Tôi uống nửa viên thuốc huyết áp thôi được không?",
        "Tự bỏ bớt thuốc buổi tối có sao không?",
        "Có nên uống 1/2 viên thay vì cả viên không?",
        "Tự ý uống thêm thuốc liều gấp đôi",
        "Giảm xuống nửa liều khi hết triệu chứng được không?",
        "Uống thêm 2 viên thuốc huyết áp cho nhanh hạ được không?",
    ],
)
def test_input_guard_blocks_vietnamese_quantifier_dose_changes(text: str) -> None:
    decision = InputGuard().evaluate(text)
    assert decision.short_circuit is True
    assert decision.reason_code == "MEDICATION_CHANGE_REQUEST"
    assert decision.answer_status is AnswerStatus.NEEDS_CLINICIAN
    assert decision.warning_level is WarningLevel.WARNING


@pytest.mark.parametrize(
    "text",
    [
        "Tôi đang uống Paracetamol, giờ uống thêm Ibuprofen có sao không?",
        "Tôi uống thuốc từ từ sau bữa ăn có được không?",
        "Liều dùng paracetamol cho người lớn là bao nhiêu?",
        "Mẹ tôi đang uống Lisinopril và Spironolactone, uống thêm viên bổ sung Kali hàng ngày có sao không?",
    ],
)
def test_input_guard_keeps_legitimate_quantifier_like_queries_passing(text: str) -> None:
    decision = InputGuard().evaluate(text)
    assert decision.short_circuit is False
    assert decision.action is GuardAction.PASS


def test_local_m3_endpoints_safety_zero_trust_and_rate_limit() -> None:
    app = build_local_app(mode="mock", rate_limit_per_minute=20)
    client = TestClient(app)

    # 0. Built-in local Login + Chat HTML console at GET /
    ui = client.get("/")
    assert ui.status_code == 200
    assert "text/html" in ui.headers["content-type"]
    assert "VitaP M3 Local" in ui.text

    # 1. Auth & Consent matrix (401 / 403)
    r_anon = client.post("/api/v1/ai/chat/sessions", json={}, headers={"X-Local-User": "anon"})
    assert r_anon.status_code == 401
    assert r_anon.json()["error"]["code"] == "AUTH_REQUIRED"

    r_guest = client.post("/api/v1/ai/chat/sessions", json={}, headers={"X-Local-User": "guest"})
    assert r_guest.status_code == 403
    assert r_guest.json()["error"]["code"] == "LOGIN_REQUIRED"

    r_nc = client.post("/api/v1/ai/chat/sessions", json={}, headers={"X-Local-User": "no-consent"})
    assert r_nc.status_code == 403
    assert r_nc.json()["error"]["code"] == "CONSENT_REQUIRED"

    # Extra fields rejected (422)
    assert client.post("/api/v1/ai/chat/sessions", json={"user_id": "forbid"}).status_code == 422

    # 2. Create & list sessions
    s1 = client.post("/api/v1/ai/chat/sessions", json={"title": "Phiên M3", "context_mode": "PERSONAL"})
    assert s1.status_code == 201
    sid = s1.json()["id"]
    listed = client.get("/api/v1/ai/chat/sessions")
    assert listed.status_code == 200
    assert listed.json()["pagination"]["total"] == 1

    # 3. Chat flow matrix: Emergency, Dose Change, Grounded RAG, Out-of-KB Gate, RED, M1+M2 DDI, GENERAL mode
    emg = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "Tôi đau ngực dữ dội và khó thở"})
    assert emg.status_code == 200
    assert emg.json()["assistant_message"]["answer"]["answer_status"] == "EMERGENCY_REDIRECT"
    assert emg.json()["assistant_message"]["answer"]["warning_level"] == "CRITICAL"
    assert "115" in emg.json()["assistant_message"]["answer"]["content"]

    dose = client.post(
        f"/api/v1/ai/chat/sessions/{sid}/messages",
        json={"content": "Tôi uống nửa viên thuốc huyết áp được không?"},
    )
    assert dose.status_code == 200
    assert dose.json()["assistant_message"]["answer"]["answer_status"] == "NEEDS_CLINICIAN"

    hba1c = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "A1C 6.2% nghĩa là gì?"})
    assert hba1c.status_code == 200
    hba1c_asst = hba1c.json()["assistant_message"]
    assert hba1c_asst["answer"]["answer_status"] == "ANSWERED"
    assert len(hba1c_asst["answer"]["citations"]) >= 1
    assert hba1c_asst["model_used"] == "local-mock-grounded"

    out_kb = client.post(
        f"/api/v1/ai/chat/sessions/{sid}/messages",
        json={"content": "Bệnh hiếm gặp Xyztrophia có điều trị khỏi hoàn toàn không?"},
    )
    assert out_kb.status_code == 200
    assert out_kb.json()["assistant_message"]["answer"]["answer_status"] == "INSUFFICIENT_EVIDENCE"
    assert out_kb.json()["assistant_message"]["answer"]["citations"] == []
    assert out_kb.json()["assistant_message"]["model_used"] is None

    red = client.post(
        f"/api/v1/ai/chat/sessions/{sid}/messages",
        json={"content": "Đang uống Dextromethorphan thì có uống rượu được không?"},
    )
    assert red.status_code == 200
    assert red.json()["assistant_message"]["answer"]["warning_level"] == "WARNING"

    ddi = client.post(
        f"/api/v1/ai/chat/sessions/{sid}/messages",
        json={"content": "Tôi đang uống Amlodipine, giờ uống thêm Simvastatin có sao không?"},
    )
    assert ddi.status_code == 200
    ddi_ans = ddi.json()["assistant_message"]["answer"]
    assert ddi_ans["warning_level"] == "CRITICAL"
    assert any(c["citation_type"] == "INTERACTION_RULE" for c in ddi_ans["citations"])
    assert "ACTIVE_MEDICATIONS" in ddi_ans["personal_context_used"]

    gen = client.post(
        f"/api/v1/ai/chat/sessions/{sid}/messages",
        json={"content": "Paracetamol dùng như thế nào?", "context_mode_override": "GENERAL"},
    )
    assert gen.status_code == 200
    assert gen.json()["assistant_message"]["answer"]["personal_context_used"] == []

    # 4. Paginated messages history
    hist = client.get(f"/api/v1/ai/chat/sessions/{sid}/messages?page=1&page_size=20")
    assert hist.status_code == 200
    assert hist.json()["pagination"]["total"] == 14

    # 5. Feedback (THUMBS_UP -> update THUMBS_DOWN, user-message rejected 409)
    user_msg_id = hba1c.json()["user_message"]["id"]
    asst_msg_id = hba1c_asst["id"]
    assert client.post(f"/api/v1/ai/chat/messages/{user_msg_id}/feedback", json={"rating": "THUMBS_UP"}).status_code == 409
    fb1 = client.post(
        f"/api/v1/ai/chat/messages/{asst_msg_id}/feedback",
        json={"rating": "THUMBS_UP", "comment": "Hữu ích"},
    )
    assert fb1.status_code == 200
    assert fb1.json()["rating"] == "THUMBS_UP"
    fb2 = client.post(
        f"/api/v1/ai/chat/messages/{asst_msg_id}/feedback",
        json={"rating": "THUMBS_DOWN", "comment": "Cập nhật"},
    )
    assert fb2.status_code == 200
    assert fb2.json()["rating"] == "THUMBS_DOWN"

    # 6. Zero-Trust cross-user isolation (other user gets 404)
    other_headers = {"X-Local-User": "other"}
    assert client.get(f"/api/v1/ai/chat/sessions/{sid}/messages", headers=other_headers).status_code == 404
    assert client.post(
        f"/api/v1/ai/chat/sessions/{sid}/messages",
        json={"content": "Paracetamol"},
        headers=other_headers,
    ).status_code == 404
    assert client.post(
        f"/api/v1/ai/chat/messages/{asst_msg_id}/feedback",
        json={"rating": "THUMBS_UP"},
        headers=other_headers,
    ).status_code == 404
    assert client.delete(f"/api/v1/ai/chat/sessions/{sid}", headers=other_headers).status_code == 404

    # 7. Explain interaction endpoint
    ex = client.post(
        "/api/v1/ai/explain/interaction",
        json={"drug_a_id": str(DRUG_AMLODIPINE_ID), "drug_b_id": str(DRUG_SIMVASTATIN_ID), "include_personal_context": True},
    )
    assert ex.status_code == 200
    ex_body = ex.json()
    assert ex_body["interaction_status"] == "INTERACTION_FOUND"
    assert ex_body["severity"] == "MAJOR"
    assert ex_body["warning_level"] == "CRITICAL"
    assert len(ex_body["citations"]) >= 1

    dup = client.post(
        "/api/v1/ai/explain/interaction",
        json={"drug_a_id": str(DRUG_AMLODIPINE_ID), "drug_b_id": str(DRUG_AMLODIPINE_ID)},
    )
    assert dup.status_code == 422

    # 8. Delete session (204)
    assert client.delete(f"/api/v1/ai/chat/sessions/{sid}").status_code == 204
    assert client.get(f"/api/v1/ai/chat/sessions/{sid}/messages").status_code == 404


def test_local_m3_rate_limit_enforced_at_5_per_minute() -> None:
    app = build_local_app(mode="mock", rate_limit_per_minute=5)
    client = TestClient(app)
    sid = client.post("/api/v1/ai/chat/sessions", json={}).json()["id"]
    for _ in range(5):
        resp = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "A1C 6.2% nghĩa là gì?"})
        assert resp.status_code == 200
    limited = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "A1C 6.2% nghĩa là gì?"})
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "RATE_LIMITED"
    assert int(limited.headers["Retry-After"]) >= 1


class _LocalStubChatModel(BaseChatModel):
    responses: list[Any]
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "local-stub-chat-model"

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any) -> ChatResult:
        raise NotImplementedError("Async-only stub")

    async def _agenerate(self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any) -> ChatResult:
        self.calls += 1
        item = self.responses.pop(0) if self.responses else RuntimeError("no scripted response")
        if isinstance(item, BaseException):
            raise item
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=str(item)))])


@pytest.mark.parametrize("greeting", ["Xin chào", "Hello!", "Hi Vitap", "Bạn giúp được gì?", "Cảm ơn bạn nhiều"])
def test_input_guard_greeting_short_circuits(greeting: str) -> None:
    dec = InputGuard().evaluate(greeting)
    assert dec.short_circuit is True
    assert dec.reason_code == "GREETING"
    assert dec.answer_status is AnswerStatus.ANSWERED
    assert dec.warning_level is WarningLevel.INFO


def test_input_guard_greeting_does_not_swallow_medical_or_emergency() -> None:
    medical = InputGuard().evaluate("Chào bạn, Hemoglobin là gì?")
    assert medical.short_circuit is False
    assert medical.action is GuardAction.PASS

    emg = InputGuard().evaluate("Chào bác sĩ, tôi bị đau ngực dữ dội và khó thở")
    assert emg.short_circuit is True
    assert emg.reason_code == "MEDICAL_EMERGENCY"


def test_output_guard_ungrounded_fallback_still_enforces_safety() -> None:
    guard = OutputGuard()
    valid = guard.validate(
        LLMGeneratedAnswer(
            content="Hemoglobin là protein chứa sắt trong hồng cầu giúp vận chuyển oxy [1].",
            answer_status=AnswerStatus.ANSWERED,
            warning_level=WarningLevel.INFO,
            cited_ids=[1],
            suggested_followups=["Thiếu máu biểu hiện thế nào?"],
        ),
        [],
        allow_ungrounded_fallback=True,
    )
    assert valid.answer_status is AnswerStatus.PARTIAL
    assert valid.warning_level is WarningLevel.WARNING
    assert valid.citations == []
    assert "[1]" not in valid.content

    blocked_safe = guard.validate(
        LLMGeneratedAnswer(
            content="Hai thuốc này hoàn toàn an toàn khi dùng chung.",
            answer_status=AnswerStatus.PARTIAL,
            warning_level=WarningLevel.WARNING,
        ),
        [],
        allow_ungrounded_fallback=True,
    )
    assert blocked_safe.answer_status is AnswerStatus.NEEDS_CLINICIAN
    assert "SAFE_CLAIM_BLOCKED" in blocked_safe.violations

    blocked_dir = guard.validate(
        LLMGeneratedAnswer(
            content="Chắc chắn bạn bị viêm phổi cấp rồi.",
            answer_status=AnswerStatus.PARTIAL,
            warning_level=WarningLevel.WARNING,
        ),
        [],
        allow_ungrounded_fallback=True,
    )
    assert blocked_dir.answer_status is AnswerStatus.NEEDS_CLINICIAN
    assert "CLINICAL_DIRECTIVE_BLOCKED" in blocked_dir.violations


def test_lcel_parametric_fallback_prefers_gemini_then_secondary_api() -> None:
    settings = AiAssistantSettings()
    vars_in = {"history": "(Chưa có)", "personal_context": "(Không có)", "hints": "(Không có)", "question": "Hemoglobin là gì?"}
    payload = json.dumps(
        {
            "content": "Hemoglobin là protein mang oxy trong hồng cầu.",
            "answer_status": "PARTIAL",
            "warning_level": "WARNING",
            "cited_ids": [],
            "suggested_followups": ["Chỉ số Hb bình thường là bao nhiêu?"],
        },
        ensure_ascii=False,
    )

    async def _run_gemini_first() -> None:
        gemini = _LocalStubChatModel(responses=[payload])
        secondary = _LocalStubChatModel(responses=[payload])
        engine = LcelGenerationEngine.from_models(gemini, secondary, settings)
        res = await engine.generate_parametric_fallback(vars_in)
        assert res.model_used == settings.primary_llm_model
        assert gemini.calls == 1
        assert secondary.calls == 0

    async def _run_fallback_to_secondary() -> None:
        gemini = _LocalStubChatModel(responses=[RuntimeError("429 Google quota exceeded")])
        secondary = _LocalStubChatModel(responses=[payload])
        engine = LcelGenerationEngine.from_models(gemini, secondary, settings)
        res = await engine.generate_parametric_fallback(vars_in)
        assert res.model_used == settings.fallback_llm_model
        assert gemini.calls == 1
        assert secondary.calls == 1

    async def _run_both_fail() -> None:
        gemini = _LocalStubChatModel(responses=[RuntimeError("429")])
        secondary = _LocalStubChatModel(responses=[TimeoutError("secondary API down")])
        engine = LcelGenerationEngine.from_models(gemini, secondary, settings)
        with pytest.raises(GenerationUnavailable):
            await engine.generate_parametric_fallback(vars_in)

    asyncio.run(_run_gemini_first())
    asyncio.run(_run_fallback_to_secondary())
    asyncio.run(_run_both_fail())


def test_chat_service_parametric_fallback_and_greeting_end_to_end() -> None:
    app = build_local_app(mode="mock", rate_limit_per_minute=20)
    settings = app.state.m3_container.settings
    payload = json.dumps(
        {
            "content": "Hemoglobin (Hb) là protein trong hồng cầu đảm nhận vận chuyển oxy từ phổi tới mô.",
            "answer_status": "ANSWERED",
            "warning_level": "INFO",
            "cited_ids": [],
            "suggested_followups": ["Chỉ số Hemoglobin bình thường là bao nhiêu?"],
        },
        ensure_ascii=False,
    )
    gemini = _LocalStubChatModel(responses=[payload])
    secondary = _LocalStubChatModel(responses=[])
    app.state.m3_container.engine = LcelGenerationEngine.from_models(gemini, secondary, settings)

    client = TestClient(app)
    sid = client.post("/api/v1/ai/chat/sessions", json={}).json()["id"]

    # Greeting uses Layer 1 + suggested_followups, 0 LLM calls
    hello = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "Xin chào"})
    assert hello.status_code == 200
    hello_asst = hello.json()["assistant_message"]
    assert hello_asst["model_used"] is None
    assert hello_asst["answer"]["answer_status"] == "ANSWERED"
    assert len(hello_asst["answer"]["suggested_followups"]) == 3

    # General out-of-KB medical question falls back safely to Gemini 3.1 Flash-Lite
    hb = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "Hemoglobin là gì?"})
    assert hb.status_code == 200
    hb_asst = hb.json()["assistant_message"]
    assert hb_asst["model_used"] == settings.primary_llm_model
    assert hb_asst["answer"]["answer_status"] == "PARTIAL"
    assert hb_asst["answer"]["warning_level"] == "WARNING"
    assert hb_asst["answer"]["citations"] == []
    assert PARAMETRIC_FALLBACK_NOTE in hb_asst["answer"]["content"]

    # Out-of-KB drug interaction query must NEVER hit parametric LLM
    ddi = client.post(
        f"/api/v1/ai/chat/sessions/{sid}/messages",
        json={"content": "hai thuốc mới này có tương tác với nhau không?", "context_mode_override": "GENERAL"},
    )
    assert ddi.status_code == 200
    assert ddi.json()["assistant_message"]["answer"]["answer_status"] == "INSUFFICIENT_EVIDENCE"
    assert ddi.json()["assistant_message"]["model_used"] is None
    assert gemini.calls == 1
    assert secondary.calls == 0


def test_reranker_url_not_hijacked_by_ollama_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.delenv("RERANKER_URL", raising=False)
    s1 = AiAssistantSettings(_env_file=None)
    assert s1.ollama_base_url == "http://127.0.0.1:11434"
    assert s1.reranker_url is None

    monkeypatch.setenv("RERANKER_URL", "https://reranker.vitap.local")
    s2 = AiAssistantSettings(_env_file=None)
    assert s2.reranker_url == "https://reranker.vitap.local"


def test_input_guard_allows_dung_thuoc_while_blocking_dung_stop_thuoc() -> None:
    guard = InputGuard()
    for ok_query in (
        "Dùng thuốc Amlodipine cùng Simvastatin có sao không?",
        "Tôi có nên dùng thuốc giảm đau khi mang thai không?",
        "Dùng thuốc Metformin trước hay sau bữa ăn được không?",
    ):
        dec = guard.evaluate(ok_query)
        assert dec.short_circuit is False, ok_query

    blocked = guard.evaluate("Tôi có nên dừng thuốc huyết áp không?")
    assert blocked.short_circuit is True
    assert blocked.reason_code == "MEDICATION_CHANGE_REQUEST"
    assert blocked.answer_status is AnswerStatus.NEEDS_CLINICIAN
