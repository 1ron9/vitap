"""Live end-to-end integration verifier for VitaP Module 3.

Verifies real:
1. Local Ollama Nomic embeddings (`nomic-embed-text-v2-moe`, 768-dim)
2. PostgreSQL 16 + pgvector HNSW + pg_trgm ingestion & Hybrid RRF search
3. PostgreSQL ChatRepository / ChatService / user_consents / feedback / Zero-Trust CRUD
4. Live Gemini 3.1 Flash-Lite generation grounded on PG-retrieved documents
5. Live Gemini 3.1 Flash-Lite parametric fallback (Hướng B) on out-of-KB medical query
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence
from uuid import UUID, uuid4

import httpx
from dotenv import dotenv_values
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.core.model_registry  # noqa: F401, E402 - register users/drugs/drug_interactions FKs on Base.metadata
from app.modules.ai_assistant.config import AiAssistantSettings  # noqa: E402
from app.modules.ai_assistant.container import build_container  # noqa: E402
from app.modules.ai_assistant.enums import (  # noqa: E402
    CONSENT_SCOPE,
    AnswerStatus,
    ContextMode,
    FeedbackRating,
    PersonalContextSection,
    WarningLevel,
)
from app.modules.ai_assistant.integration import (  # noqa: E402
    DrugResolution,
    DrugSelection,
    DrugSummary,
    InteractionReport,
    PairResult,
    RawHealthContext,
    ReportSummary,
)
from app.modules.ai_assistant.rag.embeddings.ollama_nomic import NomicOllamaEmbeddingAdapter  # noqa: E402
from app.modules.ai_assistant.rag.generation.lcel_chain import build_default_engine  # noqa: E402
from app.modules.ai_assistant.rag.guards.messages import PARAMETRIC_FALLBACK_NOTE  # noqa: E402
from app.modules.ai_assistant.rag.ingestion.chunker import CorpusRecord, HybridChunker  # noqa: E402
from app.modules.ai_assistant.rag.ingestion.cli import ingest_records  # noqa: E402
from app.modules.ai_assistant.rag.retrieval import KnowledgeRetriever  # noqa: E402
from app.modules.ai_assistant.repositories.chat_repo import ChatRepository  # noqa: E402
from app.modules.ai_assistant.repositories.knowledge_repo import KnowledgeRepository  # noqa: E402
from app.modules.ai_assistant.services.chat_service import ChatService  # noqa: E402

DEFAULT_TEST_DB_URL = "postgresql+asyncpg://vitap:vitap_dev_pass_2026@127.0.0.1:5432/vitap_m3_test"


class _Principal:
    def __init__(self, user_id: UUID, is_guest: bool = False) -> None:
        self.user_id = user_id
        self.is_guest = is_guest


class _EmptyHealthProvider:
    async def get_personal_health_context(
        self, principal: Any, requested_sections: frozenset[PersonalContextSection]
    ) -> RawHealthContext:
        return RawHealthContext()


class _EmptyDrugResolver:
    async def resolve_drug_entity(self, extracted_name: str, extracted_strength: str | None = None) -> DrugResolution:
        return DrugResolution("UNRESOLVED", None, 0.0)


class _EmptyDrugDirectory:
    async def get_drug_summaries(self, drug_ids: Sequence[UUID]) -> dict[UUID, DrugSummary]:
        return {}


class _EmptyInteractionChecker:
    async def check_drug_interactions(self, principal: Any, selections: Sequence[DrugSelection]) -> InteractionReport:
        return InteractionReport(summary=ReportSummary(overall_status="NO_KNOWN_INTERACTION_IN_DATABASE"))


def _probe_ollama_models(base_url: str) -> list[str]:
    resp = httpx.get(
        base_url.rstrip("/") + "/api/tags",
        headers={"ngrok-skip-browser-warning": "true"},
        timeout=15.0,
    )
    resp.raise_for_status()
    return [m["name"] for m in resp.json().get("models", [])]


def _pick_model(tags: list[str], preferred: str, keyword: str) -> str:
    if preferred in tags:
        return preferred
    for tag in tags:
        if keyword in tag.lower():
            return tag
    return preferred


async def run_live_verification() -> dict[str, Any]:
    db_url = os.getenv("M3_LIVE_TEST_DATABASE_URL", DEFAULT_TEST_DB_URL)
    env_file = BACKEND_ROOT / ".env"
    dotenv_vals = dotenv_values(env_file) if env_file.exists() else {}
    base_settings = AiAssistantSettings(
        _env_file=env_file if env_file.exists() else None,
        database_url=db_url,
    )
    if dotenv_vals.get("GEMINI_API_KEY"):
        base_settings = base_settings.model_copy(
            update={"gemini_api_key": SecretStr(str(dotenv_vals["GEMINI_API_KEY"]).strip())}
        )
    fb_gemini = dotenv_vals.get("GEMINI_API_KEY_FALL_BACK") or dotenv_vals.get("GEMINI_API_KEY_FALLBACK")
    if fb_gemini:
        base_settings = base_settings.model_copy(
            update={"gemini_api_key_fallback": SecretStr(str(fb_gemini).strip())}
        )
    if not base_settings.gemini_api_key and not base_settings.gemini_api_key_fallback:
        raise RuntimeError("Missing GEMINI_API_KEY or GEMINI_API_KEY_FALL_BACK in backend/.env")

    ollama_tags = _probe_ollama_models(base_settings.ollama_base_url)
    embed_model = _pick_model(ollama_tags, base_settings.embedding_model, "nomic-embed")

    settings = base_settings.model_copy(
        update={
            "embedding_model": embed_model,
            "fallback_min_vector_similarity": 0.38,
            "reranker_url": None,  # Local Ollama provides embeddings; rerank falls back cleanly to pg RRF
        }
    )

    embeddings = NomicOllamaEmbeddingAdapter(settings.ollama_base_url, settings.embedding_model)
    results: dict[str, Any] = {
        "ollama_tags": ollama_tags,
        "embedding_model": embed_model,
        "primary_llm_model": settings.primary_llm_model,
        "fallback_llm_model": settings.fallback_llm_model if settings.fallback_llm_api_key else None,
    }

    # Check 1: Live Local Ollama Nomic Embedding (768-dim)
    qvec = await embeddings.aembed_query("Xét nghiệm HbA1c 6.2% nghĩa là gì?")
    assert len(qvec) == 768, f"Expected 768 dims, got {len(qvec)}"
    results["check1_ollama_nomic_embed"] = {"pass": True, "dims": len(qvec)}

    async_engine = create_async_engine(db_url)
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)
    owner_id, other_id = uuid4(), uuid4()
    session_id: UUID | None = None

    try:
        # Check 2: Real PostgreSQL Ingestion + Hybrid RRF Search
        records = [
            CorpusRecord(
                external_id="LIVE_E2E_HBA1C",
                title="Hướng dẫn Đái tháo đường Bộ Y tế / ADA",
                source_name="Live E2E Test KB",
                source_url="https://vitap.local/live/hba1c",
                aliases=["HbA1c", "A1C", "tiền tiểu đường"],
                content=(
                    "Chỉ số HbA1c (A1C) đo mức đường huyết trung bình trong 2 đến 3 tháng qua. "
                    "Bình thường dưới 5.7%; tiền tiểu đường từ 5.7% đến 6.4% (ví dụ 6.2%); "
                    "ngưỡng nghi ngờ đái tháo đường từ 6.5% trở lên và cần đi khám bác sĩ."
                ),
            ),
            CorpusRecord(
                external_id="LIVE_E2E_DEXTRO",
                title="Dextromethorphan – rượu bia",
                source_name="Live E2E Test KB",
                source_url="https://vitap.local/live/dextro",
                aliases=["Dextromethorphan", "rượu bia"],
                chunk_strategy="single",
                extra={"severity": "RED"},
                content=(
                    "Mức độ cảnh báo: ĐỎ (RED). Tránh uống rượu bia khi đang dùng Dextromethorphan "
                    "vì làm tăng ức chế thần kinh trung ương, gây buồn ngủ và chóng mặt."
                ),
            ),
            CorpusRecord(
                external_id="LIVE_E2E_PARA",
                title="Thông tin thuốc Paracetamol",
                source_name="Live E2E Test KB",
                source_url="https://vitap.local/live/para",
                aliases=["Paracetamol", "Acetaminophen"],
                content=(
                    "Paracetamol dùng giảm đau, hạ sốt. Liều tham khảo người lớn 500mg mỗi 4-6 giờ, "
                    "không vượt quá 4000mg/ngày và tránh dùng chung với rượu."
                ),
            ),
        ]
        ingest_report = await ingest_records(
            iter(records),
            async_engine,
            embeddings,
            HybridChunker(None),
            dim=768,
        )
        assert ingest_report.documents == 3 and not ingest_report.failed, ingest_report

        krepo = KnowledgeRepository(vector_k=25, lexical_k=25, rrf_k=60, top_n=15)
        async with session_factory() as db:
            async with db.begin_nested():
                hybrid_hits = await krepo.hybrid_search(db, "Xét nghiệm HbA1c 6.2% nghĩa là gì?", qvec)
                lex_hits = await krepo.lexical_search(db, "Dextromethorphan rượu")
        assert hybrid_hits and "HbA1c" in hybrid_hits[0].content, hybrid_hits
        assert lex_hits and any("Dextromethorphan" in h.content for h in lex_hits), lex_hits
        results["check2_pg_ingest_and_rrf"] = {
            "pass": True,
            "ingested_docs": ingest_report.documents,
            "ingested_chunks": ingest_report.chunks,
            "top_hybrid_title": hybrid_hits[0].title,
            "top_hybrid_vec_sim": round(hybrid_hits[0].vector_similarity or 0.0, 4),
            "top_hybrid_lex_score": round(hybrid_hits[0].lexical_score or 0.0, 4),
            "lexical_hits": len(lex_hits),
        }
        print("CHECK2_DIAGNOSTIC:", json.dumps(results["check2_pg_ingest_and_rrf"], ensure_ascii=False))

        # Setup test users & consent in PostgreSQL
        async with async_engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO users (id, email, password_hash) VALUES (:id, :email, 'unused'), (:id2, :email2, 'unused')"),
                {"id": owner_id, "email": f"{owner_id}@e2e.test", "id2": other_id, "email2": f"{other_id}@e2e.test"},
            )
            await conn.execute(
                text(
                    "INSERT INTO user_consents (id, user_id, consent_version, scope, is_accepted) "
                    "VALUES (:cid, :uid, 'health-ai-v1', :scope, true)"
                ),
                {"cid": uuid4(), "uid": owner_id, "scope": CONSENT_SCOPE},
            )

        # Build real M3 container with live Gemini + optional OpenAI-compatible fallback + local Ollama Embeddings
        live_engine = build_default_engine(settings)
        container = build_container(
            health_context_provider=_EmptyHealthProvider(),
            interaction_checker=_EmptyInteractionChecker(),
            drug_resolver=_EmptyDrugResolver(),
            drug_directory=_EmptyDrugDirectory(),
            settings=settings,
            embeddings=embeddings,
            reranker=None,
            engine=live_engine,
        )
        container.retriever = KnowledgeRetriever(embeddings, krepo, None, settings)

        owner, other = _Principal(owner_id), _Principal(other_id)
        async with session_factory() as db:
            repo = ChatRepository(db)
            assert await repo.has_active_ai_consent(owner_id) is True
            assert await repo.has_active_ai_consent(other_id) is False

            svc = ChatService(db, container)
            sess = await svc.create_session(owner, "Live Postgres E2E", ContextMode.GENERAL)
            session_id = sess.id
            assert await repo.get_session(other_id, session_id) is None

            # Check 4: Live Gemini RAG answer persisted to Postgres
            rag_out = await svc.send_message(owner, session_id, "Xét nghiệm HbA1c 6.2% nghĩa là gì?", ContextMode.GENERAL)
            rag_asst = rag_out.assistant_message
            assert rag_asst.model_used == settings.primary_llm_model, rag_asst.model_used
            assert rag_asst.answer.answer_status in (AnswerStatus.ANSWERED, AnswerStatus.PARTIAL), rag_asst
            assert len(rag_asst.answer.citations) >= 1, rag_asst
            assert await repo.get_owned_message(other_id, rag_asst.id) is None
            fb = await repo.upsert_feedback(owner_id, rag_asst.id, FeedbackRating.THUMBS_UP.value, "Live OK")
            await db.commit()
            assert fb.rating == FeedbackRating.THUMBS_UP.value

            results["check4_live_gemini_rag"] = {
                "pass": True,
                "model_used": rag_asst.model_used,
                "answer_status": rag_asst.answer.answer_status.value,
                "warning_level": rag_asst.answer.warning_level.value,
                "citations": len(rag_asst.answer.citations),
                "preview": rag_asst.answer.content[:140],
            }

            # Check 5: Live Gemini 3.1 Flash-Lite Parametric Fallback (Hướng B, >= 7 words so short-followup doesn't prepend HbA1c)
            para_out = await svc.send_message(
                owner, session_id, "Thoát vị đĩa đệm cột sống thắt lưng là gì?", ContextMode.GENERAL
            )
            para_asst = para_out.assistant_message
            assert para_asst.answer.answer_status in (AnswerStatus.PARTIAL, AnswerStatus.NEEDS_CLINICIAN), para_asst
            assert para_asst.answer.warning_level in (WarningLevel.WARNING, WarningLevel.CRITICAL), para_asst
            assert PARAMETRIC_FALLBACK_NOTE in para_asst.answer.content
            results["check5_live_gemini_parametric"] = {
                "pass": True,
                "model_used": para_asst.model_used,
                "hit_primary_gemini": para_asst.model_used == settings.primary_llm_model,
                "answer_status": para_asst.answer.answer_status.value,
                "warning_level": para_asst.answer.warning_level.value,
                "preview": para_asst.answer.content[:140],
            }

            views, total_msgs = await repo.list_message_views(owner_id, session_id, page=1, page_size=20)
            assert total_msgs == 4 and len(views) == 4
            assert await repo.delete_session(owner_id, session_id) is True
            await db.commit()
            session_id = None
            results["check3_pg_chat_crud_zerotrust"] = {"pass": True, "messages_persisted_and_deleted": total_msgs}

        return results
    finally:
        async with async_engine.begin() as conn:
            if session_id is not None:
                await conn.execute(
                    text("DELETE FROM ai_feedback WHERE message_id IN (SELECT id FROM chat_messages WHERE session_id = :s)"),
                    {"s": session_id},
                )
                await conn.execute(
                    text("DELETE FROM message_citations WHERE message_id IN (SELECT id FROM chat_messages WHERE session_id = :s)"),
                    {"s": session_id},
                )
                await conn.execute(text("DELETE FROM chat_messages WHERE session_id = :s"), {"s": session_id})
                await conn.execute(text("DELETE FROM chat_sessions WHERE id = :s"), {"s": session_id})
            await conn.execute(text("DELETE FROM user_consents WHERE user_id IN (:u1, :u2)"), {"u1": owner_id, "u2": other_id})
            await conn.execute(text("DELETE FROM users WHERE id IN (:u1, :u2)"), {"u1": owner_id, "u2": other_id})
            await conn.execute(
                text(
                    "DELETE FROM knowledge_chunks WHERE document_id IN "
                    "(SELECT id FROM knowledge_documents WHERE source_name = 'Live E2E Test KB')"
                )
            )
            await conn.execute(text("DELETE FROM knowledge_documents WHERE source_name = 'Live E2E Test KB'"))
        await async_engine.dispose()


def main() -> None:
    report = asyncio.run(run_live_verification())
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
