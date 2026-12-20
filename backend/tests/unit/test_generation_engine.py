"""Unit tests cho Lớp 2 LcelGenerationEngine – Milestone 1 (Technical Design §7.1, §7.2, §11.3)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.modules.ai_assistant.config import AiAssistantSettings
from app.modules.ai_assistant.enums import AnswerStatus, WarningLevel
from app.modules.ai_assistant.rag.generation.lcel_chain import (
    GenerationUnavailable,
    LcelGenerationEngine,
    OpenAICompatibleChatModel,
    build_default_engine,
)


class _FakeChatModel(BaseChatModel):
    responses: list[Any]
    calls: int = 0
    delay_s: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "fake-chat-model"

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any) -> ChatResult:
        raise NotImplementedError("Async-only fake")

    async def _agenerate(self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any) -> ChatResult:
        self.calls += 1
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        item = self.responses.pop(0) if self.responses else RuntimeError("no scripted response")
        if isinstance(item, BaseException):
            raise item
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=str(item)))])


def _chat_vars(question: str = "A1C là gì?") -> dict[str, Any]:
    return {
        "history": "Không có",
        "personal_context": "Không áp dụng (GENERAL)",
        "interaction_result": "Không có",
        "evidence": "[1] MedlinePlus: A1C là xét nghiệm đường huyết trung bình 2-3 tháng.",
        "hints": "NONE",
        "question": question,
    }


def _explain_vars() -> dict[str, Any]:
    return {
        "personal_context": "Không áp dụng",
        "interaction_result": "Warfarin + Aspirin: MAJOR",
        "evidence": "[1] DDInter: Tăng nguy cơ xuất huyết.",
    }


VALID_CHAT_JSON = (
    '{"content": "A1C đo đường huyết trung bình [1].", '
    '"answer_status": "ANSWERED", '
    '"warning_level": "INFO", '
    '"cited_ids": [1], '
    '"suggested_followups": ["Ngưỡng A1C bình thường là bao nhiêu?"]}'
)

VALID_EXPLAIN_JSON = (
    '{"explanation": "Dùng chung hai thuốc này làm tăng nguy cơ chảy máu [1].", '
    '"clinical_management": "Tham vấn bác sĩ trước khi phối hợp.", '
    '"cited_ids": [1]}'
)


def _settings(primary_timeout: float = 1.0, fallback_timeout: float = 1.0) -> AiAssistantSettings:
    return AiAssistantSettings(
        primary_llm_model="gemini-3.1-flash-lite",
        fallback_llm_model="llama-3.3-70b-versatile",
        primary_llm_timeout_s=primary_timeout,
        fallback_llm_timeout_s=fallback_timeout,
    )


def test_primary_success_does_not_call_fallback() -> None:
    primary = _FakeChatModel(responses=[VALID_CHAT_JSON])
    fallback = _FakeChatModel(responses=[VALID_CHAT_JSON])
    engine = LcelGenerationEngine.from_models(primary, fallback, _settings())

    res = asyncio.run(engine.generate("chat", _chat_vars()))
    assert res.model_used == "gemini-3.1-flash-lite"
    assert res.parsed.answer_status is AnswerStatus.ANSWERED
    assert res.parsed.warning_level is WarningLevel.INFO
    assert primary.calls == 1
    assert fallback.calls == 0


@pytest.mark.parametrize(
    "primary_failure",
    [
        RuntimeError("429 Quota Exceeded"),
        ValueError("503 Service Unavailable"),
        "",
        "not valid json at all",
    ],
)
def test_one_way_fallback_to_secondary_api_on_primary_failure(primary_failure: Any) -> None:
    primary = _FakeChatModel(responses=[primary_failure])
    fallback = _FakeChatModel(responses=[VALID_CHAT_JSON])
    engine = LcelGenerationEngine.from_models(primary, fallback, _settings())

    res = asyncio.run(engine.generate("chat", _chat_vars()))
    assert res.model_used == "llama-3.3-70b-versatile"
    assert res.parsed.cited_ids == [1]
    assert primary.calls == 1
    assert fallback.calls == 1


def test_one_way_fallback_on_primary_timeout() -> None:
    primary = _FakeChatModel(responses=[VALID_CHAT_JSON], delay_s=0.30)
    fallback = _FakeChatModel(responses=[VALID_CHAT_JSON])
    engine = LcelGenerationEngine.from_models(primary, fallback, _settings(primary_timeout=0.05))

    res = asyncio.run(engine.generate("chat", _chat_vars()))
    assert res.model_used == "llama-3.3-70b-versatile"
    assert primary.calls == 1
    assert fallback.calls == 1


def test_both_routes_fail_raises_generation_unavailable_without_looping() -> None:
    primary = _FakeChatModel(responses=[RuntimeError("429"), VALID_CHAT_JSON])
    fallback = _FakeChatModel(responses=[RuntimeError("Fallback API timeout")])
    engine = LcelGenerationEngine.from_models(primary, fallback, _settings())

    with pytest.raises(GenerationUnavailable):
        asyncio.run(engine.generate("chat", _chat_vars()))

    # Strict one-way: primary called once, fallback called once, never loops back to primary
    assert primary.calls == 1
    assert fallback.calls == 1


def test_explain_kind_parses_llm_explain_answer() -> None:
    primary = _FakeChatModel(responses=[RuntimeError("500")])
    fallback = _FakeChatModel(responses=[VALID_EXPLAIN_JSON])
    engine = LcelGenerationEngine.from_models(primary, fallback, _settings())

    res = asyncio.run(engine.generate("explain", _explain_vars()))
    assert res.model_used == "llama-3.3-70b-versatile"
    assert "chảy máu" in res.parsed.explanation
    assert res.parsed.cited_ids == [1]


def test_openai_compatible_chat_model_calls_chat_completions() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": VALID_CHAT_JSON}}]},
        )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            model = OpenAICompatibleChatModel(
                base_url="https://api.groq.com/openai/v1",
                api_key="test-groq-key",
                model="llama-3.3-70b-versatile",
                temperature=0.1,
                timeout_s=10.0,
                client=http_client,
            )
            res = await model.ainvoke([SystemMessage(content="sys"), HumanMessage(content="A1C là gì?")])
            assert json.loads(str(res.content))["answer_status"] == "ANSWERED"

    asyncio.run(_run())
    assert captured["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert captured["auth"] == "Bearer test-groq-key"
    assert captured["body"]["model"] == "llama-3.3-70b-versatile"
    assert captured["body"]["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "A1C là gì?"},
    ]


def test_three_stage_one_way_fallback_uses_backup_gemini_before_secondary_api() -> None:
    primary = _FakeChatModel(responses=[RuntimeError("429 key1")])
    backup = _FakeChatModel(responses=[VALID_CHAT_JSON])
    fallback = _FakeChatModel(responses=[VALID_CHAT_JSON])
    engine = LcelGenerationEngine.from_models(primary, fallback, _settings(), primary_backup_llm=backup)

    res = asyncio.run(engine.generate("chat", _chat_vars()))
    assert res.model_used == "gemini-3.1-flash-lite-fallback"
    assert primary.calls == 1
    assert backup.calls == 1
    assert fallback.calls == 0

    primary2 = _FakeChatModel(responses=[RuntimeError("429 key1")])
    backup2 = _FakeChatModel(responses=[RuntimeError("429 key2")])
    fallback2 = _FakeChatModel(responses=[VALID_CHAT_JSON])
    engine2 = LcelGenerationEngine.from_models(primary2, fallback2, _settings(), primary_backup_llm=backup2)

    res2 = asyncio.run(engine2.generate("chat", _chat_vars()))
    assert res2.model_used == "llama-3.3-70b-versatile"
    assert primary2.calls == 1
    assert backup2.calls == 1
    assert fallback2.calls == 1


def test_build_default_engine_supports_fallback_only_without_gemini_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY_FALL_BACK", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY_FALLBACK", raising=False)
    settings = AiAssistantSettings(
        _env_file=None,
        fallback_llm_api_key="test-groq-key",
        fallback_llm_model="llama-3.3-70b-versatile",
    )
    engine = build_default_engine(settings)
    assert isinstance(engine.primary.llm, OpenAICompatibleChatModel)
    assert engine.primary.name == "llama-3.3-70b-versatile"
    assert engine.primary_backup is None
    assert engine.fallback is None


def test_lcel_error_logging_records_status_and_cause_without_leaking_keys(caplog: pytest.LogCaptureFixture) -> None:
    class _CauseWithCode(Exception):
        def __init__(self, code: int) -> None:
            super().__init__("sensitive internal cause payload")
            self.code = code

    secret_url = "https://secret.test/?key=AIzaSySecretKey123"
    req = httpx.Request("POST", secret_url)
    resp = httpx.Response(429, request=req)
    http_err = httpx.HTTPStatusError(f"429 Too Many Requests for url {secret_url}", request=req, response=resp)

    try:
        try:
            raise _CauseWithCode(503)
        except _CauseWithCode as cause:
            raise RuntimeError("failed key=sk-secret-456") from cause
    except RuntimeError as exc:
        wrapped_err = exc

    primary = _FakeChatModel(responses=[http_err])
    fallback = _FakeChatModel(responses=[wrapped_err])
    engine = LcelGenerationEngine.from_models(primary, fallback, _settings())

    with caplog.at_level(logging.WARNING, logger="app.modules.ai_assistant.rag.generation.lcel_chain"):
        with pytest.raises(GenerationUnavailable):
            asyncio.run(engine.generate("chat", _chat_vars()))

    log_text = caplog.text
    assert "status=429" in log_text
    assert "code=503" in log_text
    assert "AIzaSySecretKey123" not in log_text
    assert "sk-secret-456" not in log_text
    assert "https://secret.test" not in log_text


def test_lcel_error_logging_walks_multi_hop_causes_without_leaking_secrets(caplog: pytest.LogCaptureFixture) -> None:
    class _DeepCause(Exception):
        def __init__(self, code: int) -> None:
            super().__init__("deep secret Bearer super-secret-token")
            self.code = code

    class _MiddleWrapper(Exception):
        pass

    try:
        try:
            try:
                raise _DeepCause(503)
            except _DeepCause as deep:
                raise _MiddleWrapper("middle wrapper secret=mid-key-789") from deep
        except _MiddleWrapper as mid:
            raise RuntimeError("outer wrapper secret=out-key-000") from mid
    except RuntimeError as outer:
        nested_err = outer

    primary = _FakeChatModel(responses=[nested_err])
    engine = LcelGenerationEngine.from_models(primary, None, _settings())

    with caplog.at_level(logging.WARNING, logger="app.modules.ai_assistant.rag.generation.lcel_chain"):
        with pytest.raises(GenerationUnavailable):
            asyncio.run(engine.generate("chat", _chat_vars()))

    log_text = caplog.text
    assert "code=503" in log_text
    assert "super-secret-token" not in log_text
    assert "mid-key-789" not in log_text
    assert "out-key-000" not in log_text
