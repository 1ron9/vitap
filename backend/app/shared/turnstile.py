"""Optional Cloudflare Turnstile verification (no-op when TURNSTILE_SECRET_KEY is blank)."""
from __future__ import annotations

import httpx
from fastapi import Request

from app.core.config import settings
from app.shared.rate_limit import get_client_ip

_TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def verify_turnstile_if_enabled(request: Request) -> None:
    """Verify Turnstile token from headers when TURNSTILE_SECRET_KEY is configured."""
    secret = (settings.TURNSTILE_SECRET_KEY or "").strip()
    if not secret:
        return

    from app.modules.auth.router import AuthError

    token = (
        (request.headers.get("x-turnstile-token") or "").strip()
        or (request.headers.get("cf-turnstile-response") or "").strip()
    )
    if not token:
        raise AuthError(403, "CAPTCHA_FAILED", "Thiếu xác thực bảo mật Turnstile")

    payload = {
        "secret": secret,
        "response": token,
    }
    client_ip = get_client_ip(request)
    if client_ip != "unknown":
        payload["remoteip"] = client_ip

    try:
        resp = httpx.post(
            _TURNSTILE_VERIFY_URL,
            data=payload,
            timeout=5.0,
        )
        resp.raise_for_status()
        body = resp.json()
    except (httpx.HTTPError, ValueError):
        raise AuthError(403, "CAPTCHA_FAILED", "Xác thực bảo mật Turnstile thất bại") from None

    if not isinstance(body, dict) or body.get("success") is not True:
        raise AuthError(403, "CAPTCHA_FAILED", "Xác thực bảo mật Turnstile thất bại")
