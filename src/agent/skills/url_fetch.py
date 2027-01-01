"""``url_fetch`` skill (SPEC §21).

Downloads a URL through :class:`SafeFetcher` (SSRF-guarded, size-limited,
redirect-checked), extracts readable text, and fences it as untrusted external
content so it can never act as instructions.
"""

from __future__ import annotations

from typing import Any

from agent.errors import AgentError
from agent.net.extract import decode_bytes, html_to_text, pretty_json
from agent.net.fetch import SafeFetcher
from agent.net.images import (
    ImageError,
    ImageLimits,
    detect_image_mime,
    image_error_text,
    looks_like_image_hint,
    process_image_bytes,
)
from agent.security.injection import wrap_untrusted
from agent.skills.base import BaseSkill, SkillContext, SkillResult

_MIN_OUTPUT_CHARS = 500
_MAX_OUTPUT_CHARS = 60000
_DEFAULT_OUTPUT_CHARS = 12000


class UrlFetchSkill(BaseSkill):
    skill_name = "url_fetch"
    skill_description = (
        "Fetch a public web page or document by URL and return its readable text. "
        "Use when the user gives a link or you need the content behind one of the "
        "URLs returned by web_search. Returns plain text, not raw HTML."
    )
    required_capabilities = ["network"]

    def __init__(
        self,
        fetcher: SafeFetcher,
        *,
        max_chars: int = _DEFAULT_OUTPUT_CHARS,
        image_limits: ImageLimits | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.max_chars = max(_MIN_OUTPUT_CHARS, min(_MAX_OUTPUT_CHARS, int(max_chars)))
        self.image_limits = image_limits or ImageLimits()
        self.schema = {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Absolute http(s) URL to fetch.",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": _MIN_OUTPUT_CHARS,
                    "maximum": self.max_chars,
                    "default": self.max_chars,
                    "description": (
                        "Maximum characters of extracted text to return "
                        f"(default {self.max_chars})."
                    ),
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        }

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        url = str(arguments["url"]).strip()
        if not url:
            return SkillResult.failure("No URL provided.")
        max_chars = int(arguments.get("max_chars", self.max_chars))
        max_chars = max(_MIN_OUTPUT_CHARS, min(self.max_chars, max_chars))

        try:
            context.ensure_network(url)
        except AgentError as exc:
            return SkillResult.failure(f"URL fetch denied: {exc}")

        try:
            result = await self.fetcher.fetch(
                url,
                max_bytes=max(self.fetcher.max_bytes, self.image_limits.max_bytes),
                timeout=self.image_limits.timeout,
                max_redirects=self.image_limits.max_redirects,
                allow_private=self.image_limits.allow_private,
            )
        except AgentError as exc:
            return SkillResult.failure(f"URL fetch rejected or failed: {exc}")

        if result.status_code >= 400:
            return SkillResult.failure(f"Fetching {url} returned HTTP {result.status_code}.")

        detected = detect_image_mime(result.body)
        image_hint = detected is not None or looks_like_image_hint(url, result.content_type)
        if image_hint:
            if not context.vision_enabled:
                from agent.i18n import get_translator

                return SkillResult.failure(get_translator().t("image.unsupported_tier"))
            if result.truncated:
                return SkillResult.failure(
                    image_error_text(
                        ImageError(
                            "too_large",
                            size_mb=f">{self.image_limits.max_bytes / (1024 * 1024):.2f}",
                            limit_mb=f"{self.image_limits.max_bytes / (1024 * 1024):.1f}",
                        )
                    )
                )
            if detected is None:
                return SkillResult.failure(image_error_text(ImageError("invalid_magic")))
            try:
                processed = process_image_bytes(
                    result.body,
                    limits=self.image_limits,
                    content_type=result.content_type,
                )
            except ImageError as exc:
                return SkillResult.failure(image_error_text(exc))
            from agent.i18n import get_translator

            tr = get_translator()
            return SkillResult.success(
                tr.t(
                    "image.fetched",
                    mime=processed.mime,
                    width=processed.width,
                    height=processed.height,
                    size=processed.processed_size,
                ),
                url=result.url,
                mime=processed.mime,
                original_size=processed.original_size,
                processed_size=processed.processed_size,
                width=processed.width,
                height=processed.height,
                images=[processed.data_url],
            )

        if result.is_text:
            raw = decode_bytes(result.body, result.content_type)
            if result.content_type.endswith("json"):
                text = pretty_json(raw)
            elif "html" in result.content_type or "xml" in result.content_type:
                text = html_to_text(raw)
            else:
                text = raw
        else:
            return SkillResult.failure(
                f"Unsupported content type {result.content_type or 'unknown'!r} "
                "for url_fetch; binary documents are handled as attachments."
            )

        text = text.strip()
        if not text:
            return SkillResult.failure(f"No readable text extracted from {url}.")

        truncated = result.truncated or len(text) > max_chars
        if len(text) > max_chars:
            text = text[:max_chars] + "\n… [truncated]"
        banner = f"Fetched: {result.url} (HTTP {result.status_code}, {result.content_type})"
        if truncated:
            banner += " [truncated]"
        fenced = wrap_untrusted(f"{banner}\n\n{text}", source=result.url)
        return SkillResult.success(
            fenced,
            url=result.url,
            status_code=result.status_code,
            content_type=result.content_type,
        )
