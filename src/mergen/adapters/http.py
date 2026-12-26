"""Polite HTTP wrapper with rate limiting, bounded retries, and secret redaction."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from mergen.domain.errors import AdapterBlockedError, AdapterTransientError

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_BLOCKED_STATUS_CODES = frozenset({401, 403})
_CAPTCHA_HINTS = ("captcha", "access denied", "request rejected", "cf-chl-bypass")


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    """Replace any non-empty secret value inside log/error text with [REDACTED]."""
    sanitized = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    return sanitized


class PoliteHttpClient:
    """Thin httpx client enforcing rate limits, retries, and block detection."""

    def __init__(
        self,
        *,
        rate_limit_rps: float,
        headers: dict[str, str] | None = None,
        timeout: float = 25.0,
        max_retries: int = 3,
        secrets: Sequence[str] = (),
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_interval = 1.0 / rate_limit_rps if rate_limit_rps > 0 else 0.0
        self._max_retries = max_retries
        self._secrets = tuple(s for s in secrets if s)
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._last_request_at: float | None = None
        default_headers = {
            "User-Agent": "mergen-research/0.1 (local-first; polite rate limit)",
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
        }
        if headers:
            default_headers.update(headers)
        self._client = httpx.Client(
            headers=default_headers,
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )

    def __enter__(self) -> PoliteHttpClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _wait_rate_limit(self) -> None:
        if self._min_interval <= 0 or self._last_request_at is None:
            return
        elapsed = self._clock() - self._last_request_at
        remaining = self._min_interval - elapsed
        if remaining > 0:
            self._sleep(remaining)

    def _sanitize(self, message: str) -> str:
        return redact_secrets(message, self._secrets)

    def request(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Perform an HTTP request with rate limiting and safe error translation."""
        last_error: str = ""
        for attempt in range(self._max_retries + 1):
            self._wait_rate_limit()
            try:
                response = self._client.request(method, url, json=json, headers=headers)
                self._last_request_at = self._clock()
            except httpx.HTTPError as exc:
                self._last_request_at = self._clock()
                last_error = self._sanitize(f"{type(exc).__name__}: {exc}")
                if attempt < self._max_retries:
                    self._sleep(float(2**attempt))
                    continue
                raise AdapterTransientError(
                    f"Geçici ağ hatası ({self._sanitize(url)}): {last_error}"
                ) from exc

            if response.status_code in _BLOCKED_STATUS_CODES:
                raise AdapterBlockedError(
                    f"Kaynak erişimi engelledi (HTTP {response.status_code}) — "
                    f"tekrar denenmedi: {self._sanitize(url)}"
                )

            if response.status_code in _RETRYABLE_STATUS_CODES:
                last_error = f"HTTP {response.status_code}"
                if attempt < self._max_retries:
                    retry_after = response.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else float(
                        2**attempt
                    )
                    self._sleep(min(delay, 30.0))
                    continue
                raise AdapterTransientError(
                    f"Yeniden denemeler sonrası {last_error}: {self._sanitize(url)}"
                )

            content_type = response.headers.get("content-type", "").lower()
            if "text/html" in content_type and len(response.content) < 20_000:
                body_lower = response.text.lower()
                if any(hint in body_lower for hint in _CAPTCHA_HINTS):
                    raise AdapterBlockedError(
                        f"Bot koruması/CAPTCHA algılandı — tekrar denenmedi: {self._sanitize(url)}"
                    )

            return response

        raise AdapterTransientError(f"İstek tamamlanamadı: {last_error}")

    def get(self, url: str, *, headers: dict[str, str] | None = None) -> httpx.Response:
        return self.request("GET", url, headers=headers)

    def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return self.request("POST", url, json=payload, headers=headers)
