"""Safe HTTP fetching shared by ``url_fetch`` and attachment download.

Every request re-validates the URL (including each redirect hop) against the
SSRF policy, enforces a byte cap and a timeout, and returns the content type
plus decoded body. Text extraction is left to :mod:`agent.net.extract`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx

from agent.errors import SecurityError
from agent.security.ssrf import validate_public_url

log = logging.getLogger(__name__)

_MAX_REDIRECTS = 5
_DEFAULT_MAX_BYTES = 5 * 1024 * 1024
_USER_AGENT = "XMPPAIAgent/0.1 (+https://example.invalid/agent)"


@dataclass
class FetchResult:
    url: str
    status_code: int
    content_type: str
    body: bytes
    truncated: bool = False
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def is_text(self) -> bool:
        return self.content_type.startswith("text/") or self.content_type in {
            "application/json",
            "application/xml",
            "application/xhtml+xml",
            "application/rss+xml",
            "application/atom+xml",
        }


class SafeFetcher:
    """Fetches URLs with SSRF protection, redirect checks and size limits."""

    def __init__(
        self,
        *,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        timeout: float = 30.0,
        allow_private: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.allow_private = allow_private
        self._client = client or httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": _USER_AGENT},
        )
        self._owns_client = client is None

    async def fetch(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> FetchResult:
        current = url
        origin_host = ""
        for _ in range(_MAX_REDIRECTS + 1):
            validated = validate_public_url(current, allow_private=self.allow_private)
            if not origin_host:
                origin_host = validated.host
            # Reject credentials in the URL: they must never reach logs or history.
            if "@" in current.split("://", 1)[-1].split("?", 1)[0]:
                raise SecurityError("URLs with embedded credentials are not allowed")

            # Never forward credentials to a different host after a redirect.
            hop_headers = headers if validated.host == origin_host else None
            try:
                async with self._client.stream(
                    "GET", validated.url, headers=hop_headers
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise SecurityError("Redirect without a Location header")
                        current = str(httpx.URL(validated.url).join(location))
                        continue
                    return await self._read(response, validated.url)
            except httpx.HTTPError as exc:
                raise SecurityError(
                    self._safe_message(f"Failed to fetch {current}: {exc}")
                ) from exc
        raise SecurityError(f"Too many redirects while fetching {url}")

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> FetchResult:
        """Perform a WebDAV/API request with SSRF checks and no redirects."""
        validated = validate_public_url(url, allow_private=self.allow_private)
        if "@" in url.split("://", 1)[-1].split("?", 1)[0]:
            raise SecurityError("URLs with embedded credentials are not allowed")
        try:
            async with self._client.stream(
                method.upper(), validated.url, headers=headers, content=content
            ) as response:
                if response.is_redirect:
                    raise SecurityError("Redirects are not allowed for API requests")
                return await self._read(response, validated.url)
        except httpx.HTTPError as exc:
            raise SecurityError(self._safe_message(f"Failed to request {url}: {exc}")) from exc

    async def post_json(
        self,
        url: str,
        payload: dict[str, object],
        *,
        headers: dict[str, str] | None = None,
    ) -> FetchResult:
        """POST a JSON document with SSRF validation and size limits.

        API requests do not follow redirects so credentials cannot be replayed
        to a different destination.
        """
        validated = validate_public_url(url, allow_private=self.allow_private)
        if "@" in url.split("://", 1)[-1].split("?", 1)[0]:
            raise SecurityError("URLs with embedded credentials are not allowed")
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        try:
            async with self._client.stream(
                "POST", validated.url, json=payload, headers=request_headers
            ) as response:
                if response.is_redirect:
                    raise SecurityError("Redirects are not allowed for API requests")
                return await self._read(response, validated.url)
        except httpx.HTTPError as exc:
            raise SecurityError(self._safe_message(f"Failed to post to {url}: {exc}")) from exc

    async def _read(self, response: httpx.Response, url: str) -> FetchResult:
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip()
        chunks: list[bytes] = []
        total = 0
        truncated = False
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > self.max_bytes:
                remaining = self.max_bytes - (total - len(chunk))
                if remaining > 0:
                    chunks.append(chunk[:remaining])
                truncated = True
                break
            chunks.append(chunk)
        return FetchResult(
            url=url,
            status_code=response.status_code,
            content_type=content_type,
            body=b"".join(chunks),
            truncated=truncated,
            headers={k.lower(): v for k, v in response.headers.items()},
        )

    @staticmethod
    def _safe_message(message: str) -> str:
        return message

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
