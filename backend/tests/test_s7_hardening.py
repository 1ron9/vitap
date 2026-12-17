"""Sprint 7 Phase 1 hardening tests (rate limits, daily quotas, Turnstile, AU-02, PV-03)."""
import time

from app.core.config import settings
from app.shared import rate_limit


def test_auth_login_and_register_rate_limits(client, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_REGISTER_RATE_LIMIT_PER_MINUTE", 2)
    monkeypatch.setattr(settings, "AUTH_LOGIN_RATE_LIMIT_PER_MINUTE", 2)
    consent = {
        "is_accepted": True,
        "version": settings.USER_CONSENT_VERSION,
        "scope": "HEALTH_DATA_AND_AI_PROCESSING",
    }
    for idx in range(2):
        r = client.post(
            "/api/v1/auth/register",
            json={
                "email": f"rl{idx}@example.com",
                "password": "Password123!",
                "full_name": "Tester",
                "consent": consent,
            },
        )
        assert r.status_code == 201
    r3 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "rl2@example.com",
            "password": "Password123!",
            "full_name": "Tester",
            "consent": consent,
        },
    )
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1

    for _ in range(2):
        client.post(
            "/api/v1/auth/login",
            json={"email": "rl0@example.com", "password": "WrongPassword!"},
        )
    r_login = client.post(
        "/api/v1/auth/login",
        json={"email": "rl0@example.com", "password": "WrongPassword!"},
    )
    assert r_login.status_code == 429
    assert int(r_login.headers["Retry-After"]) >= 1

    # /refresh shares the auth_login rate-limit bucket so brute-force refresh attempts are also capped.
    r_refresh = client.post("/api/v1/auth/refresh", json={"refresh_token": "invalid-token"})
    assert r_refresh.status_code == 429
    assert int(r_refresh.headers["Retry-After"]) >= 1


def test_register_records_rightmost_proxy_ip_only_when_trusted(client, db_session, monkeypatch):
    from app.modules.auth.models import UserConsent

    consent = {
        "is_accepted": True,
        "version": settings.USER_CONSENT_VERSION,
        "scope": "HEALTH_DATA_AND_AI_PROCESSING",
    }
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    r_untrusted = client.post(
        "/api/v1/auth/register",
        headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.9"},
        json={
            "email": "noproxy@example.com",
            "password": "Password123!",
            "full_name": "NoProxy",
            "consent": consent,
        },
    )
    assert r_untrusted.status_code == 201
    row0 = db_session.query(UserConsent).order_by(UserConsent.consented_at.desc()).first()
    assert row0.ip_address != "203.0.113.9"

    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    r = client.post(
        "/api/v1/auth/register",
        headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.9"},
        json={
            "email": "proxy@example.com",
            "password": "Password123!",
            "full_name": "Proxy",
            "consent": consent,
        },
    )
    assert r.status_code == 201
    row = db_session.query(UserConsent).order_by(UserConsent.consented_at.desc()).first()
    assert row.ip_address == "203.0.113.9"


def test_evict_expired_buckets_caps_memory(monkeypatch):
    monkeypatch.setattr(rate_limit, "_MAX_BUCKETS", 5)
    now = time.monotonic()
    for i in range(6):
        rate_limit._BUCKETS[f"old:{i}"].append(now - 120)
    rate_limit.enforce_rate_limit("fresh", "client", max_requests=5, window_seconds=60)
    assert "fresh:client" in rate_limit._BUCKETS
    assert len(rate_limit._BUCKETS) == 1

    # Active-IP flood within the same window must also stay bounded by _MAX_BUCKETS
    for i in range(8):
        rate_limit.enforce_rate_limit("flood", f"ip-{i}", max_requests=5, window_seconds=60)
    assert len(rate_limit._BUCKETS) <= 5


def test_registration_cap_and_invite_code(client, monkeypatch):
    consent = {
        "is_accepted": True,
        "version": settings.USER_CONSENT_VERSION,
        "scope": "HEALTH_DATA_AND_AI_PROCESSING",
    }
    # Whitespace-only DEMO_INVITE_CODE must behave as disabled
    monkeypatch.setattr(settings, "DEMO_INVITE_CODE", "   ")
    assert client.post(
        "/api/v1/auth/register",
        json={
            "email": "inv0@example.com",
            "password": "Password123!",
            "full_name": "Inv0",
            "consent": consent,
        },
    ).status_code == 201

    monkeypatch.setattr(settings, "DEMO_INVITE_CODE", "VITAP-2026")
    r_no_code = client.post(
        "/api/v1/auth/register",
        json={
            "email": "inv1@example.com",
            "password": "Password123!",
            "full_name": "Inv",
            "consent": consent,
        },
    )
    assert r_no_code.status_code == 403

    r_ok = client.post(
        "/api/v1/auth/register",
        headers={"X-Demo-Invite-Code": "VITAP-2026"},
        json={
            "email": "inv1@example.com",
            "password": "Password123!",
            "full_name": "Inv",
            "consent": consent,
        },
    )
    assert r_ok.status_code == 201

    monkeypatch.setattr(settings, "MAX_REGISTERED_USERS", 2)
    r_cap = client.post(
        "/api/v1/auth/register",
        headers={"X-Demo-Invite-Code": "VITAP-2026"},
        json={
            "email": "inv2@example.com",
            "password": "Password123!",
            "full_name": "Inv2",
            "consent": consent,
        },
    )
    assert r_cap.status_code == 403


def test_ocr_daily_quota_enforces_vn_day_boundary(db_session, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    import pytest
    from fastapi import HTTPException

    from app.modules.auth.models import User
    from app.modules.medication.models import OcrJobs, Prescriptions
    from app.shared.principal import Principal
    from app.shared.quota import enforce_ocr_daily_quota, vn_day_start_utc

    monkeypatch.setattr(settings, "DAILY_OCR_QUOTA", 1)
    monkeypatch.setattr(settings, "DAILY_AI_GLOBAL_QUOTA", 0)
    uid = uuid4()
    db_session.add(User(id=uid, email="quota@example.com", password_hash="x", role="USER", status="ACTIVE"))
    db_session.flush()
    p = Principal("USER", uid)

    rx_old = Prescriptions(id=uuid4(), user_id=uid, is_guest=False, status="COMPLETED", original_file_url="a" * 32)
    db_session.add(rx_old)
    db_session.flush()
    db_session.add(
        OcrJobs(
            id=uuid4(),
            prescription_id=rx_old.id,
            status="COMPLETED",
            created_at=vn_day_start_utc() - timedelta(minutes=5),
        )
    )
    db_session.commit()
    enforce_ocr_daily_quota(p, db_session)  # yesterday VN time must not count

    rx_today = Prescriptions(id=uuid4(), user_id=uid, is_guest=False, status="PENDING", original_file_url="b" * 32)
    db_session.add(rx_today)
    db_session.flush()
    db_session.add(
        OcrJobs(
            id=uuid4(),
            prescription_id=rx_today.id,
            status="PENDING",
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        enforce_ocr_daily_quota(p, db_session)
    assert exc.value.status_code == 429
    assert 1 <= int(exc.value.headers["Retry-After"]) <= 86400


def test_global_ai_quota_and_chat_daily_quota_async(db_session, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from fastapi.testclient import TestClient

    from app.modules.ai_assistant.models import ChatMessages, ChatSessions
    from app.modules.auth.models import User
    from app.modules.medication.models import OcrJobs, Prescriptions
    from app.shared.quota import check_chat_daily_quota_async, vn_day_start_utc
    from sandbox.vt4_ai_lab.run_m3_local import DRUG_AMLODIPINE_ID, DRUG_SIMVASTATIN_ID, build_local_app

    class _AsyncSessionShim:
        def __init__(self, sync_db):
            self._db = sync_db

        async def scalar(self, stmt):
            return self._db.scalar(stmt)

    uid = uuid4()
    other_uid = uuid4()
    db_session.add_all([
        User(id=uid, email="chatq1@example.com", password_hash="x", role="USER", status="ACTIVE"),
        User(id=other_uid, email="chatq2@example.com", password_hash="x", role="USER", status="ACTIVE"),
    ])
    db_session.flush()
    sess = ChatSessions(id=uuid4(), user_id=uid, context_mode="GENERAL")
    db_session.add(sess)
    db_session.flush()
    # Yesterday message + assistant message must not count toward user's today USER quota
    db_session.add_all([
        ChatMessages(id=uuid4(), session_id=sess.id, role="USER", content="old", created_at=vn_day_start_utc() - timedelta(minutes=1)),
        ChatMessages(id=uuid4(), session_id=sess.id, role="ASSISTANT", content="reply", created_at=datetime.now(timezone.utc)),
        ChatMessages(id=uuid4(), session_id=sess.id, role="USER", content="today1", created_at=datetime.now(timezone.utc)),
    ])
    rx = Prescriptions(id=uuid4(), user_id=other_uid, is_guest=False, status="COMPLETED", original_file_url="c" * 32)
    db_session.add(rx)
    db_session.flush()
    db_session.add(OcrJobs(id=uuid4(), prescription_id=rx.id, status="COMPLETED", created_at=datetime.now(timezone.utc)))
    db_session.commit()

    shim = _AsyncSessionShim(db_session)

    # 1. Quota disabled -> always allowed
    monkeypatch.setattr(settings, "DAILY_CHAT_QUOTA", 0)
    monkeypatch.setattr(settings, "DAILY_AI_GLOBAL_QUOTA", 0)
    ok, retry = asyncio.run(check_chat_daily_quota_async(uid, shim))
    assert ok is True and retry == 0

    # 2. User chat quota == 1 reached -> blocked
    monkeypatch.setattr(settings, "DAILY_CHAT_QUOTA", 1)
    ok, retry = asyncio.run(check_chat_daily_quota_async(uid, shim))
    assert ok is False and 1 <= retry <= 86400

    # 3. Global AI quota == 2 reached (1 user chat + 1 other user's OCR today) -> blocked even with high per-user quota
    monkeypatch.setattr(settings, "DAILY_CHAT_QUOTA", 10)
    monkeypatch.setattr(settings, "DAILY_AI_GLOBAL_QUOTA", 2)
    ok, retry = asyncio.run(check_chat_daily_quota_async(uid, shim))
    assert ok is False and 1 <= retry <= 86400

    # 4. Router wiring blocks both send_message and explain_interaction with 429 (and allows when True)
    local_app = build_local_app(mode="mock", rate_limit_per_minute=20)
    state = {"allow": True, "calls": 0}

    async def _toggle_quota(_user_id, _db):
        state["calls"] += 1
        return (True, 0) if state["allow"] else (False, 120)

    local_app.state.m3_container.daily_quota_checker = _toggle_quota
    m3_client = TestClient(local_app)
    sid = m3_client.post("/api/v1/ai/chat/sessions", json={}).json()["id"]
    assert m3_client.post(
        "/api/v1/ai/explain/interaction",
        json={"drug_a_id": str(DRUG_AMLODIPINE_ID), "drug_b_id": str(DRUG_SIMVASTATIN_ID)},
    ).status_code == 200

    state["allow"] = False
    r_chat = m3_client.post(f"/api/v1/ai/chat/sessions/{sid}/messages", json={"content": "Xin chào"})
    assert r_chat.status_code == 429
    assert "quay lại vào ngày mai" in r_chat.json()["error"]["message"]
    r_explain = m3_client.post(
        "/api/v1/ai/explain/interaction",
        json={"drug_a_id": str(DRUG_AMLODIPINE_ID), "drug_b_id": str(DRUG_SIMVASTATIN_ID)},
    )
    assert r_explain.status_code == 429
    assert "quay lại vào ngày mai" in r_explain.json()["error"]["message"]
    assert state["calls"] == 3


def test_turnstile_disabled_is_noop(client, monkeypatch):
    for blank in ("", "   \t "):
        monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", blank)
        r = client.post(
            "/api/v1/guest-sessions",
            json={"consent_accepted": True, "consent_version": settings.GUEST_CONSENT_VERSION},
        )
        assert r.status_code == 201


def test_turnstile_enabled_blocks_missing_and_network_error_and_allows_valid(client, monkeypatch):
    import httpx

    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "secret-key")
    payload = {"consent_accepted": True, "consent_version": settings.GUEST_CONSENT_VERSION}

    # Missing token blocked on /guest-sessions, /auth/register, and /auth/login
    assert client.post("/api/v1/guest-sessions", json=payload).status_code == 403
    assert client.post(
        "/api/v1/auth/register",
        json={
            "email": "turn@example.com",
            "password": "Password123!",
            "full_name": "Turn",
            "consent": {
                "is_accepted": True,
                "version": settings.USER_CONSENT_VERSION,
                "scope": "HEALTH_DATA_AND_AI_PROCESSING",
            },
        },
    ).status_code == 403
    assert client.post(
        "/api/v1/auth/login",
        json={"email": "turn@example.com", "password": "Password123!"},
    ).status_code == 403

    # Upstream network error -> fail closed 403 (never 500)
    def _boom(*args, **kwargs):
        raise httpx.ConnectError("network down")

    monkeypatch.setattr(httpx, "post", _boom)
    r_err = client.post("/api/v1/guest-sessions", headers={"X-Turnstile-Token": "tok"}, json=payload)
    assert r_err.status_code == 403

    # Valid response -> 201
    class _OkResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"success": True}

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _OkResp())
    r_ok = client.post("/api/v1/guest-sessions", headers={"X-Turnstile-Token": "tok"}, json=payload)
    assert r_ok.status_code == 201


def test_au02_consent_revoke_blocks_ai_and_ocr_and_is_idempotent(client, db_session):
    from uuid import UUID
    import pytest
    from app.modules.auth.router import AuthError
    from app.shared.principal import require_ai_consent
    from app.modules.auth.models import User

    consent = {
        "is_accepted": True,
        "version": settings.USER_CONSENT_VERSION,
        "scope": "HEALTH_DATA_AND_AI_PROCESSING",
    }
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "revoke@example.com",
            "password": "Password123!",
            "full_name": "Revoke",
            "consent": consent,
        },
    )
    assert reg.status_code == 201
    user_id = UUID(reg.json()["id"])
    tok = client.post(
        "/api/v1/auth/login",
        json={"email": "revoke@example.com", "password": "Password123!"},
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {tok}"}

    # Before revoke: health preferences AI context is available
    assert client.get("/api/v1/health/preferences", headers=headers).json()["ai_context_available"] is True

    # Revoke twice -> idempotent 204
    assert client.post("/api/v1/auth/consent/revoke", headers=headers).status_code == 204
    assert client.post("/api/v1/auth/consent/revoke", headers=headers).status_code == 204

    # Immediately reflected across M1 Health, M2 OCR, and M3 AI consent guard
    r_prefs = client.get("/api/v1/health/preferences", headers=headers)
    assert r_prefs.status_code == 200 and r_prefs.json()["ai_context_available"] is False

    r_ocr = client.post(
        "/api/v1/prescriptions/ocr",
        headers=headers,
        files={"image_file": ("rx.jpg", b"\xff\xd8\xff", "image/jpeg")},
    )
    assert r_ocr.status_code == 403

    user_obj = db_session.get(User, user_id)
    with pytest.raises(AuthError) as exc:
        require_ai_consent(user=user_obj, db=db_session)
    assert exc.value.status_code == 403 and exc.value.code == "CONSENT_REQUIRED"


def test_pv03_expired_guest_prescription_queues_delete_and_removes_file(db_session, tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication.models import Prescriptions
    from app.workers import runner
    from app.workers.models import BackgroundJob

    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication import router as med_router

    monkeypatch.setattr(settings, "STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", LocalPrivateStorage(str(tmp_path)))
    storage = LocalPrivateStorage(str(tmp_path))
    key = storage.put(b"\xff\xd8\xff\xd9")
    keep_key = storage.put(b"\xff\xd8\xff\xd9")
    assert (tmp_path / key).exists()
    assert (tmp_path / keep_key).exists()

    # Same-day earlier and future UTC times catch the SQLite ' ' vs 'T' string-comparison bug
    rx = Prescriptions(
        id=uuid4(),
        is_guest=True,
        status="COMPLETED",
        original_file_url=key,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=10),
    )
    rx_active = Prescriptions(
        id=uuid4(),
        is_guest=True,
        status="COMPLETED",
        original_file_url=keep_key,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db_session.add_all([rx, rx_active])
    db_session.commit()

    monkeypatch.setattr(runner, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    runner._queue_expired_prescription_files()

    db_session.refresh(rx)
    db_session.refresh(rx_active)
    assert rx.original_file_url is None
    assert rx_active.original_file_url == keep_key
    job = db_session.query(BackgroundJob).filter_by(kind="DELETE_FILE").first()
    assert job is not None and job.payload["storage_key"] == key
    storage.delete(key)
    assert not (tmp_path / key).exists()


def test_invite_code_handles_non_ascii_header_without_500(client, db_session, monkeypatch):
    from types import SimpleNamespace
    import pytest
    from app.modules.auth.router import AuthError
    from app.shared.quota import enforce_registration_guards

    monkeypatch.setattr(settings, "DEMO_INVITE_CODE", "VITAP-2026")
    # 1. Raw non-ASCII bytes via ASGI/Starlette (latin-1 decoded header on server)
    r = client.post(
        "/api/v1/auth/register",
        headers=[(b"x-demo-invite-code", b"M\xc3\xa3-2026")],
        json={
            "email": "nonascii@example.com",
            "password": "Password123!",
            "full_name": "Tester",
            "consent": {
                "is_accepted": True,
                "version": settings.USER_CONSENT_VERSION,
                "scope": "HEALTH_DATA_AND_AI_PROCESSING",
            },
        },
    )
    assert r.status_code == 403

    # 2. Direct Unicode check (including non-ASCII DEMO_INVITE_CODE)
    monkeypatch.setattr(settings, "DEMO_INVITE_CODE", "MÃ-VITAP")
    with pytest.raises(AuthError) as exc:
        enforce_registration_guards(SimpleNamespace(headers={"x-demo-invite-code": "MÃ-KHÁC"}), db_session)
    assert exc.value.status_code == 403
    enforce_registration_guards(SimpleNamespace(headers={"x-demo-invite-code": "MÃ-VITAP"}), db_session)


def test_auth_rate_limit_proxy_ip_grouping_and_spoof_isolation(client, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_LOGIN_RATE_LIMIT_PER_MINUTE", 2)
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    # Different spoofed leftmost IPs sharing the same rightmost proxy client IP share one bucket
    assert client.post(
        "/api/v1/auth/login",
        headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.9"},
        json={"email": "a@example.com", "password": "wrong"},
    ).status_code == 401
    assert client.post(
        "/api/v1/auth/login",
        headers={"X-Forwarded-For": "2.2.2.2, 203.0.113.9"},
        json={"email": "a@example.com", "password": "wrong"},
    ).status_code == 401
    assert client.post(
        "/api/v1/auth/login",
        headers={"X-Forwarded-For": "3.3.3.3, 203.0.113.9"},
        json={"email": "a@example.com", "password": "wrong"},
    ).status_code == 429

    # When TRUST_PROXY_HEADERS=False, varying X-Forwarded-For cannot evade direct client IP bucket
    rate_limit.reset_rate_limits()
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    for fake_ip in ("10.0.0.1", "10.0.0.2"):
        assert client.post(
            "/api/v1/auth/login",
            headers={"X-Forwarded-For": fake_ip},
            json={"email": "a@example.com", "password": "wrong"},
        ).status_code == 401
    assert client.post(
        "/api/v1/auth/login",
        headers={"X-Forwarded-For": "10.0.0.3"},
        json={"email": "a@example.com", "password": "wrong"},
    ).status_code == 429


def test_vn_midnight_rollover_and_guest_http_ocr_quota(client, tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from io import BytesIO
    from PIL import Image
    from app.shared.quota import seconds_until_vn_midnight, vn_day_start_utc

    before_midnight_vn = datetime(2026, 12, 17, 16, 59, 59, tzinfo=timezone.utc)  # 23:59:59+07:00
    after_midnight_vn = datetime(2026, 12, 17, 17, 0, 0, tzinfo=timezone.utc)   # 00:00:00+07:00
    assert vn_day_start_utc(before_midnight_vn) == datetime(2026, 12, 16, 17, 0, 0, tzinfo=timezone.utc)
    assert vn_day_start_utc(after_midnight_vn) == datetime(2026, 12, 17, 17, 0, 0, tzinfo=timezone.utc)
    assert seconds_until_vn_midnight(before_midnight_vn) == 1
    assert seconds_until_vn_midnight(after_midnight_vn) == 86400

    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication import router as med_router

    monkeypatch.setattr(settings, "STORAGE_ROOT", str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", LocalPrivateStorage(str(tmp_path)))
    monkeypatch.setattr(settings, "OCR_RATE_LIMIT_PER_MINUTE", 0)
    monkeypatch.setattr(settings, "DAILY_OCR_QUOTA", 1)
    monkeypatch.setattr(settings, "DAILY_AI_GLOBAL_QUOTA", 0)

    guest_tok = client.post(
        "/api/v1/guest-sessions",
        json={"consent_accepted": True, "consent_version": settings.GUEST_CONSENT_VERSION},
    ).json()["guest_token"]

    buf = BytesIO()
    Image.new("RGB", (32, 32), color="white").save(buf, format="JPEG")
    img_bytes = buf.getvalue()

    r1 = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": guest_tok},
        files={"image_file": ("rx.jpg", img_bytes, "image/jpeg")},
    )
    assert r1.status_code == 202
    r2 = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": guest_tok},
        files={"image_file": ("rx.jpg", img_bytes, "image/jpeg")},
    )
    assert r2.status_code == 429

    # Global quota = 1 blocks another user even when per-user quota is higher
    monkeypatch.setattr(settings, "DAILY_OCR_QUOTA", 10)
    monkeypatch.setattr(settings, "DAILY_AI_GLOBAL_QUOTA", 1)
    guest_tok2 = client.post(
        "/api/v1/guest-sessions",
        json={"consent_accepted": True, "consent_version": settings.GUEST_CONSENT_VERSION},
    ).json()["guest_token"]
    r3 = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": guest_tok2},
        files={"image_file": ("rx.jpg", img_bytes, "image/jpeg")},
    )
    assert r3.status_code == 429


def test_turnstile_additional_failure_modes_and_cf_header(client, monkeypatch):
    import httpx

    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "secret-key")
    payload = {"consent_accepted": True, "consent_version": settings.GUEST_CONSENT_VERSION}

    class _HttpErrResp:
        def raise_for_status(self):
            req = httpx.Request("POST", "https://challenges.cloudflare.com/turnstile/v0/siteverify")
            raise httpx.HTTPStatusError("bad upstream", request=req, response=httpx.Response(500, request=req))

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _HttpErrResp())
    assert client.post("/api/v1/guest-sessions", headers={"CF-Turnstile-Response": "tok"}, json=payload).status_code == 403

    class _BadJsonResp:
        def raise_for_status(self):
            pass

        def json(self):
            raise ValueError("invalid json")

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _BadJsonResp())
    assert client.post("/api/v1/guest-sessions", headers={"CF-Turnstile-Response": "tok"}, json=payload).status_code == 403

    class _FalseResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"success": False}

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _FalseResp())
    assert client.post("/api/v1/guest-sessions", headers={"CF-Turnstile-Response": "tok"}, json=payload).status_code == 403

    class _OkResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"success": True}

    posted = []

    def _capture_post(*a, **kw):
        posted.append(kw.get("data", {}))
        return _OkResp()

    monkeypatch.setattr(httpx, "post", _capture_post)
    assert client.post("/api/v1/guest-sessions", headers={"CF-Turnstile-Response": "tok"}, json=payload).status_code == 201
    assert posted[-1]["remoteip"] != "unknown"

    from types import SimpleNamespace
    from app.shared.turnstile import verify_turnstile_if_enabled

    verify_turnstile_if_enabled(SimpleNamespace(headers={"x-turnstile-token": "tok"}, client=None))
    assert "remoteip" not in posted[-1]

    # Whitespace-only X-Turnstile-Token must fall back to CF-Turnstile-Response
    verify_turnstile_if_enabled(
        SimpleNamespace(headers={"x-turnstile-token": "   ", "cf-turnstile-response": "fallback-tok"}, client=None)
    )
    assert posted[-1]["response"] == "fallback-tok"


def test_au02_revoke_blocks_m3_http_router_immediately(client, db_session):
    from types import SimpleNamespace
    from uuid import UUID
    from fastapi.testclient import TestClient
    from app.modules.ai_assistant.container import build_container
    from app.modules.ai_assistant.enums import CONSENT_SCOPE
    from app.modules.ai_assistant.integration import RawHealthContext
    from app.modules.ai_assistant.router import create_ai_assistant_router

    consent = {
        "is_accepted": True,
        "version": settings.USER_CONSENT_VERSION,
        "scope": CONSENT_SCOPE,
    }
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "m3rev@example.com", "password": "Password123!", "full_name": "M3Rev", "consent": consent},
    )
    user_id = UUID(reg.json()["id"])
    tok = client.post("/api/v1/auth/login", json={"email": "m3rev@example.com", "password": "Password123!"}).json()["access_token"]
    assert client.post("/api/v1/auth/consent/revoke", headers={"Authorization": f"Bearer {tok}"}).status_code == 204

    class _HealthStub:
        async def get_context(self, uid):
            return RawHealthContext(user_id=uid, available=False)

    class _SyncAsAsync:
        def __init__(self, sync_db):
            self._db = sync_db

        async def execute(self, stmt, params=None):
            if params and "u" in params and isinstance(params["u"], UUID):
                params = {**params, "u": str(params["u"]).replace("-", "")}
            return self._db.execute(stmt, params or {})

        async def scalar(self, stmt):
            return self._db.scalar(stmt)

    from fastapi import FastAPI
    from app.modules.ai_assistant.errors import register_exception_handlers

    m3_app = FastAPI()
    register_exception_handlers(m3_app)
    m3_app.include_router(
        create_ai_assistant_router(
            get_principal=lambda: SimpleNamespace(user_id=user_id, is_guest=False),
            get_db_session=lambda: _SyncAsAsync(db_session),
            container=build_container(health_context_provider=_HealthStub()),
        )
    )
    m3_client = TestClient(m3_app)
    r_m3 = m3_client.get("/api/v1/ai/chat/sessions")
    assert r_m3.status_code == 403
    assert r_m3.json()["error"]["code"] == "CONSENT_REQUIRED"


def test_explain_interaction_usage_metered_in_daily_and_global_quotas(db_session, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from fastapi.testclient import TestClient

    from app.modules.auth.models import User
    from app.shared.quota import check_chat_daily_quota_async, record_explain_usage, reset_inmemory_quotas
    from sandbox.vt4_ai_lab.run_m3_local import DRUG_AMLODIPINE_ID, DRUG_SIMVASTATIN_ID, build_local_app

    class _AsyncSessionShim:
        def __init__(self, sync_db):
            self._db = sync_db

        async def scalar(self, stmt):
            return self._db.scalar(stmt)

    reset_inmemory_quotas()
    uid = uuid4()
    other_uid = uuid4()
    db_session.add_all([
        User(id=uid, email="expq1@example.com", password_hash="x", role="USER", status="ACTIVE"),
        User(id=other_uid, email="expq2@example.com", password_hash="x", role="USER", status="ACTIVE"),
    ])
    db_session.commit()

    shim = _AsyncSessionShim(db_session)
    monkeypatch.setattr(settings, "DAILY_CHAT_QUOTA", 1)
    monkeypatch.setattr(settings, "DAILY_AI_GLOBAL_QUOTA", 1)

    now_vn = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
    ok0, _ = asyncio.run(check_chat_daily_quota_async(uid, shim, now=now_vn))
    assert ok0 is True

    record_explain_usage(uid, now=now_vn)
    ok_user, retry_user = asyncio.run(check_chat_daily_quota_async(uid, shim, now=now_vn))
    assert ok_user is False and 1 <= retry_user <= 86400

    # Global quota also blocks another user on the same VN day
    ok_other, _ = asyncio.run(check_chat_daily_quota_async(other_uid, shim, now=now_vn))
    assert ok_other is False

    # Next VN day resets the in-memory counter automatically
    next_vn_day = now_vn + timedelta(hours=3)  # 18:00 UTC == 01:00+07:00 next day
    ok_next, _ = asyncio.run(check_chat_daily_quota_async(uid, shim, now=next_vn_day))
    assert ok_next is True

    # End-to-end router wiring increments explain usage after explain_interaction
    reset_inmemory_quotas()
    local_app = build_local_app(mode="mock", rate_limit_per_minute=20)
    recorded = []
    local_app.state.m3_container.on_explain_used = lambda user_id: recorded.append(user_id)
    m3_client = TestClient(local_app)
    r_exp = m3_client.post(
        "/api/v1/ai/explain/interaction",
        json={"drug_a_id": str(DRUG_AMLODIPINE_ID), "drug_b_id": str(DRUG_SIMVASTATIN_ID)},
    )
    assert r_exp.status_code == 200
    assert len(recorded) == 1
