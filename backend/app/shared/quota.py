"""Daily AI quota and public-demo registration guards (no extra DB tables)."""
from __future__ import annotations

from collections import defaultdict
import hmac
import threading
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import settings
from app.modules.ai_assistant.enums import MessageRole
from app.modules.ai_assistant.models import ChatMessages, ChatSessions
from app.modules.auth.models import User
from app.modules.medication.models import OcrJobs, Prescriptions

if TYPE_CHECKING:
    from app.shared.principal import Principal

VN_TZ = timezone(timedelta(hours=7))

_EXPLAIN_LOCK = threading.Lock()
_EXPLAIN_DAY_KEY: str = ""
_EXPLAIN_USER_COUNTS: dict[UUID, int] = defaultdict(int)
_EXPLAIN_GLOBAL_COUNT: int = 0


def reset_inmemory_quotas() -> None:
    """Clear in-memory explain daily counters (used between pytest runs)."""
    global _EXPLAIN_DAY_KEY, _EXPLAIN_GLOBAL_COUNT
    with _EXPLAIN_LOCK:
        _EXPLAIN_DAY_KEY = ""
        _EXPLAIN_USER_COUNTS.clear()
        _EXPLAIN_GLOBAL_COUNT = 0


def _vn_day_key(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(VN_TZ).strftime("%Y-%m-%d")


def _rollover_explain_day_locked(day_key: str) -> None:
    global _EXPLAIN_DAY_KEY, _EXPLAIN_GLOBAL_COUNT
    if _EXPLAIN_DAY_KEY != day_key:
        _EXPLAIN_DAY_KEY = day_key
        _EXPLAIN_USER_COUNTS.clear()
        _EXPLAIN_GLOBAL_COUNT = 0


def record_explain_usage(user_id: UUID, now: datetime | None = None) -> None:
    """Record one stateless /explain/interaction call under current Vietnam day."""
    global _EXPLAIN_GLOBAL_COUNT
    day_key = _vn_day_key(now)
    with _EXPLAIN_LOCK:
        _rollover_explain_day_locked(day_key)
        _EXPLAIN_USER_COUNTS[user_id] += 1
        _EXPLAIN_GLOBAL_COUNT += 1


def _get_explain_counts(user_id: UUID | None = None, now: datetime | None = None) -> tuple[int, int]:
    """Return (user_explain_count, global_explain_count) for current Vietnam day."""
    day_key = _vn_day_key(now)
    with _EXPLAIN_LOCK:
        _rollover_explain_day_locked(day_key)
        user_count = _EXPLAIN_USER_COUNTS.get(user_id, 0) if user_id is not None else 0
        return user_count, _EXPLAIN_GLOBAL_COUNT


def vn_day_start_utc(now: datetime | None = None) -> datetime:
    """Return 00:00:00+07:00 of the current Vietnam day converted to UTC."""
    current = (now or datetime.now(timezone.utc)).astimezone(VN_TZ)
    start_vn = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_vn.astimezone(timezone.utc)


def seconds_until_vn_midnight(now: datetime | None = None) -> int:
    """Return positive seconds remaining until next 00:00:00+07:00."""
    current = (now or datetime.now(timezone.utc)).astimezone(VN_TZ)
    next_midnight = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((next_midnight - current).total_seconds()))


def _global_ocr_count_stmt(day_start: datetime):
    return select(func.count(OcrJobs.id)).where(OcrJobs.created_at >= day_start)


def _global_chat_count_stmt(day_start: datetime):
    return select(func.count(ChatMessages.id)).where(
        ChatMessages.role == MessageRole.USER.value,
        ChatMessages.created_at >= day_start,
    )


def enforce_registration_guards(request: Request, db: Session) -> None:
    """Enforce optional invite code and public-demo user cap on registration."""
    from app.modules.auth.router import AuthError

    expected_invite = (settings.DEMO_INVITE_CODE or "").strip()
    if expected_invite:
        provided = (request.headers.get("x-demo-invite-code") or "").strip()
        if not hmac.compare_digest(
            provided.encode("utf-8"),
            expected_invite.encode("utf-8"),
        ):
            raise AuthError(403, "INVALID_INVITE_CODE", "Mã mời trải nghiệm không hợp lệ")

    if settings.MAX_REGISTERED_USERS > 0:
        total_users = db.scalar(select(func.count(User.id))) or 0
        if total_users >= settings.MAX_REGISTERED_USERS:
            raise AuthError(403, "REGISTRATION_CAP_REACHED", "Hệ thống demo đã đạt giới hạn tài khoản đăng ký")


def enforce_ocr_daily_quota(principal: Principal, db: Session, now: datetime | None = None) -> None:
    """Enforce per-principal and global daily OCR quotas (midnight Asia/Ho_Chi_Minh)."""
    per_principal_cap = settings.DAILY_OCR_QUOTA
    global_cap = settings.DAILY_AI_GLOBAL_QUOTA
    if per_principal_cap <= 0 and global_cap <= 0:
        return

    day_start = vn_day_start_utc(now)
    retry_headers = {"Retry-After": str(seconds_until_vn_midnight(now))}

    if per_principal_cap > 0 and principal.id is not None:
        owner_col = Prescriptions.guest_session_id if principal.kind == "GUEST" else Prescriptions.user_id
        used_ocr = db.scalar(
            select(func.count(OcrJobs.id))
            .join(Prescriptions, OcrJobs.prescription_id == Prescriptions.id)
            .where(owner_col == principal.id, OcrJobs.created_at >= day_start)
        ) or 0
        if used_ocr >= per_principal_cap:
            raise HTTPException(
                status_code=429,
                detail="Bạn đã đạt giới hạn lượt quét đơn thuốc trong ngày, vui lòng quay lại vào ngày mai",
                headers=retry_headers,
            )

    if global_cap > 0:
        _, global_explain = _get_explain_counts(now=now)
        global_used = (
            (db.scalar(_global_ocr_count_stmt(day_start)) or 0)
            + (db.scalar(_global_chat_count_stmt(day_start)) or 0)
            + global_explain
        )
        if global_used >= global_cap:
            raise HTTPException(
                status_code=429,
                detail="Hệ thống demo đã đạt giới hạn lượt AI trong ngày, vui lòng quay lại vào ngày mai",
                headers=retry_headers,
            )


async def check_chat_daily_quota_async(
    user_id: UUID,
    db: AsyncSession,
    now: datetime | None = None,
) -> tuple[bool, int]:
    """Check per-user chat/explain quota and global AI quota (midnight Asia/Ho_Chi_Minh)."""
    per_user_cap = settings.DAILY_CHAT_QUOTA
    global_cap = settings.DAILY_AI_GLOBAL_QUOTA
    if per_user_cap <= 0 and global_cap <= 0:
        return True, 0

    day_start = vn_day_start_utc(now)
    user_explain, global_explain = _get_explain_counts(user_id=user_id, now=now)

    if per_user_cap > 0:
        used_chat = (
            await db.scalar(
                select(func.count(ChatMessages.id))
                .join(ChatSessions, ChatMessages.session_id == ChatSessions.id)
                .where(
                    ChatSessions.user_id == user_id,
                    ChatMessages.role == MessageRole.USER.value,
                    ChatMessages.created_at >= day_start,
                )
            )
        ) or 0
        if (used_chat + user_explain) >= per_user_cap:
            return False, seconds_until_vn_midnight(now)

    if global_cap > 0:
        global_chat = (await db.scalar(_global_chat_count_stmt(day_start))) or 0
        global_ocr = (await db.scalar(_global_ocr_count_stmt(day_start))) or 0
        if (global_chat + global_ocr + global_explain) >= global_cap:
            return False, seconds_until_vn_midnight(now)

    return True, 0
