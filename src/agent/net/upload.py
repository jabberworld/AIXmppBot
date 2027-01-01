"""Secure text-file upload over XEP-0363 HTTP File Upload.

The XMPP transport discovers the account's upload service and requests a slot;
this module validates the generated text and performs the actual HTTP PUT
through :class:`SafeFetcher` so SSRF/redirect rules apply.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from agent.errors import AgentError, SecurityError
from agent.net.fetch import SafeFetcher
from agent.security.credentials import Redactor
from agent.security.secrets import looks_like_secret
from agent.security.ssrf import validate_public_url

log = logging.getLogger(__name__)

ALLOWED_CONTENT_TYPES = (
    "text/plain",
    "text/markdown",
    "text/csv",
    "application/json",
)
#: Binary MIME types accepted only by the internal generated-image upload path.
ALLOWED_GENERATED_IMAGE_TYPES = ("image/png",)
MAX_FILENAME_CHARS = 120
MIN_UPLOAD_BYTES = 64 * 1024
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
DEFAULT_UPLOAD_BYTES = 1024 * 1024

_TOKEN_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class UploadError(AgentError):
    """Upload failure with a localizable code and safe params only."""

    def __init__(self, code: str, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.params = params


@dataclass(frozen=True)
class UploadSlot:
    put_url: str
    get_url: str
    headers: dict[str, str]


@dataclass(frozen=True)
class UploadedFile:
    url: str
    filename: str
    content_type: str
    size: int


class SlotRequester(Protocol):
    async def request_upload_slot(
        self, *, filename: str, size: int, content_type: str
    ) -> UploadSlot: ...


class UploadService:
    def __init__(
        self,
        fetcher: SafeFetcher,
        slot_requester: SlotRequester,
        *,
        max_bytes: int = DEFAULT_UPLOAD_BYTES,
        redactor: Redactor | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.slot_requester = slot_requester
        self.max_bytes = max(MIN_UPLOAD_BYTES, min(MAX_UPLOAD_BYTES, int(max_bytes)))
        self.redactor = redactor

    async def upload_text(
        self,
        *,
        filename: str,
        content: str,
        content_type: str = "text/plain",
        ensure_network: Callable[[str], None] | None = None,
    ) -> UploadedFile:
        name = validate_filename(filename)
        mime = content_type.strip().lower()
        if mime not in ALLOWED_CONTENT_TYPES:
            raise UploadError("unsupported_type")
        if not isinstance(content, str) or not content.strip():
            raise UploadError("empty")
        if self.redactor is not None and self.redactor.redact(content) != content:
            raise UploadError("secret")
        if looks_like_secret(content):
            raise UploadError("secret")
        data = content.encode("utf-8")
        if len(data) > self.max_bytes:
            raise UploadError("too_large", size=len(data), limit=self.max_bytes)
        return await self._put_bytes(
            filename=name,
            data=data,
            mime=mime,
            ensure_network=ensure_network,
        )

    async def upload_generated_image(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str = "image/png",
        max_bytes: int | None = None,
        ensure_network: Callable[[str], None] | None = None,
    ) -> UploadedFile:
        """Upload a server-generated PNG (internal renderer path only).

        This is deliberately separate from :meth:`upload_text`: the text tool's
        MIME allowlist and secret checks remain unchanged, and the renderer never
        sends bytes through the model.
        """
        name = validate_filename(filename)
        mime = content_type.strip().lower()
        if mime not in ALLOWED_GENERATED_IMAGE_TYPES:
            raise UploadError("unsupported_type")
        if not isinstance(content, (bytes, bytearray)) or not content:
            raise UploadError("empty")
        data = bytes(content)
        limit = (
            MAX_UPLOAD_BYTES if max_bytes is None else min(MAX_UPLOAD_BYTES, max(1, int(max_bytes)))
        )
        if len(data) > limit:
            raise UploadError("too_large", size=len(data), limit=limit)
        return await self._put_bytes(
            filename=name,
            data=data,
            mime=mime,
            ensure_network=ensure_network,
        )

    async def _put_bytes(
        self,
        *,
        filename: str,
        data: bytes,
        mime: str,
        ensure_network: Callable[[str], None] | None,
    ) -> UploadedFile:
        slot = await self.slot_requester.request_upload_slot(
            filename=filename, size=len(data), content_type=mime
        )
        self._validate_slot_url(slot.put_url)
        self._validate_slot_url(slot.get_url)
        if ensure_network is not None:
            for url in (slot.put_url, slot.get_url):
                try:
                    ensure_network(url)
                except AgentError as exc:
                    raise UploadError("blocked") from exc
        headers = _validated_headers(slot.headers)
        if not any(key.lower() == "content-type" for key in headers):
            headers["Content-Type"] = mime
        try:
            result = await self.fetcher.request("PUT", slot.put_url, headers=headers, content=data)
        except SecurityError as exc:
            text = str(exc).lower()
            code = (
                "blocked"
                if any(word in text for word in ("redirect", "credential", "refusing"))
                else "network_failed"
            )
            log.warning("Upload PUT %s failed: %s", filename, type(exc).__name__)
            raise UploadError(code) from exc
        except Exception as exc:  # noqa: BLE001 - network/transport failure
            log.warning("Upload PUT %s failed: %s", filename, type(exc).__name__)
            raise UploadError("network_failed") from exc
        if not 200 <= result.status_code < 300:
            raise UploadError("server_failed", status=result.status_code)
        return UploadedFile(
            url=slot.get_url,
            filename=filename,
            content_type=mime,
            size=len(data),
        )

    def _validate_slot_url(self, url: str) -> None:
        from urllib.parse import urlsplit

        try:
            parts = urlsplit(url)
            if parts.username or parts.password:
                raise UploadError("blocked")
            validate_public_url(
                url, allow_private=bool(getattr(self.fetcher, "allow_private", False))
            )
        except SecurityError as exc:
            raise UploadError("blocked") from exc
        except ValueError as exc:
            raise UploadError("blocked") from exc


def validate_filename(value: str) -> str:
    name = str(value or "").strip()
    if (
        not name
        or len(name) > MAX_FILENAME_CHARS
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or _CONTROL_RE.search(name)
    ):
        raise UploadError("invalid_filename")
    return name


def _validated_headers(headers: dict[str, str]) -> dict[str, str]:
    if not isinstance(headers, dict) or len(headers) > 32:
        raise UploadError("slot_invalid")
    cleaned: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name = str(raw_name).strip()
        value = str(raw_value)
        if not name or not _TOKEN_RE.fullmatch(name):
            raise UploadError("slot_invalid")
        if len(value) > 4096 or _CONTROL_RE.search(value):
            raise UploadError("slot_invalid")
        cleaned[name] = value
    return cleaned


def format_size(value: int) -> str:
    size = max(0, int(value))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"
