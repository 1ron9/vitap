"""HTTP client gọi bge-reranker-v2-m3 chạy trên Kaggle/Colab qua Ngrok (thiết kế §5.2), timeout cứng 3s.

Contract với notebook của Phong:
    POST {RERANKER_URL}/rerank
    {"query": "<str>", "documents": ["<str>", ...]}
 -> {"scores": [<float 0..1>, ...]}   # cùng thứ tự `documents`, đã chuẩn hóa (sigmoid)
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)


class RerankerUnavailable(Exception):
    """Reranker timeout/lỗi mạng/phản hồi sai → caller phải rơi về kết quả RRF."""


class RerankerPort(Protocol):
    async def score(self, query: str, documents: Sequence[str]) -> list[float]: ...


class BgeRerankerClient:
    def __init__(
        self,
        base_url: str,
        timeout_s: float = 3.0,
        client: httpx.AsyncClient | None = None,
        *,
        failure_threshold: int = 3,
        recovery_timeout_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if recovery_timeout_s < 0:
            raise ValueError("recovery_timeout_s must be >= 0")
        self._url = base_url.rstrip("/") + "/rerank"
        self._timeout = timeout_s
        self._client = client
        self._owned_client: httpx.AsyncClient | None = None
        self._owned_loop: asyncio.AbstractEventLoop | None = None
        self._headers = {"ngrok-skip-browser-warning": "true"}  # bỏ trang cảnh báo của ngrok free tier
        self._failure_threshold = failure_threshold
        self._recovery_timeout_s = recovery_timeout_s
        self._clock = clock
        self._consecutive_failures = 0
        self._opened_until: float | None = None

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def is_circuit_open(self) -> bool:
        return self._opened_until is not None and self._clock() < self._opened_until

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._opened_until = None

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._failure_threshold:
            self._opened_until = self._clock() + self._recovery_timeout_s
            logger.warning(
                "Reranker circuit opened for %.1fs after %d failures",
                self._recovery_timeout_s,
                self._consecutive_failures,
            )

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        loop = asyncio.get_running_loop()
        if self._owned_client is None or self._owned_client.is_closed or self._owned_loop is not loop:
            self._owned_client = httpx.AsyncClient(timeout=self._timeout)
            self._owned_loop = loop
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
        self._owned_client = None
        self._owned_loop = None

    async def score(self, query: str, documents: Sequence[str]) -> list[float]:
        if not documents:
            return []
        if self.is_circuit_open:
            raise RerankerUnavailable("reranker circuit breaker open")
        payload = {"query": query, "documents": list(documents)}
        try:
            http_client = self._get_client()
            resp = await http_client.post(self._url, json=payload, headers=self._headers, timeout=self._timeout)
            resp.raise_for_status()
            scores = resp.json()["scores"]
        except (httpx.HTTPError, TimeoutError, KeyError, ValueError, TypeError) as exc:  # gồm cả TimeoutException
            self._record_failure()
            logger.warning("Reranker unavailable: %s", type(exc).__name__)
            raise RerankerUnavailable(str(exc)) from exc
        if len(scores) != len(documents):
            self._record_failure()
            raise RerankerUnavailable("score count mismatch")
        try:
            normalized = [min(1.0, max(0.0, float(s))) for s in scores]
        except (TypeError, ValueError) as exc:
            self._record_failure()
            raise RerankerUnavailable("non-numeric score") from exc
        self._record_success()
        return normalized
