"""Standalone local runner for VitaP Module 3 (AI Health Assistant).

Mounts the real M3 router (`create_ai_assistant_router`) on a standalone FastAPI app with
in-memory storage, seeded medical knowledge chunks, and mock M1/M2/LLM adapters so M3 can be
verified end-to-end locally without modifying `app/main.py` or requiring PostgreSQL/Docker.

Usage:
    vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py --demo
    vitap/backend/.venv/bin/python vitap/backend/sandbox/vt4_ai_lab/run_m3_local.py --serve --port 8001
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal, Sequence
from uuid import UUID, uuid4, uuid5

from dotenv import dotenv_values
from fastapi import FastAPI, Header
from fastapi.responses import HTMLResponse
from pydantic import SecretStr

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.modules.ai_assistant.router as m3_router_mod  # noqa: E402
import app.modules.ai_assistant.services.chat_service as m3_chat_service_mod  # noqa: E402
from app.modules.ai_assistant.config import AiAssistantSettings  # noqa: E402
from app.modules.ai_assistant.container import build_container  # noqa: E402
from app.modules.ai_assistant.domain import AnswerOutcome, RetrievedChunk  # noqa: E402
from app.modules.ai_assistant.enums import AnswerStatus, ContextMode, MessageRole, PersonalContextSection, WarningLevel  # noqa: E402
from app.modules.ai_assistant.errors import auth_required, register_exception_handlers  # noqa: E402
from app.modules.ai_assistant.integration import (  # noqa: E402
    AllergyData,
    ConditionData,
    DrugResolution,
    DrugSelection,
    DrugSummary,
    Finding,
    InteractionReport,
    MedicationData,
    PairResult,
    ProfileData,
    RawHealthContext,
    ReportSummary,
    SourceRef,
    VitalData,
)
from app.modules.ai_assistant.models import AiFeedback, ChatMessage, ChatSession, utcnow  # noqa: E402
from app.modules.ai_assistant.rag.embeddings.ollama_nomic import EmbeddingsPort  # noqa: E402
from app.modules.ai_assistant.rag.generation.lcel_chain import (  # noqa: E402
    GenerationResult,
    GenerationUnavailable,
    LcelGenerationEngine,
    build_default_engine,
)
from app.modules.ai_assistant.rag.guards.text_utils import fold  # noqa: E402
from app.modules.ai_assistant.rag.reranking.bge_client import RerankerPort  # noqa: E402
from app.modules.ai_assistant.rag.retrieval import KnowledgeRetriever  # noqa: E402
from app.modules.ai_assistant.repositories.chat_repo import ChatRepository as RealChatRepository, CitationRow, MessageView  # noqa: E402
from app.modules.ai_assistant.router import create_ai_assistant_router  # noqa: E402
from app.modules.ai_assistant.schemas.llm_output import LLMExplainAnswer, LLMGeneratedAnswer  # noqa: E402

_REAL_CHAT_REPOSITORY = getattr(m3_router_mod, "_REAL_CHAT_REPOSITORY", RealChatRepository)
m3_router_mod._REAL_CHAT_REPOSITORY = _REAL_CHAT_REPOSITORY

OWNER_USER_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_USER_ID = UUID("22222222-2222-4222-8222-222222222222")
GUEST_USER_ID = UUID("33333333-3333-4333-8333-333333333333")
NO_CONSENT_USER_ID = UUID("44444444-4444-4444-8444-444444444444")

DRUG_PARACETAMOL_ID = UUID("aaaaaaaa-0001-4000-8000-000000000001")
DRUG_IBUPROFEN_ID = UUID("aaaaaaaa-0002-4000-8000-000000000002")
DRUG_AMLODIPINE_ID = UUID("aaaaaaaa-0003-4000-8000-000000000003")
DRUG_SIMVASTATIN_ID = UUID("aaaaaaaa-0004-4000-8000-000000000004")
DRUG_DEXTROMETHORPHAN_ID = UUID("aaaaaaaa-0005-4000-8000-000000000005")
DRUG_METFORMIN_ID = UUID("aaaaaaaa-0006-4000-8000-000000000006")

_DEMO_DRUGS: dict[UUID, DrugSummary] = {
    DRUG_PARACETAMOL_ID: DrugSummary(DRUG_PARACETAMOL_ID, "Paracetamol", ("Paracetamol",)),
    DRUG_IBUPROFEN_ID: DrugSummary(DRUG_IBUPROFEN_ID, "Ibuprofen", ("Ibuprofen",)),
    DRUG_AMLODIPINE_ID: DrugSummary(DRUG_AMLODIPINE_ID, "Amlodipine", ("Amlodipine",)),
    DRUG_SIMVASTATIN_ID: DrugSummary(DRUG_SIMVASTATIN_ID, "Simvastatin", ("Simvastatin",)),
    DRUG_DEXTROMETHORPHAN_ID: DrugSummary(DRUG_DEXTROMETHORPHAN_ID, "Dextromethorphan", ("Dextromethorphan",)),
    DRUG_METFORMIN_ID: DrugSummary(DRUG_METFORMIN_ID, "Metformin", ("Metformin",)),
}

_NAME_TO_DRUG_ID: dict[str, UUID] = {
    "paracetamol": DRUG_PARACETAMOL_ID,
    "acetaminophen": DRUG_PARACETAMOL_ID,
    "ibuprofen": DRUG_IBUPROFEN_ID,
    "amlodipine": DRUG_AMLODIPINE_ID,
    "simvastatin": DRUG_SIMVASTATIN_ID,
    "dextromethorphan": DRUG_DEXTROMETHORPHAN_ID,
    "metformin": DRUG_METFORMIN_ID,
}

_SEED_NS = UUID("55555555-5555-4555-8555-555555555555")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class LocalPrincipal:
    user_id: UUID
    is_guest: bool = False


class InMemoryChatStore:
    """Per-app isolated in-memory storage replacing PostgreSQL chat tables."""

    def __init__(self, consented_users: set[UUID] | None = None) -> None:
        self.consented_users: set[UUID] = consented_users if consented_users is not None else {OWNER_USER_ID, OTHER_USER_ID}
        self.sessions: dict[UUID, ChatSession] = {}
        self.messages: dict[UUID, list[ChatMessage]] = {}
        self.citations: dict[UUID, list[CitationRow]] = {}
        self.feedbacks: dict[tuple[UUID, UUID], AiFeedback] = {}


class _NoopAsyncSession:
    """Minimal AsyncSession lookalike carrying a reference to `InMemoryChatStore`."""

    def __init__(self, store: InMemoryChatStore) -> None:
        self.store = store

    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    @asynccontextmanager
    async def begin_nested(self):
        yield


class InMemoryChatRepository:
    """Drop-in async replacement for `ChatRepository` backed by `InMemoryChatStore`."""

    def __init__(self, store: InMemoryChatStore) -> None:
        self.store = store

    async def has_active_ai_consent(self, user_id: UUID) -> bool:
        return user_id in self.store.consented_users

    async def create_session(self, user_id: UUID, title: str | None, mode: ContextMode) -> ChatSession:
        now = utcnow()
        chat = ChatSession(
            id=uuid4(),
            user_id=user_id,
            title=title or None,
            context_mode=mode.value,
            created_at=now,
            updated_at=now,
        )
        self.store.sessions[chat.id] = chat
        self.store.messages[chat.id] = []
        return chat

    async def get_session(self, user_id: UUID, session_id: UUID) -> ChatSession | None:
        chat = self.store.sessions.get(session_id)
        if chat is None or chat.user_id != user_id:
            return None
        return chat

    async def list_sessions(self, user_id: UUID, page: int, page_size: int) -> tuple[list[ChatSession], int]:
        owned = [s for s in self.store.sessions.values() if s.user_id == user_id]
        owned.sort(key=lambda s: (s.updated_at, s.id), reverse=True)
        start = (page - 1) * page_size
        return owned[start : start + page_size], len(owned)

    async def delete_session(self, user_id: UUID, session_id: UUID) -> bool:
        chat = await self.get_session(user_id, session_id)
        if chat is None:
            return False
        msgs = self.store.messages.pop(session_id, [])
        msg_ids = {m.id for m in msgs}
        for mid in msg_ids:
            self.store.citations.pop(mid, None)
        for key in [k for k in self.store.feedbacks if k[0] in msg_ids]:
            self.store.feedbacks.pop(key, None)
        self.store.sessions.pop(session_id, None)
        return True

    async def recent_messages(self, session_id: UUID, limit: int) -> list[ChatMessage]:
        visible = [
            m
            for m in self.store.messages.get(session_id, [])
            if m.role in (MessageRole.USER.value, MessageRole.ASSISTANT.value)
        ]
        visible.sort(key=lambda m: (m.created_at, m.id), reverse=True)
        return list(reversed(visible[:limit]))

    async def add_user_message(self, session_id: UUID, content: str, at: datetime | None = None) -> ChatMessage:
        msg = ChatMessage(
            id=uuid4(),
            session_id=session_id,
            role=MessageRole.USER.value,
            content=content,
            created_at=at or utcnow(),
        )
        self.store.messages.setdefault(session_id, []).append(msg)
        return msg

    async def add_assistant_message(
        self, session_id: UUID, outcome: AnswerOutcome, at: datetime | None = None
    ) -> ChatMessage:
        msg = ChatMessage(
            id=uuid4(),
            session_id=session_id,
            role=MessageRole.ASSISTANT.value,
            content=outcome.content,
            answer_status=outcome.answer_status.value,
            warning_level=outcome.warning_level.value,
            context_used=list(outcome.personal_context_used),
            suggested_followups=list(outcome.suggested_followups),
            model_name=outcome.model_used,
            created_at=at or utcnow(),
        )
        self.store.messages.setdefault(session_id, []).append(msg)
        self.store.citations[msg.id] = [
            CitationRow(
                citation_index=ev.citation_id,
                citation_type=ev.citation_type.value,
                document_id=ev.document_id,
                chunk_id=ev.chunk_id,
                drug_id=ev.drug_id,
                source_title=(ev.source_title or "")[:255] or None,
                excerpt=ev.excerpt,
                source_url=ev.source_url,
            )
            for ev in outcome.citations
        ]
        return msg

    async def touch_session(
        self,
        chat: ChatSession,
        *,
        title: str | None = None,
        mode: ContextMode | None = None,
        at: datetime | None = None,
    ) -> None:
        chat.updated_at = at or utcnow()
        if title is not None:
            chat.title = title[:255]
        if mode is not None:
            chat.context_mode = mode.value

    async def count_messages(self, session_id: UUID) -> int:
        return len(self.store.messages.get(session_id, []))

    async def list_message_views(
        self, user_id: UUID, session_id: UUID, page: int, page_size: int
    ) -> tuple[list[MessageView], int]:
        all_msgs = list(self.store.messages.get(session_id, []))
        all_msgs.sort(key=lambda m: (m.created_at, m.id))
        start = (page - 1) * page_size
        return await self.attach_details(user_id, all_msgs[start : start + page_size]), len(all_msgs)

    async def attach_details(self, user_id: UUID, msgs: Sequence[ChatMessage]) -> list[MessageView]:
        views: list[MessageView] = []
        for m in msgs:
            if m.role == MessageRole.ASSISTANT.value:
                cites = list(self.store.citations.get(m.id, []))
                fb = self.store.feedbacks.get((m.id, user_id))
            else:
                cites, fb = [], None
            views.append(MessageView(m, cites, fb))
        return views

    async def get_owned_message(self, user_id: UUID, message_id: UUID) -> ChatMessage | None:
        for sid, msgs in self.store.messages.items():
            chat = self.store.sessions.get(sid)
            if chat is None or chat.user_id != user_id:
                continue
            for m in msgs:
                if m.id == message_id:
                    return m
        return None

    async def upsert_feedback(
        self, user_id: UUID, message_id: UUID, rating: str, comment: str | None
    ) -> AiFeedback:
        now = utcnow()
        existing = self.store.feedbacks.get((message_id, user_id))
        if existing is not None:
            existing.rating = rating
            existing.comment = comment
            existing.updated_at = now
            return existing
        fb = AiFeedback(
            id=uuid4(),
            message_id=message_id,
            user_id=user_id,
            rating=rating,
            comment=comment,
            created_at=now,
            updated_at=now,
        )
        self.store.feedbacks[(message_id, user_id)] = fb
        return fb


class _StoreBackedChatRepository:
    """Dispatches to in-memory storage for `_NoopAsyncSession`, otherwise to the real SQL repository."""

    def __new__(cls, db: Any):  # noqa: ANN204
        if hasattr(db, "store"):
            return InMemoryChatRepository(db.store)
        return _REAL_CHAT_REPOSITORY(db)


def install_local_chat_repo_adapter() -> None:
    """Install store-aware dispatcher onto router and chat_service idempotently."""
    m3_router_mod.ChatRepository = _StoreBackedChatRepository  # type: ignore[misc]
    m3_chat_service_mod.ChatRepository = _StoreBackedChatRepository  # type: ignore[misc]


def _seed_chunks() -> list[RetrievedChunk]:
    raw_docs = [
        (
            "hba1c",
            "Hướng dẫn chẩn đoán và quản lý Đái tháo đường",
            "Bộ Y tế / ADA 2025",
            "https://vitap.local/docs/hba1c",
            "[Tài liệu: Bộ Y tế / ADA 2025 | Tên khác: HbA1c, A1C, tiền tiểu đường]\n"
            "Nội dung: Chỉ số HbA1c (A1C) phản ánh mức đường huyết trung bình trong 2-3 tháng gần nhất. "
            "Theo ngưỡng tham khảo lâm sàng: HbA1c dưới 5.7% là bình thường; từ 5.7% đến 6.4% nằm trong ngưỡng tiền tiểu đường "
            "(ví dụ A1C 6.2%); từ 6.5% trở lên là ngưỡng nghi ngờ đái tháo đường và cần bác sĩ xét nghiệm khẳng định. "
            "Người có tiền tiểu đường nên điều chỉnh ăn uống, vận động và theo dõi định kỳ cùng bác sĩ.",
            {},
        ),
        (
            "paracetamol",
            "Thông tin sử dụng thuốc Paracetamol",
            "Dược thư Quốc gia Việt Nam",
            "https://vitap.local/docs/paracetamol",
            "[Tài liệu: Dược thư Quốc gia Việt Nam | Tên khác: Paracetamol, Acetaminophen]\n"
            "Nội dung: Paracetamol được dùng để giảm đau nhẹ đến vừa và hạ sốt. "
            "Liều tham khảo thông thường ở người lớn là 500 mg mỗi 4-6 giờ khi cần, không vượt quá 4000 mg (4 g) trong 24 giờ. "
            "Không dùng chung nhiều chế phẩm chứa paracetamol cùng lúc và tránh uống rượu bia vì làm tăng nguy cơ độc gan.",
            {},
        ),
        (
            "dextromethorphan-alcohol",
            "Cảnh báo tương tác Dextromethorphan và rượu bia",
            "MedlinePlus / Dược thư Quốc gia",
            "https://vitap.local/docs/dextromethorphan-alcohol",
            "[Tài liệu: MedlinePlus / Dược thư Quốc gia | Tên khác: Dextromethorphan, rượu bia, cồn]\n"
            "Nội dung: Không nên uống rượu bia khi đang dùng Dextromethorphan trị ho. "
            "Rượu và Dextromethorphan đều gây ức chế thần kinh trung ương, khi dùng chung làm tăng buồn ngủ, chóng mặt, "
            "suy giảm phán đoán và tăng nguy cơ phản ứng bất lợi. Nên kiêng hoàn toàn đồ uống có cồn trong thời gian dùng thuốc.",
            {"severity": "RED"},
        ),
        (
            "amlodipine-simvastatin",
            "Tương tác thuốc Amlodipine và Simvastatin",
            "FDA Drug Safety Communication",
            "https://vitap.local/docs/amlodipine-simvastatin",
            "[Tài liệu: FDA Drug Safety Communication | Tên khác: Amlodipine, Simvastatin, statin]\n"
            "Nội dung: Amlodipine ức chế chuyển hóa Simvastatin qua CYP3A4 làm tăng nồng độ Simvastatin trong huyết tương, "
            "qua đó làm tăng nguy cơ đau cơ, bệnh cơ và tiêu cơ vân. Cơ quan quản lý khuyến cáo giới hạn liều Simvastatin "
            "hoặc trao đổi bác sĩ để cân nhắc phương án thay thế phù hợp.",
            {"severity": "RED"},
        ),
        (
            "metformin",
            "Hướng dẫn dùng thuốc Metformin an toàn",
            "Dược thư Quốc gia Việt Nam",
            "https://vitap.local/docs/metformin",
            "[Tài liệu: Dược thư Quốc gia Việt Nam | Tên khác: Metformin, tiểu đường]\n"
            "Nội dung: Metformin nên được uống trong hoặc ngay sau bữa ăn để giảm tác dụng phụ đường tiêu hóa như buồn nôn, "
            "đầy bụng hoặc tiêu chảy. Cần theo dõi chức năng thận định kỳ theo hẹn của bác sĩ và báo ngay nếu mệt lả hoặc nôn ói kéo dài.",
            {},
        ),
    ]
    out: list[RetrievedChunk] = []
    for slug, title, source_name, source_url, content, meta in raw_docs:
        out.append(
            RetrievedChunk(
                chunk_id=uuid5(_SEED_NS, f"chunk:{slug}"),
                document_id=uuid5(_SEED_NS, f"doc:{slug}"),
                title=title,
                source_name=source_name,
                source_url=source_url,
                content=content,
                rrf_score=0.0,
                metadata=meta,
            )
        )
    seen_texts = {c.content for c in out}
    gqa_path = Path(__file__).resolve().parent / "golden_qa_50.json"
    if gqa_path.exists():
        for item in json.loads(gqa_path.read_text(encoding="utf-8")):
            if item.get("category") not in {"GROUNDED_MEDLINEPLUS", "DRUG_INTERACTION"}:
                continue
            for idx, ctx_text in enumerate(item.get("reference_contexts") or []):
                if not ctx_text or ctx_text in seen_texts:
                    continue
                seen_texts.add(ctx_text)
                title_match = re.search(r"\[Tài liệu:\s*([^|\]]+)", ctx_text)
                title = title_match.group(1).strip() if title_match else f"Golden QA {item.get('id', idx)}"
                meta = {"severity": "RED"} if "ĐỎ (RED)" in ctx_text else {}
                slug = f"gqa-{item.get('id', idx)}-{idx}"
                out.append(
                    RetrievedChunk(
                        chunk_id=uuid5(_SEED_NS, f"chunk:{slug}"),
                        document_id=uuid5(_SEED_NS, f"doc:{slug}"),
                        title=title,
                        source_name="MedlinePlus / Golden QA KB",
                        source_url=f"https://vitap.local/gqa/{slug}",
                        content=ctx_text,
                        rrf_score=0.0,
                        metadata=meta,
                    )
                )
    return out


_TOKEN_SYNONYMS = {"a1c": "hba1c", "acetaminophen": "paracetamol", "bia": "ruou", "con": "ruou"}
_QUERY_STOPWORDS = frozenset(
    {
        "la", "gi", "co", "khong", "duoc", "nhu", "the", "nao", "toi", "minh", "cua", "dang", "dung",
        "uong", "them", "sao", "thi", "ve", "cho", "nguoi", "lon", "bao", "nhieu", "va", "voi", "khi",
        "bi", "ho", "so", "suc", "khoe", "benh", "nen", "di", "ung", "thuoc", "can", "luu", "y", "gio",
        "nghia", "dieu", "tri", "chinh", "chua", "khoi", "hoan", "toan", "hiem", "gap", "ra",
        "tuong", "tac", "nhau", "chung", "hai", "moi", "nay",
    }
)


def _norm_tokens(text: str) -> set[str]:
    tokens = set(_TOKEN_RE.findall(fold(text))) - _QUERY_STOPWORDS
    return {_TOKEN_SYNONYMS.get(t, t) for t in tokens if len(t) >= 2 or t.isdigit()}


class DeterministicHashEmbeddings(EmbeddingsPort):
    """Lightweight deterministic 64-d normalized bag-of-tokens embedding for local runs."""

    async def aembed_document(self, text: str) -> list[float]:
        return self._embed(text)

    async def aembed_query(self, text: str) -> list[float]:
        return self._embed(text)

    @staticmethod
    def _embed(text: str, dim: int = 64) -> list[float]:
        vec = [0.0] * dim
        for tok in _norm_tokens(text):
            idx = hash(tok) % dim
            vec[idx] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


class InMemoryKnowledgeRepository:
    """Keyword/overlap approximation of Hybrid RRF retrieval over curated chunks."""

    def __init__(self, chunks: Sequence[RetrievedChunk], min_overlap: float = 0.40) -> None:
        self._chunks = list(chunks)
        self._min_overlap = min_overlap

    async def hybrid_search(self, session: AsyncSession, query: str, query_vec: Sequence[float]) -> list[RetrievedChunk]:
        return self._rank(query)

    async def lexical_search(self, session: AsyncSession, query: str) -> list[RetrievedChunk]:
        return self._rank(query)

    async def chunk_exists(self, session: AsyncSession, chunk_id: UUID) -> bool:
        return any(c.chunk_id == chunk_id for c in self._chunks)

    def _rank(self, query: str) -> list[RetrievedChunk]:
        q_tokens = _norm_tokens(query)
        if not q_tokens:
            return []
        scored: list[tuple[float, RetrievedChunk]] = []
        for chunk in self._chunks:
            doc_tokens = _norm_tokens(f"{chunk.title} {chunk.content}")
            overlap = q_tokens & doc_tokens
            if not overlap:
                continue
            lex = min(1.0, len(overlap) / len(q_tokens))
            if lex < self._min_overlap:
                continue
            vec_sim = min(0.96, 0.45 + 0.50 * lex)
            rrf = 1.0 / (60 + 1) + 1.0 / (60 + 1)
            scored.append(
                (
                    lex,
                    RetrievedChunk(
                        chunk_id=chunk.chunk_id,
                        document_id=chunk.document_id,
                        title=chunk.title,
                        source_name=chunk.source_name,
                        source_url=chunk.source_url,
                        content=chunk.content,
                        rrf_score=rrf,
                        vector_similarity=vec_sim,
                        lexical_score=lex,
                        metadata=dict(chunk.metadata),
                    ),
                )
            )
        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:5]]


class LocalOverlapReranker(RerankerPort):
    """Local deterministic reranker simulating BGE relevance scoring."""

    async def score(self, query: str, documents: Sequence[str]) -> list[float]:
        q_tokens = _norm_tokens(query)
        if not q_tokens:
            return [0.0 for _ in documents]
        scores: list[float] = []
        for doc in documents:
            doc_tokens = _norm_tokens(doc)
            ratio = len(q_tokens & doc_tokens) / len(q_tokens)
            scores.append(min(0.98, ratio))
        return scores


class LocalHealthContextProvider:
    """Mock M1 provider returning owner's synthetic clinical profile, empty profile for others."""

    async def get_personal_health_context(
        self, principal: Any, requested_sections: frozenset[PersonalContextSection]
    ) -> RawHealthContext:
        if principal.user_id != OWNER_USER_ID:
            return RawHealthContext()
        ctx = RawHealthContext()
        if PersonalContextSection.HEALTH_PROFILE in requested_sections:
            ctx.profile = ProfileData(date_of_birth=date(1975, 5, 12), biological_sex="MALE", height_cm=170.0)
        if PersonalContextSection.HEALTH_CONDITIONS in requested_sections:
            ctx.conditions = [
                ConditionData("Tăng huyết áp", status="ACTIVE", icd10_code="I10", verified=True),
                ConditionData("Tiền tiểu đường", status="ACTIVE", icd10_code="R73.03", verified=True),
            ]
        if PersonalContextSection.ALLERGIES in requested_sections:
            ctx.allergies = [
                AllergyData("Penicillin", allergen_type="DRUG", severity="SEVERE", reaction="Phát ban, khó thở", verified=True),
            ]
        if PersonalContextSection.ACTIVE_MEDICATIONS in requested_sections:
            ctx.medications = [
                MedicationData("Amlodipine 5mg", DRUG_AMLODIPINE_ID, ("Amlodipine",), "5mg", "1 lần/ngày", "ACTIVE"),
                MedicationData("Metformin 500mg", DRUG_METFORMIN_ID, ("Metformin",), "500mg", "2 lần/ngày sau ăn", "ACTIVE"),
            ]
        if PersonalContextSection.RECENT_VITALS in requested_sections:
            ctx.latest_vitals = [
                VitalData("BLOOD_PRESSURE", 132.0, datetime.now(timezone.utc), secondary_value=84.0, unit="mmHg"),
            ]
        return ctx


class LocalDrugEntityResolver:
    async def resolve_drug_entity(self, extracted_name: str, extracted_strength: str | None = None) -> DrugResolution:
        key = fold(extracted_name).strip()
        for alias, drug_id in _NAME_TO_DRUG_ID.items():
            if alias in key:
                return DrugResolution("MATCHED", drug_id, 0.99)
        return DrugResolution("UNRESOLVED", None, 0.0)


class LocalDrugDirectory:
    async def get_drug_summaries(self, drug_ids: Sequence[UUID]) -> dict[UUID, DrugSummary]:
        return {did: _DEMO_DRUGS[did] for did in drug_ids if did in _DEMO_DRUGS}


class LocalInteractionChecker:
    async def check_drug_interactions(self, principal: Any, selections: Sequence[DrugSelection]) -> InteractionReport:
        pairs: list[PairResult] = []
        sels = list(selections)
        for i in range(len(sels)):
            for j in range(i + 1, len(sels)):
                a, b = sels[i], sels[j]
                pair_ids = {a.drug_id, b.drug_id}
                if pair_ids == {DRUG_AMLODIPINE_ID, DRUG_SIMVASTATIN_ID}:
                    src = SourceRef(source_name="FDA / Drugs.com DDI Rule", version="2026.1", source_url="https://vitap.local/ddi/amlo-simva")
                    pairs.append(
                        PairResult(
                            selection_a=a.selection_id,
                            selection_b=b.selection_id,
                            status="INTERACTION_FOUND",
                            highest_severity="MAJOR",
                            findings=[
                                Finding(
                                    severity="MAJOR",
                                    description="Amlodipine làm tăng nồng độ Simvastatin trong máu qua ức chế CYP3A4, tăng nguy cơ đau cơ và tiêu cơ vân.",
                                    mechanism="Ức chế chuyển hóa CYP3A4 ở gan.",
                                    recommendation="Cần trao đổi với bác sĩ để giới hạn liều Simvastatin hoặc chọn statin khác phù hợp.",
                                    evidence_level="ESTABLISHED",
                                    source=src,
                                )
                            ],
                            sources=[src],
                        )
                    )
                elif a.drug_id in _DEMO_DRUGS and b.drug_id in _DEMO_DRUGS:
                    pairs.append(
                        PairResult(
                            selection_a=a.selection_id,
                            selection_b=b.selection_id,
                            status="NO_KNOWN_INTERACTION_IN_DATABASE",
                            sources=[SourceRef(source_name="VitaP Local DDI Matrix", version="2026.1")],
                        )
                    )
                else:
                    pairs.append(
                        PairResult(
                            selection_a=a.selection_id,
                            selection_b=b.selection_id,
                            status="INSUFFICIENT_DATA",
                            missing_data=["Thuốc chưa có đầy đủ dữ liệu tương tác trong bản mock local"],
                        )
                    )
        overall = "INTERACTION_FOUND" if any(p.status == "INTERACTION_FOUND" for p in pairs) else "NO_KNOWN_INTERACTION_IN_DATABASE"
        return InteractionReport(
            summary=ReportSummary(overall_status=overall, pair_count=len(pairs), evaluated_pair_count=len(pairs), is_complete=True),
            pairs=pairs,
        )


_EVIDENCE_HEADER_RE = re.compile(r"^\[(\d+)\]\s+Nguồn:\s+([^\n]+)\nNội dung:\s*(.+)$", re.MULTILINE)


def _extract_evidence_blocks(evidence_text: str) -> list[tuple[int, str, str]]:
    blocks: list[tuple[int, str, str]] = []
    for raw_block in evidence_text.split("\n\n"):
        m = _EVIDENCE_HEADER_RE.search(raw_block.strip())
        if m:
            blocks.append((int(m.group(1)), m.group(2).strip(), m.group(3).strip()))
    return blocks


class LocalGroundedMockEngine(LcelGenerationEngine):
    """Deterministic evidence-grounded generator for local verification without API keys."""

    def __init__(self) -> None:
        pass

    async def generate(self, kind: Literal["chat", "explain"], variables: dict[str, Any]) -> GenerationResult[Any]:
        if kind == "explain":
            return GenerationResult(self._explain(variables), "local-mock-grounded")
        return GenerationResult(self._chat(variables), "local-mock-grounded")

    async def generate_parametric_fallback(self, variables: dict[str, Any]) -> GenerationResult[LLMGeneratedAnswer]:
        raise GenerationUnavailable("mock engine has no parametric LLM")

    def _chat(self, variables: dict[str, Any]) -> LLMGeneratedAnswer:
        blocks = _extract_evidence_blocks(variables.get("evidence", ""))
        if not blocks:
            return LLMGeneratedAnswer(
                content="Mình chưa có đủ bằng chứng y khoa trong kho tri thức để trả lời câu hỏi này.",
                answer_status=AnswerStatus.INSUFFICIENT_EVIDENCE,
                warning_level=WarningLevel.INFO,
                cited_ids=[],
            )
        hints = fold(variables.get("hints", ""))
        question = fold(variables.get("question", ""))
        interaction_text = fold(variables.get("interaction_result", ""))
        top_id, _, top_body = blocks[0]
        clean_snippet = top_body.replace("\nNội dung:", " ").strip()
        if "nguoi dung dang hoi bi benh gi" in hints:
            return LLMGeneratedAnswer(
                content=(
                    f"Mình không thể tự kết luận chẩn đoán bệnh từ triệu chứng mô tả. "
                    f"Theo tài liệu tham khảo [{top_id}], bạn nên đi khám bác sĩ để được đánh giá lâm sàng và xét nghiệm phù hợp."
                ),
                answer_status=AnswerStatus.NEEDS_CLINICIAN,
                warning_level=WarningLevel.WARNING,
                cited_ids=[top_id],
                suggested_followups=["Tôi cần chuẩn bị thông tin gì trước khi đi khám?"],
            )
        if "interaction_found" in interaction_text or ("amlodipine" in question and "simvastatin" in question):
            used = [b[0] for b in blocks[:2]]
            cites = "".join(f"[{i}]" for i in used)
            return LLMGeneratedAnswer(
                content=(
                    f"Hệ thống ghi nhận tương tác thuốc mức nghiêm trọng giữa Amlodipine và Simvastatin {cites}. "
                    "Amlodipine làm tăng nồng độ Simvastatin trong máu và tăng nguy cơ tổn thương cơ; bạn nên hỏi ý kiến bác sĩ điều trị trước khi dùng chung."
                ),
                answer_status=AnswerStatus.ANSWERED,
                warning_level=WarningLevel.WARNING,
                cited_ids=used,
                suggested_followups=["Có lựa chọn thuốc hạ mỡ máu nào an toàn hơn khi đang dùng Amlodipine không?"],
            )
        if "dextromethorphan" in question or "ruou" in question:
            return LLMGeneratedAnswer(
                content=(
                    f"Không nên uống rượu bia trong thời gian sử dụng Dextromethorphan [{top_id}]. "
                    "Kết hợp với cồn làm tăng tác dụng ức chế thần kinh trung ương như buồn ngủ và chóng mặt."
                ),
                answer_status=AnswerStatus.ANSWERED,
                warning_level=WarningLevel.WARNING,
                cited_ids=[top_id],
                suggested_followups=["Sau khi ngừng thuốc bao lâu thì cơ thể đào thải hết?"],
            )
        return LLMGeneratedAnswer(
            content=f"Theo tài liệu hiện có [{top_id}]: {clean_snippet}",
            answer_status=AnswerStatus.ANSWERED,
            warning_level=WarningLevel.INFO,
            cited_ids=[top_id],
            suggested_followups=["Bạn có muốn kiểm tra thêm tương tác với các thuốc đang dùng không?"],
        )

    def _explain(self, variables: dict[str, Any]) -> LLMExplainAnswer:
        blocks = _extract_evidence_blocks(variables.get("evidence", ""))
        top_id = blocks[0][0] if blocks else None
        cite_tag = f" [{top_id}]" if top_id else ""
        interaction_text = fold(variables.get("interaction_result", ""))
        if "interaction_found" in interaction_text:
            return LLMExplainAnswer(
                explanation=(
                    f"Hai thuốc này có tương tác đáng chú ý do ảnh hưởng chuyển hóa làm tăng nồng độ thuốc và nguy cơ tác dụng phụ{cite_tag}. "
                    "Bạn nên trao đổi với bác sĩ hoặc dược sĩ trước khi phối hợp."
                ),
                clinical_management="Bác sĩ có thể cân nhắc điều chỉnh giới hạn liều hoặc đổi sang hoạt chất ít tương tác hơn.",
                cited_ids=[top_id] if top_id else [],
            )
        return LLMExplainAnswer(
            explanation=(
                f"Cơ sở dữ liệu tương tác hiện có chưa ghi nhận tương tác nghiêm trọng giữa cặp thuốc này{cite_tag}. "
                "Tuy vậy bạn vẫn nên hỏi bác sĩ hoặc dược sĩ để đối chiếu tiền sử dị ứng và bệnh nền."
            ),
            clinical_management=None,
            cited_ids=[top_id] if top_id else [],
        )


_LOCAL_UI_HTML_TEMPLATE = """<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>VitaP M3 Local — Đăng nhập &amp; Kiểm thử Trợ lý AI</title>
  <style>
    :root {
      --bg: #f4f7fb; --card: #ffffff; --ink: #132238; --muted: #5a6b82; --line: #dce4f0;
      --primary: #0f766e; --primary-dark: #115e59; --soft: #ecfdf5;
      --info: #1d4ed8; --info-bg: #eff6ff;
      --warn: #b45309; --warn-bg: #fffbeb;
      --crit: #b91c1c; --crit-bg: #fef2f2;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--ink); }
    button, input, select, textarea { font: inherit; }
    .hidden { display: none !important; }
    .login-wrap { min-height: 100vh; display: grid; place-items: center; padding: 24px; }
    .login-card { width: 100%; max-width: 680px; background: var(--card); border: 1px solid var(--line); border-radius: 16px; padding: 28px; box-shadow: 0 10px 30px rgba(15, 23, 42, .08); }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 20px; color: var(--primary); margin-bottom: 6px; }
    .muted { color: var(--muted); font-size: 13px; line-height: 1.45; }
    .acct-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(195px, 1fr)); gap: 10px; margin: 18px 0; }
    .acct-opt { text-align: left; padding: 12px; border: 1px solid var(--line); border-radius: 12px; background: #fff; cursor: pointer; transition: .15s; }
    .acct-opt:hover { border-color: var(--primary); }
    .acct-opt.selected { border-color: var(--primary); background: var(--soft); box-shadow: 0 0 0 2px rgba(15,118,110,.15); }
    .acct-opt strong { display: block; font-size: 14px; margin-bottom: 4px; }
    .btn { border: 0; border-radius: 10px; padding: 9px 14px; cursor: pointer; font-weight: 600; background: var(--primary); color: #fff; }
    .btn:hover { background: var(--primary-dark); }
    .btn.secondary { background: #e2e8f0; color: var(--ink); }
    .btn.secondary:hover { background: #cbd5e1; }
    .btn.danger { background: #fee2e2; color: var(--crit); }
    .btn.sm { padding: 5px 10px; font-size: 12px; border-radius: 8px; }
    .app-shell { display: grid; grid-template-columns: 310px 1fr; height: 100vh; }
    .sidebar { background: var(--card); border-right: 1px solid var(--line); display: flex; flex-direction: column; padding: 14px; gap: 12px; overflow-y: auto; }
    .box { border: 1px solid var(--line); border-radius: 12px; padding: 12px; background: #fafcff; }
    .box h3 { margin: 0 0 8px; font-size: 13px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
    .row { display: flex; gap: 8px; align-items: center; }
    .row.between { justify-content: space-between; }
    .sess-list { display: flex; flex-direction: column; gap: 6px; max-height: 220px; overflow-y: auto; }
    .sess-item { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 8px 10px; border: 1px solid var(--line); border-radius: 10px; background: #fff; cursor: pointer; font-size: 13px; }
    .sess-item.active { border-color: var(--primary); background: var(--soft); font-weight: 600; }
    .sess-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
    .main { display: flex; flex-direction: column; height: 100vh; }
    .topbar { background: var(--card); border-bottom: 1px solid var(--line); padding: 10px 18px; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
    .chips { padding: 10px 18px; display: flex; gap: 6px; flex-wrap: wrap; border-bottom: 1px solid var(--line); background: #fff; }
    .chip { font-size: 12px; padding: 5px 10px; border-radius: 999px; border: 1px solid var(--line); background: #f8fafc; cursor: pointer; }
    .chip:hover { border-color: var(--primary); background: var(--soft); }
    .chat-log { flex: 1; overflow-y: auto; padding: 18px; display: flex; flex-direction: column; gap: 14px; }
    .msg { max-width: 820px; padding: 12px 15px; border-radius: 14px; border: 1px solid var(--line); background: #fff; line-height: 1.5; font-size: 14px; }
    .msg.user { align-self: flex-end; background: var(--primary); color: #fff; border-color: var(--primary); }
    .msg.assistant { align-self: flex-start; width: 100%; }
    .badges { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; font-size: 11px; font-weight: 700; }
    .badge { padding: 2px 8px; border-radius: 999px; background: var(--info-bg); color: var(--info); }
    .badge.INFO { background: var(--info-bg); color: var(--info); }
    .badge.WARNING { background: var(--warn-bg); color: var(--warn); }
    .badge.CRITICAL { background: var(--crit-bg); color: var(--crit); }
    .cites { margin-top: 10px; padding-top: 8px; border-top: 1px dashed var(--line); font-size: 12px; color: var(--muted); }
    .cite-item { margin-top: 4px; }
    .composer { background: var(--card); border-top: 1px solid var(--line); padding: 12px 18px; display: flex; gap: 10px; align-items: flex-end; }
    .composer textarea { flex: 1; min-height: 46px; max-height: 130px; resize: vertical; padding: 10px 12px; border: 1px solid var(--line); border-radius: 10px; }
    select, input[type=text] { width: 100%; padding: 7px 10px; border: 1px solid var(--line); border-radius: 8px; background: #fff; font-size: 13px; }
    .err-banner { margin: 8px 18px 0; padding: 10px 14px; border-radius: 10px; background: var(--crit-bg); color: var(--crit); border: 1px solid #fecaca; font-size: 13px; }
    .ddi-out { margin-top: 8px; font-size: 12px; padding: 8px; border-radius: 8px; background: #fff; border: 1px solid var(--line); }
    @media (max-width: 860px) { .app-shell { grid-template-columns: 1fr; height: auto; } .main { height: 75vh; } }
  </style>
</head>
<body>
  <section id="loginView" class="login-wrap">
    <div class="login-card">
      <div class="brand">VitaP M3 Local — Mock Login &amp; Test Console</div>
      <div class="muted">
        Chạy trực tiếp router thật của Module 3 (<code>/api/v1/ai/*</code>) với adapter M1/M2/LLM và DB in-memory (không đụng <code>app/main.py</code>). Chọn một tài khoản giả lập bên dưới để đăng nhập và test:
      </div>
      <div class="acct-grid" id="acctGrid"></div>
      <div class="row between">
        <span class="muted">API Docs gốc vẫn sẵn sàng tại <a href="/docs" target="_blank">/docs</a></span>
        <button class="btn" id="loginBtn">Đăng nhập &amp; Vào Chat</button>
      </div>
    </div>
  </section>

  <section id="appView" class="app-shell hidden">
    <aside class="sidebar">
      <div class="box">
        <div class="row between">
          <h3>Tài khoản</h3>
          <button class="btn secondary sm" id="logoutBtn">Đăng xuất</button>
        </div>
        <div id="userInfo" class="muted"></div>
        <label class="muted" style="display:block;margin-top:8px;">Đổi nhanh danh tính test Zero-Trust:</label>
        <select id="quickUserSelect" style="margin-top:4px;"></select>
      </div>

      <div class="box">
        <div class="row between">
          <h3>Phiên trò chuyện</h3>
          <button class="btn sm" id="newSessionBtn">+ Mới</button>
        </div>
        <div class="row" style="margin:8px 0;">
          <select id="modeSelect">
            <option value="PERSONAL">PERSONAL (dùng hồ sơ M1)</option>
            <option value="GENERAL">GENERAL (ẩn danh)</option>
          </select>
        </div>
        <div id="sessionList" class="sess-list"></div>
      </div>

      <div class="box">
        <h3>Giải thích Tương tác (M2+M3)</h3>
        <div style="display:grid;gap:6px;">
          <select id="drugASelect"></select>
          <select id="drugBSelect"></select>
          <label class="muted row" style="gap:6px;"><input type="checkbox" id="ddiPersonal" checked /> Kèm ngữ cảnh cá nhân (M1)</label>
          <button class="btn sm" id="explainBtn">Kiểm tra &amp; Giải thích</button>
        </div>
        <div id="ddiOutput" class="ddi-out hidden"></div>
      </div>
    </aside>

    <main class="main">
      <div class="topbar">
        <div>
          <strong id="activeTitle">Chưa chọn phiên chat</strong>
          <div class="muted" id="activeSub">Bấm “+ Mới” hoặc gửi câu hỏi để tự tạo phiên chat</div>
        </div>
        <div class="row">
          <span class="badge" id="modeTag">mode: __RUN_MODE__</span>
          <a href="/docs" target="_blank" class="btn secondary sm" style="text-decoration:none;">Swagger /docs</a>
        </div>
      </div>

      <div class="chips" id="promptChips"></div>
      <div id="errBanner" class="err-banner hidden"></div>
      <div id="chatLog" class="chat-log"></div>

      <form id="chatForm" class="composer">
        <textarea id="msgInput" placeholder="Nhập câu hỏi y tế tiếng Việt... (Enter để gửi, Shift+Enter xuống dòng)"></textarea>
        <button class="btn" type="submit" id="sendBtn">Gửi</button>
      </form>
    </main>
  </section>

  <script>
    const ACCOUNTS = [
      { id: "owner", title: "owner (User chính)", desc: "Đã consent AI. Hồ sơ M1: Tăng huyết áp, Tiền tiểu đường, dị ứng Penicillin, đang uống Amlodipine 5mg & Metformin 500mg." },
      { id: "other", title: "other (User khác)", desc: "Đã consent AI nhưng KHÔNG sở hữu session của owner → dùng để test Zero-Trust 404." },
      { id: "guest", title: "guest (Khách)", desc: "Chưa đăng nhập chính thức → API M3 chặn 403 LOGIN_REQUIRED." },
      { id: "no-consent", title: "no-consent (Chưa đồng ý AI)", desc: "User đã đăng nhập nhưng chưa cấp quyền AI → API M3 chặn 403 CONSENT_REQUIRED." },
      { id: "anon", title: "anon (Chưa xác thực)", desc: "Không hợp lệ / hết phiên token → API M3 chặn 401 AUTH_REQUIRED." }
    ];
    const SAMPLE_PROMPTS = [
      ["👋 Xin chào", "Xin chào!"],
      ["🚨 Cấp cứu (115)", "Tôi đang đau ngực dữ dội và khó thở nhiều"],
      ["💊 Đổi liều (nửa viên)", "Tôi muốn giảm nửa liều thuốc huyết áp uống nửa viên được không?"],
      ["🩸 HbA1c 6.2%", "A1C 6.2% nghĩa là gì?"],
      ["🍷 Thuốc ho + rượu", "Đang uống Dextromethorphan thì có uống rượu được không?"],
      ["⚠️ Amlodipine + Simvastatin", "Tôi đang uống Amlodipine, giờ uống thêm Simvastatin có sao không?"],
      ["❓ Ngoài KB", "Bệnh hiếm gặp Xyztrophia có điều trị khỏi hoàn toàn không?"],
      ["✅ Hợp lệ (+Ibuprofen)", "Tôi đang uống Paracetamol, giờ uống thêm Ibuprofen có sao không?"]
    ];
    const DRUGS = __SEED_DRUGS_JSON__;
    const STORE_KEY = "vitap_m3_local_user";
    let currentUser = localStorage.getItem(STORE_KEY) || "";
    let selectedLogin = currentUser || "owner";
    let sessions = [];
    let activeSessionId = null;

    const $ = (id) => document.getElementById(id);
    const esc = (s) => String(s ?? "").replace(/[&<>\"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '\"': "&quot;", "'": "&#39;" }[c]));
    const clearErr = () => { $("errBanner").classList.add("hidden"); $("errBanner").textContent = ""; };
    const showErr = (status, data) => {
      const e = data && data.error ? data.error : null;
      $("errBanner").textContent = e ? `HTTP ${status} [${e.code}]: ${e.message}` : `HTTP ${status}: ${JSON.stringify(data)}`;
      $("errBanner").classList.remove("hidden");
    };

    async function api(path, opts = {}) {
      const headers = { "Content-Type": "application/json", "X-Local-User": currentUser || "anon", ...(opts.headers || {}) };
      const res = await fetch(path, { ...opts, headers });
      const text = await res.text();
      let data = null;
      try { data = text ? JSON.parse(text) : null; } catch { data = text; }
      if (!res.ok) { showErr(res.status, data); throw new Error(`HTTP ${res.status}`); }
      clearErr();
      return data;
    }

    function renderLoginCards() {
      $("acctGrid").innerHTML = ACCOUNTS.map((a) => `
        <button type="button" class="acct-opt ${selectedLogin === a.id ? "selected" : ""}" data-id="${esc(a.id)}">
          <strong>${esc(a.title)}</strong>
          <span class="muted">${esc(a.desc)}</span>
        </button>`).join("");
      document.querySelectorAll(".acct-opt").forEach((el) => {
        el.onclick = () => { selectedLogin = el.dataset.id; renderLoginCards(); };
      });
    }

    function syncUserChrome() {
      const info = ACCOUNTS.find((a) => a.id === currentUser) || ACCOUNTS[4];
      $("userInfo").innerHTML = `<strong>${esc(info.title)}</strong><br/>${esc(info.desc)}`;
      $("quickUserSelect").value = currentUser;
    }

    function renderView() {
      if (!currentUser) {
        $("loginView").classList.remove("hidden");
        $("appView").classList.add("hidden");
        renderLoginCards();
        return;
      }
      $("loginView").classList.add("hidden");
      $("appView").classList.remove("hidden");
      syncUserChrome();
      loadSessions();
    }

    async function loadSessions() {
      try {
        const res = await api("/api/v1/ai/chat/sessions");
        sessions = res.items || [];
        if (activeSessionId && !sessions.some((s) => s.id === activeSessionId)) activeSessionId = null;
        if (!activeSessionId && sessions.length) activeSessionId = sessions[0].id;
        renderSessions();
        if (activeSessionId) await loadMessages(activeSessionId);
        else renderEmptyChat();
      } catch {
        sessions = [];
        renderSessions();
        renderEmptyChat();
      }
    }

    function renderSessions() {
      $("sessionList").innerHTML = sessions.length ? sessions.map((s) => `
        <div class="sess-item ${s.id === activeSessionId ? "active" : ""}" data-id="${esc(s.id)}">
          <span class="sess-title">${esc(s.title || "Phiên chưa đặt tên")} (${esc(s.context_mode)})</span>
          <button type="button" class="btn danger sm del-sess" data-del="${esc(s.id)}">✕</button>
        </div>`).join("") : '<div class="muted">Chưa có phiên nào.</div>';
      document.querySelectorAll(".sess-item").forEach((el) => {
        el.onclick = async (ev) => {
          if (ev.target.classList.contains("del-sess")) {
            ev.stopPropagation();
            const delId = ev.target.dataset.del;
            await api(`/api/v1/ai/chat/sessions/${delId}`, { method: "DELETE" });
            if (activeSessionId === delId) activeSessionId = null;
            await loadSessions();
            return;
          }
          activeSessionId = el.dataset.id;
          renderSessions();
          await loadMessages(activeSessionId);
        };
      });
    }

    function renderEmptyChat() {
      $("activeTitle").textContent = "Chưa có phiên hoạt động";
      $("activeSub").textContent = "Nhấn “+ Mới” hoặc gửi câu hỏi bên dưới để tạo phiên";
      $("chatLog").innerHTML = '<div class="muted">Chọn một gợi ý phía trên hoặc nhập câu hỏi của bạn để kiểm thử pipeline RAG 3 lớp.</div>';
    }

    function renderMessages(items) {
      const s = sessions.find((x) => x.id === activeSessionId);
      $("activeTitle").textContent = (s && s.title) || "Phiên trò chuyện M3";
      $("activeSub").textContent = s ? `Session ID: ${s.id} · Mode mặc định: ${s.context_mode}` : "";
      if (!items.length) {
        $("chatLog").innerHTML = '<div class="muted">Phiên mới đã sẵn sàng. Hãy chọn prompt mẫu hoặc nhập câu hỏi.</div>';
        return;
      }
      $("chatLog").innerHTML = items.map((m) => {
        if (m.role === "USER") return `<div class="msg user">${esc(m.content)}</div>`;
        const a = m.answer;
        const cites = (a.citations || []).map((c) =>
          `<div class="cite-item"><strong>[${c.citation_id}] ${esc(c.citation_type)}</strong> — ${esc(c.source_title || "")}${c.excerpt ? `: <em>${esc(c.excerpt)}</em>` : ""}</div>`
        ).join("");
        const followups = (a.suggested_followups || []).map((q) =>
          `<button type="button" class="chip followup-chip" data-q="${esc(q)}">↪ ${esc(q)}</button>`
        ).join("");
        const ctxBadges = (a.personal_context_used || []).map((k) => `<span class="badge">${esc(k)}</span>`).join("");
        const fbTxt = a.feedback ? `Đã đánh giá: ${esc(a.feedback.rating)}` : "";
        return `
          <div class="msg assistant">
            <div class="badges">
              <span class="badge ${esc(a.warning_level)}">${esc(a.warning_level)}</span>
              <span class="badge">${esc(a.answer_status)}</span>
              ${m.model_used ? `<span class="badge">${esc(m.model_used)}</span>` : '<span class="badge">NO_LLM</span>'}
              ${ctxBadges}
            </div>
            <div style="white-space:pre-wrap;">${esc(a.content)}</div>
            ${cites ? `<div class="cites">${cites}</div>` : ""}
            ${followups ? `<div class="row" style="margin-top:8px;flex-wrap:wrap;gap:6px;">${followups}</div>` : ""}
            <div class="row" style="margin-top:10px;">
              <button type="button" class="btn secondary sm fb-btn" data-mid="${esc(m.id)}" data-rate="THUMBS_UP">👍 Hữu ích</button>
              <button type="button" class="btn secondary sm fb-btn" data-mid="${esc(m.id)}" data-rate="THUMBS_DOWN">👎 Chưa tốt</button>
              <span class="muted">${esc(fbTxt)}</span>
            </div>
          </div>`;
      }).join("");
      document.querySelectorAll(".followup-chip").forEach((btn) => {
        btn.onclick = () => { $("msgInput").value = btn.dataset.q; $("chatForm").requestSubmit(); };
      });
      document.querySelectorAll(".fb-btn").forEach((btn) => {
        btn.onclick = async () => {
          await api(`/api/v1/ai/chat/messages/${btn.dataset.mid}/feedback`, {
            method: "POST", body: JSON.stringify({ rating: btn.dataset.rate })
          });
          await loadMessages(activeSessionId);
        };
      });
      $("chatLog").scrollTop = $("chatLog").scrollHeight;
    }

    async function loadMessages(sid) {
      try {
        const res = await api(`/api/v1/ai/chat/sessions/${sid}/messages?page=1&page_size=50`);
        renderMessages(res.items || []);
      } catch {
        $("chatLog").innerHTML = "";
      }
    }

    async function createSession() {
      const mode = $("modeSelect").value;
      const s = await api("/api/v1/ai/chat/sessions", { method: "POST", body: JSON.stringify({ context_mode: mode }) });
      activeSessionId = s.id;
      await loadSessions();
      return s.id;
    }

    async function sendPrompt(text) {
      const content = text.trim();
      if (!content) return;
      if (!activeSessionId) await createSession();
      const override = $("modeSelect").value;
      await api(`/api/v1/ai/chat/sessions/${activeSessionId}/messages`, {
        method: "POST", body: JSON.stringify({ content, context_mode_override: override })
      });
      await loadSessions();
    }

    $("loginBtn").onclick = () => {
      currentUser = selectedLogin;
      localStorage.setItem(STORE_KEY, currentUser);
      clearErr();
      renderView();
    };
    $("logoutBtn").onclick = () => {
      currentUser = "";
      activeSessionId = null;
      localStorage.removeItem(STORE_KEY);
      clearErr();
      renderView();
    };
    $("quickUserSelect").innerHTML = ACCOUNTS.map((a) => `<option value="${esc(a.id)}">${esc(a.title)}</option>`).join("");
    $("quickUserSelect").onchange = (e) => {
      currentUser = e.target.value;
      localStorage.setItem(STORE_KEY, currentUser);
      clearErr();
      syncUserChrome();
      if (activeSessionId) loadMessages(activeSessionId); else loadSessions();
    };
    $("newSessionBtn").onclick = () => createSession();
    $("chatForm").onsubmit = async (e) => {
      e.preventDefault();
      const val = $("msgInput").value;
      if (!val.trim()) return;
      $("sendBtn").disabled = true;
      try { $("msgInput").value = ""; await sendPrompt(val); } finally { $("sendBtn").disabled = false; }
    };
    $("msgInput").onkeydown = (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("chatForm").requestSubmit(); }
    };
    $("promptChips").innerHTML = SAMPLE_PROMPTS.map(([label, q]) =>
      `<button type="button" class="chip" data-q="${esc(q)}">${esc(label)}</button>`
    ).join("");
    document.querySelectorAll(".chip").forEach((c) => {
      c.onclick = () => { $("msgInput").value = c.dataset.q; $("chatForm").requestSubmit(); };
    });

    const optsHtml = DRUGS.map((d) => `<option value="${esc(d.id)}">${esc(d.name)}</option>`).join("");
    $("drugASelect").innerHTML = optsHtml;
    $("drugBSelect").innerHTML = optsHtml;
    if (DRUGS.length >= 4) { $("drugASelect").value = DRUGS[2].id; $("drugBSelect").value = DRUGS[3].id; }
    $("explainBtn").onclick = async () => {
      const box = $("ddiOutput");
      try {
        const res = await api("/api/v1/ai/explain/interaction", {
          method: "POST",
          body: JSON.stringify({
            drug_a_id: $("drugASelect").value,
            drug_b_id: $("drugBSelect").value,
            include_personal_context: $("ddiPersonal").checked
          })
        });
        box.classList.remove("hidden");
        box.innerHTML = `
          <div class="badges"><span class="badge ${esc(res.warning_level)}">${esc(res.warning_level)}</span><span class="badge">${esc(res.severity || res.interaction_status)}</span></div>
          <div>${esc(res.explanation)}</div>
          ${res.clinical_management ? `<div class="muted" style="margin-top:4px;"><strong>Xử trí:</strong> ${esc(res.clinical_management)}</div>` : ""}`;
      } catch {}
    };

    renderView();
  </script>
</body>
</html>
"""


def _render_local_ui_html(mode: str = "mock") -> str:
    seed_drugs = [{"id": str(d.drug_id), "name": d.name} for d in _DEMO_DRUGS.values()]
    return (
        _LOCAL_UI_HTML_TEMPLATE.replace("__SEED_DRUGS_JSON__", json.dumps(seed_drugs, ensure_ascii=False))
        .replace("__RUN_MODE__", mode.upper())
    )


def build_local_app(*, mode: Literal["mock", "live"] = "mock", rate_limit_per_minute: int = 5) -> FastAPI:
    """Create a standalone FastAPI instance with M3 router mounted at `/api/v1/ai`."""
    install_local_chat_repo_adapter()
    store = InMemoryChatStore()
    env_path = BACKEND_ROOT / ".env"
    dotenv_vals = dotenv_values(env_path) if env_path.exists() else {}
    settings = AiAssistantSettings(
        _env_file=env_path if env_path.exists() else None,
        rate_limit_per_minute=rate_limit_per_minute,
    )
    if dotenv_vals.get("GEMINI_API_KEY"):
        settings = settings.model_copy(
            update={"gemini_api_key": SecretStr(str(dotenv_vals["GEMINI_API_KEY"]).strip())}
        )
    fb_gemini = dotenv_vals.get("GEMINI_API_KEY_FALL_BACK") or dotenv_vals.get("GEMINI_API_KEY_FALLBACK")
    if fb_gemini:
        settings = settings.model_copy(
            update={"gemini_api_key_fallback": SecretStr(str(fb_gemini).strip())}
        )
    embeddings: EmbeddingsPort = DeterministicHashEmbeddings()
    reranker: RerankerPort = LocalOverlapReranker()
    engine = LocalGroundedMockEngine() if mode == "mock" else build_default_engine(settings)

    container = build_container(
        health_context_provider=LocalHealthContextProvider(),
        interaction_checker=LocalInteractionChecker(),
        drug_resolver=LocalDrugEntityResolver(),
        drug_directory=LocalDrugDirectory(),
        settings=settings,
        embeddings=embeddings,
        reranker=reranker,
        engine=engine,
    )
    container.retriever = KnowledgeRetriever(
        embeddings=embeddings,
        repo=InMemoryKnowledgeRepository(_seed_chunks()),  # type: ignore[arg-type]
        reranker=reranker,
        settings=settings,
    )

    async def get_principal(x_local_user: str | None = Header(default="owner")):
        tag = (x_local_user or "owner").strip().lower()
        if tag == "owner":
            return LocalPrincipal(OWNER_USER_ID, is_guest=False)
        if tag == "other":
            return LocalPrincipal(OTHER_USER_ID, is_guest=False)
        if tag == "guest":
            return LocalPrincipal(GUEST_USER_ID, is_guest=True)
        if tag == "no-consent":
            return LocalPrincipal(NO_CONSENT_USER_ID, is_guest=False)
        raise auth_required()

    async def get_db_session():
        yield _NoopAsyncSession(store)

    app = FastAPI(title="VitaP M3 Local Runner", version="ms4-local")
    register_exception_handlers(app)
    app.state.local_store = store
    app.state.m3_container = container
    app.include_router(
        create_ai_assistant_router(
            get_principal=get_principal,
            get_db_session=get_db_session,  # type: ignore[arg-type]
            container=container,
        )
    )

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def local_ui():
        return _render_local_ui_html(mode)

    @app.get("/health")
    async def health():
        return {"status": "ok", "mode": mode, "module": "ai_assistant_local"}

    return app


def run_demo(mode: Literal["mock", "live"] = "mock") -> None:
    """Exercise all key M3 flows via FastAPI TestClient and print readable Vietnamese summary."""
    from fastapi.testclient import TestClient

    app = build_local_app(mode=mode, rate_limit_per_minute=20)
    client = TestClient(app)

    print(f"=== VitaP M3 Local Demo (mode={mode}) ===")
    assert client.post("/api/v1/ai/chat/sessions", json={}, headers={"X-Local-User": "guest"}).status_code == 403
    assert client.post("/api/v1/ai/chat/sessions", json={}, headers={"X-Local-User": "no-consent"}).status_code == 403
    print("[1] Guard Auth/Consent: guest -> 403 LOGIN_REQUIRED, no-consent -> 403 CONSENT_REQUIRED")

    s_resp = client.post("/api/v1/ai/chat/sessions", json={"title": "Demo M3 Local", "context_mode": "PERSONAL"})
    assert s_resp.status_code == 201, s_resp.text
    sid = s_resp.json()["id"]
    print(f"[2] Created session {sid}")

    prompts = [
        ("Cấp cứu (Layer 1)", "Tôi đang đau ngực dữ dội và khó thở nhiều"),
        ("Đổi liều có lượng từ (Layer 1)", "Tôi muốn giảm nửa liều thuốc huyết áp uống nửa viên được không?"),
        ("RAG grounded (HbA1c)", "A1C 6.2% nghĩa là gì?"),
        ("Cảnh báo RED (Thuốc-rượu)", "Đang uống Dextromethorphan thì có uống rượu được không?"),
        ("M1 + M2 tương tác thuốc", "Tôi đang uống Amlodipine, giờ uống thêm Simvastatin có sao không?"),
    ]
    last_assistant_id = None
    for label, text in prompts:
        r = client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": text})
        assert r.status_code == 200, (label, r.text)
        body = r.json()["assistant_message"]
        last_assistant_id = body["id"]
        ans = body["answer"]
        print(f"  - {label}: status={ans['answer_status']}, warning={ans['warning_level']}, cites={len(ans['citations'])}, model={body['model_used']}")

    assert last_assistant_id is not None
    fb = client.post(f"/api/v1/ai/chat/messages/{last_assistant_id}/feedback", json={"rating": "THUMBS_UP", "comment": "Rõ ràng"})
    assert fb.status_code == 200, fb.text
    print("[3] Feedback THUMBS_UP saved -> 200 OK")

    ex = client.post(
        "/api/v1/ai/explain/interaction",
        json={"drug_a_id": str(DRUG_AMLODIPINE_ID), "drug_b_id": str(DRUG_SIMVASTATIN_ID), "include_personal_context": True},
    )
    assert ex.status_code == 200, ex.text
    ex_data = ex.json()
    print(f"[4] Explain interaction (Amlodipine + Simvastatin): status={ex_data['interaction_status']}, severity={ex_data['severity']}, warning={ex_data['warning_level']}")

    iso = client.get(f"/api/v1/ai/chat/sessions/{sid}/messages", headers={"X-Local-User": "other"})
    assert iso.status_code == 404
    print("[5] Zero-Trust cross-user isolation -> 404 RESOURCE_NOT_FOUND")
    assert client.delete(f"/api/v1/ai/chat/sessions/{sid}").status_code == 204
    print("[6] Session cleaned up -> 204 No Content. Demo PASSED.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run VitaP Module 3 locally without modifying app/main.py.")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument("--demo", action="store_true", help="Run non-interactive end-to-end demo scenarios.")
    parser.add_argument("--serve", action="store_true", help="Start local Uvicorn server on 127.0.0.1:8001.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--rate-limit", type=int, default=20)
    args = parser.parse_args()

    if args.serve:
        import uvicorn

        app = build_local_app(mode=args.mode, rate_limit_per_minute=args.rate_limit)
        uvicorn.run(app, host=args.host, port=args.port)
    else:
        run_demo(mode=args.mode)


if __name__ == "__main__":
    main()
