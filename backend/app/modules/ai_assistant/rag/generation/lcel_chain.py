"""Tầng sinh câu trả lời — LangChain LCEL, Gemini 3.1 Flash-Lite (primary) → OpenAI-compatible API (fallback) MỘT CHIỀU."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Generic, Literal, TypeVar

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.output_parsers import PydanticOutputParser, StrOutputParser
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, PrivateAttr

from ...config import AiAssistantSettings
from ...prompts import load_prompt
from ...schemas.llm_output import LLMExplainAnswer, LLMGeneratedAnswer

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

DEFAULT_FALLBACK_BASE_URL = "https://api.groq.com/openai/v1"

CHAT_HUMAN_TEMPLATE = """<conversation_history>
{history}
</conversation_history>

<personal_health_context>
{personal_context}
</personal_health_context>

<drug_interaction_result>
{interaction_result}
</drug_interaction_result>

<retrieved_evidence>
{evidence}
</retrieved_evidence>

<request_hints>
{hints}
</request_hints>

<user_question>
{question}
</user_question>

{format_instructions}"""

EXPLAIN_HUMAN_TEMPLATE = """<personal_health_context>
{personal_context}
</personal_health_context>

<drug_interaction_result>
{interaction_result}
</drug_interaction_result>

<retrieved_evidence>
{evidence}
</retrieved_evidence>

{format_instructions}"""

PARAMETRIC_SYSTEM_PROMPT = """Bạn là Trợ lý Thông tin Y tế VitaP. Kho tri thức VitaP hiện chưa có tài liệu đối chiếu trực tiếp cho câu hỏi này.
Quy tắc bắt buộc:
- Chỉ trả lời bằng kiến thức y khoa tổng quát khách quan, ngắn gọn, dễ hiểu bằng tiếng Việt.
- KHÔNG chẩn đoán khẳng định bệnh, KHÔNG kê đơn, KHÔNG đưa liều lượng thuốc cụ thể (mg, ml, số viên/ngày) khi chưa có tài liệu đối chiếu, KHÔNG khuyên tự ý tăng/giảm/ngưng thuốc, KHÔNG khẳng định dùng chung thuốc là an toàn.
- Đặt answer_status = "PARTIAL" (hoặc "NEEDS_CLINICIAN" nếu người dùng hỏi chẩn đoán bệnh), warning_level = "WARNING", cited_ids = [] (vì chưa có nguồn đối chiếu nội bộ).
- Nếu câu hỏi quá mơ hồ, ngoài phạm vi y tế, hoặc bạn không chắc chắn: đặt answer_status = "INSUFFICIENT_EVIDENCE", warning_level = "INFO", cited_ids = [].
- Gợi ý tối đa 3 câu hỏi tiếp theo ngắn gọn bằng tiếng Việt trong suggested_followups."""

PARAMETRIC_HUMAN_TEMPLATE = """<conversation_history>
{history}
</conversation_history>

<personal_health_context>
{personal_context}
</personal_health_context>

<request_hints>
{hints}
</request_hints>

<user_question>
{question}
</user_question>

{format_instructions}"""


class GenerationUnavailable(Exception):
    """Cả tuyến LLM chính và dự phòng đều không trả được kết quả hợp lệ → graceful abstention."""


def _message_role(msg: BaseMessage) -> str:
    if isinstance(msg, SystemMessage):
        return "system"
    if isinstance(msg, HumanMessage):
        return "user"
    if isinstance(msg, AIMessage):
        return "assistant"
    return {"system": "system", "human": "user", "ai": "assistant"}.get(msg.type, "user")


class OpenAICompatibleChatModel(BaseChatModel):
    """Client OpenAI-compatible nhẹ qua httpx (Groq, OpenRouter, DeepSeek) cho tuyến dự phòng khi Google lỗi."""

    base_url: str
    api_key: str
    model: str
    temperature: float = 0.1
    timeout_s: float = 20.0
    client: Any = None
    _owned_client: httpx.AsyncClient | None = PrivateAttr(default=None)
    _owned_loop: asyncio.AbstractEventLoop | None = PrivateAttr(default=None)

    def _get_client(self) -> httpx.AsyncClient:
        if self.client is not None:
            return self.client
        loop = asyncio.get_running_loop()
        if self._owned_client is None or self._owned_client.is_closed or self._owned_loop is not loop:
            self._owned_client = httpx.AsyncClient(timeout=self.timeout_s)
            self._owned_loop = loop
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
        self._owned_client = None
        self._owned_loop = None

    @property
    def _llm_type(self) -> str:
        return "openai-compatible-chat"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise NotImplementedError("OpenAICompatibleChatModel supports async invocation only")

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        url = self.base_url.rstrip("/") + "/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": [{"role": _message_role(m), "content": str(m.content)} for m in messages],
        }
        if stop:
            payload["stop"] = stop
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        http_client = self._get_client()
        resp = await http_client.post(url, json=payload, headers=headers, timeout=self.timeout_s)
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("empty choices from OpenAI-compatible API")
        text = (choices[0].get("message") or {}).get("content") or ""
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=str(text)))])


@dataclass
class GenerationResult(Generic[T]):
    parsed: T
    model_used: str


@dataclass
class _Route:
    name: str
    llm: BaseChatModel
    timeout_s: float


def _extract_safe_error_tags(err: BaseException) -> list[str]:
    tags: list[str] = []
    resp = getattr(err, "response", None)
    status = getattr(resp, "status_code", None)
    if status is None:
        status = getattr(err, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        tags.append(f"status={status}")

    for attr in ("code", "grpc_status_code"):
        val = getattr(err, attr, None)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, int):
            tags.append(f"code={val}")
            break
        name = getattr(val, "name", None)
        if isinstance(name, str) and 0 < len(name) <= 32 and name.isascii() and name.replace("_", "").isalnum():
            tags.append(f"code={name}")
            break
        if isinstance(val, str) and 0 < len(val) <= 32 and val.isascii() and val.replace("_", "").isalnum():
            tags.append(f"code={val}")
            break

    errno = getattr(err, "errno", None)
    if isinstance(errno, int) and not isinstance(errno, bool):
        tags.append(f"errno={errno}")
    return tags


def _next_chained_error(err: BaseException) -> BaseException | None:
    if getattr(err, "__cause__", None) is not None:
        return err.__cause__
    if getattr(err, "__suppress_context__", False):
        return None
    return getattr(err, "__context__", None)


def _safe_error_summary(exc: Exception) -> str:
    """Format an exception summary using only class names and status/error codes (never str(exc), URLs, or keys)."""
    parts = _extract_safe_error_tags(exc)
    seen_ids: set[int] = {id(exc)}
    cur = _next_chained_error(exc)
    for _ in range(3):
        if cur is None or id(cur) in seen_ids:
            break
        seen_ids.add(id(cur))
        parts.append(f"cause={type(cur).__name__}")
        for tag in _extract_safe_error_tags(cur):
            if tag not in parts:
                parts.append(tag)
        cur = _next_chained_error(cur)
    name = type(exc).__name__
    return f"{name}({', '.join(parts)})" if parts else name


class LcelGenerationEngine:
    """Mỗi route là chain `prompt | llm | StrOutputParser`, parse Pydantic sau cùng để biết chính xác model nào đã trả lời."""

    def __init__(
        self,
        primary: _Route | None,
        fallback: _Route | None,
        *,
        primary_backup: _Route | None = None,
    ) -> None:
        self.primary, self.primary_backup, self.fallback = primary, primary_backup, fallback
        self._parsers: dict[str, PydanticOutputParser] = {
            "chat": PydanticOutputParser(pydantic_object=LLMGeneratedAnswer),
            "explain": PydanticOutputParser(pydantic_object=LLMExplainAnswer),
            "parametric": PydanticOutputParser(pydantic_object=LLMGeneratedAnswer),
        }
        self._prompts = {
            "chat": ChatPromptTemplate.from_messages([("system", load_prompt("system_v2.md")), ("human", CHAT_HUMAN_TEMPLATE)]),
            "explain": ChatPromptTemplate.from_messages(
                [("system", load_prompt("explain_ddi_v1.md")), ("human", EXPLAIN_HUMAN_TEMPLATE)]
            ),
            "parametric": ChatPromptTemplate.from_messages(
                [("system", PARAMETRIC_SYSTEM_PROMPT), ("human", PARAMETRIC_HUMAN_TEMPLATE)]
            ),
        }

    @classmethod
    def from_models(
        cls,
        primary_llm: BaseChatModel | None,
        fallback_llm: BaseChatModel | None,
        settings: AiAssistantSettings,
        *,
        primary_backup_llm: BaseChatModel | None = None,
    ) -> "LcelGenerationEngine":
        return cls(
            _Route(settings.primary_llm_model, primary_llm, settings.primary_llm_timeout_s) if primary_llm else None,
            _Route(settings.fallback_llm_model, fallback_llm, settings.fallback_llm_timeout_s) if fallback_llm else None,
            primary_backup=(
                _Route(f"{settings.primary_llm_model}-fallback", primary_backup_llm, settings.primary_llm_timeout_s)
                if primary_backup_llm
                else None
            ),
        )

    async def _invoke_routes(
        self, kind: Literal["chat", "explain", "parametric"], variables: dict[str, Any], routes: tuple[_Route | None, ...]
    ) -> GenerationResult[Any]:
        parser = self._parsers[kind]
        inputs = {**variables, "format_instructions": parser.get_format_instructions()}
        for route in routes:
            if route is None:
                continue
            try:
                chain = self._prompts[kind] | route.llm | StrOutputParser()
                raw = await asyncio.wait_for(chain.ainvoke(inputs), timeout=route.timeout_s)
                if not raw or not str(raw).strip():
                    raise ValueError("empty LLM response")
                return GenerationResult(parser.parse(str(raw)), route.name)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 429/5xx/timeout/rỗng/sai schema đều chuyển tuyến
                logger.warning("LLM route %s (%s) failed: %s", route.name, kind, _safe_error_summary(exc))
        raise GenerationUnavailable("all LLM routes failed")

    async def generate(self, kind: Literal["chat", "explain"], variables: dict[str, Any]) -> GenerationResult[Any]:
        # Strict one-way: Gemini primary → Gemini backup key → OpenAI-compatible fallback → raise.
        return await self._invoke_routes(kind, variables, (self.primary, self.primary_backup, self.fallback))

    async def generate_parametric_fallback(self, variables: dict[str, Any]) -> GenerationResult[LLMGeneratedAnswer]:
        # Khi kho tri thức chưa có tài liệu: ưu tiên Gemini 3.1 Flash-Lite (primary -> backup key), rồi mới tới tuyến dự phòng.
        return await self._invoke_routes("parametric", variables, (self.primary, self.primary_backup, self.fallback))


def build_default_engine(settings: AiAssistantSettings) -> LcelGenerationEngine:
    """Khởi tạo Gemini 3.1 Flash-Lite (primary + optional backup key) + OpenAI-compatible / Ollama fallback."""
    key = settings.gemini_api_key.get_secret_value().strip() if settings.gemini_api_key else ""
    backup_key = settings.gemini_api_key_fallback.get_secret_value().strip() if settings.gemini_api_key_fallback else ""
    primary_key = key or backup_key

    fallback: BaseChatModel | None = None
    fb_key = settings.fallback_llm_api_key.get_secret_value().strip() if settings.fallback_llm_api_key else ""
    if fb_key:
        fallback = OpenAICompatibleChatModel(
            base_url=settings.fallback_llm_base_url or DEFAULT_FALLBACK_BASE_URL,
            api_key=fb_key,
            model=settings.fallback_llm_model,
            temperature=settings.llm_temperature,
            timeout_s=settings.fallback_llm_timeout_s,
        )
    elif not settings.use_mock_ai and settings.kaggle_medgemma_ngrok_url:
        from langchain_ollama import ChatOllama

        fallback = ChatOllama(
            base_url=settings.kaggle_medgemma_ngrok_url,
            model=settings.fallback_llm_model,
            temperature=settings.llm_temperature,
            client_kwargs={"timeout": settings.fallback_llm_timeout_s, "headers": {"ngrok-skip-browser-warning": "true"}},
        )

    if not primary_key:
        if fallback is not None:
            return LcelGenerationEngine(_Route(settings.fallback_llm_model, fallback, settings.fallback_llm_timeout_s), None)
        if settings.use_mock_ai:
            return LcelGenerationEngine(None, None)
        raise ValueError("Cần cấu hình ít nhất một API key LLM (GEMINI_API_KEY, GEMINI_API_KEY_FALL_BACK hoặc FALLBACK_LLM_API_KEY).")

    from langchain_google_genai import ChatGoogleGenerativeAI

    has_backup = bool(backup_key and key and backup_key != key)
    primary = ChatGoogleGenerativeAI(
        model=settings.primary_llm_model,
        temperature=settings.llm_temperature,
        max_retries=0 if (has_backup or fallback is not None) else 2,
        google_api_key=primary_key,
    )
    primary_backup = None
    if has_backup:
        primary_backup = ChatGoogleGenerativeAI(
            model=settings.primary_llm_model,
            temperature=settings.llm_temperature,
            max_retries=0 if fallback is not None else 2,
            google_api_key=backup_key,
        )
    return LcelGenerationEngine.from_models(primary, fallback, settings, primary_backup_llm=primary_backup)
