"""In-memory sliding-window rate limiter (accurate for single-worker deployments, e.g. --workers 1)."""
from collections import defaultdict, deque
import math
import threading
import time
from typing import Deque, Dict
from fastapi import HTTPException, Request

from app.core.config import settings

_LOCK = threading.Lock()
_BUCKETS: Dict[str, Deque[float]] = defaultdict(deque)
_MAX_BUCKETS = 10_000


def reset_rate_limits() -> None:
    """Clear all sliding-window buckets (used between pytest runs)."""
    with _LOCK:
        _BUCKETS.clear()


def get_client_ip(request: Request) -> str:
    """Extract client IP, honoring rightmost X-Forwarded-For behind 1-hop Caddy/Nginx when enabled."""
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            rightmost_ip = forwarded.split(",")[-1].strip()
            if rightmost_ip:
                return rightmost_ip[:45]
    if request.client and request.client.host:
        return request.client.host[:45]
    return "unknown"


def _evict_expired_buckets(cutoff: float) -> None:
    stale_keys = [k for k, q in _BUCKETS.items() if not q or q[-1] <= cutoff]
    for k in stale_keys:
        _BUCKETS.pop(k, None)


def enforce_rate_limit(scope: str, key: str, max_requests: int, window_seconds: int = 60) -> None:
    """Enforce max_requests per window_seconds for (scope, key); raise 429 with Retry-After."""
    if max_requests <= 0:
        return
    now = time.monotonic()
    cutoff = now - window_seconds
    bucket_key = f"{scope}:{key}"
    with _LOCK:
        if len(_BUCKETS) >= _MAX_BUCKETS and bucket_key not in _BUCKETS:
            _evict_expired_buckets(cutoff)
            while len(_BUCKETS) >= _MAX_BUCKETS:
                _BUCKETS.pop(next(iter(_BUCKETS)))
        bucket = _BUCKETS[bucket_key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= max_requests:
            retry_after = max(1, math.ceil(window_seconds - (now - bucket[0])))
            raise HTTPException(
                status_code=429,
                detail="Quá nhiều yêu cầu, vui lòng thử lại sau",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


def limit_guest_session(request: Request) -> None:
    enforce_rate_limit(
        "guest_session",
        get_client_ip(request),
        settings.GUEST_SESSION_RATE_LIMIT_PER_MINUTE,
    )


def limit_ocr_upload(request: Request) -> None:
    enforce_rate_limit(
        "ocr_upload",
        get_client_ip(request),
        settings.OCR_RATE_LIMIT_PER_MINUTE,
    )


def limit_auth_login(request: Request) -> None:
    enforce_rate_limit(
        "auth_login",
        get_client_ip(request),
        settings.AUTH_LOGIN_RATE_LIMIT_PER_MINUTE,
    )


def limit_auth_register(request: Request) -> None:
    enforce_rate_limit(
        "auth_register",
        get_client_ip(request),
        settings.AUTH_REGISTER_RATE_LIMIT_PER_MINUTE,
    )


def limit_interaction_check(request: Request) -> None:
    enforce_rate_limit(
        "interaction_check",
        get_client_ip(request),
        settings.INTERACTION_CHECK_RATE_LIMIT_PER_MINUTE,
    )
