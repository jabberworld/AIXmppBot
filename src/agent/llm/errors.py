"""Safe classification helpers for LLM transport failures."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from agent.errors import (
    LLMAuthError,
    LLMConnectionError,
    LLMError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)


def safe_endpoint(url: str) -> str:
    """Return an endpoint without userinfo, query or fragment."""
    parts = urlsplit(url)
    if not parts.scheme or not parts.hostname:
        return url.split("?", 1)[0]
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}{parts.path or ''}"


def classify_transport_error(
    exc: httpx.HTTPError,
    *,
    provider: str,
    endpoint: str,
) -> LLMError:
    safe = safe_endpoint(endpoint)
    if isinstance(exc, httpx.TimeoutException):
        return LLMTimeoutError(
            f"{provider} request to {safe} timed out",
            provider=provider,
            endpoint=safe,
            safe_detail=f"timeout: {exc}",
        )
    return LLMConnectionError(
        f"{provider} request to {safe} failed: {exc}",
        provider=provider,
        endpoint=safe,
        safe_detail=f"{type(exc).__name__}: {exc}",
    )


def classify_http_status(
    status: int,
    *,
    provider: str,
    endpoint: str,
) -> LLMError:
    safe = safe_endpoint(endpoint)
    if status in (401, 403):
        return LLMAuthError(
            f"{provider} rejected credentials (HTTP {status})",
            provider=provider,
            endpoint=safe,
            status=status,
            safe_detail=f"HTTP {status}",
        )
    if status == 429:
        return LLMRateLimitError(
            f"{provider} rate limit exceeded (HTTP {status})",
            provider=provider,
            endpoint=safe,
            status=status,
            safe_detail=f"HTTP {status}",
        )
    return LLMProviderError(
        f"{provider} returned HTTP {status}",
        provider=provider,
        endpoint=safe,
        status=status,
        retryable=status >= 500,
        safe_detail=f"HTTP {status}",
    )
