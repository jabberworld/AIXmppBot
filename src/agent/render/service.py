"""Render orchestration: cache, output validation, upload and safe logging."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Protocol

from agent.net.upload import UploadError, UploadService
from agent.render.models import (
    RenderError,
    RenderResult,
    RenderSettings,
    validate_png_output,
)

log = logging.getLogger(__name__)


class Renderer(Protocol):
    async def render(self, source: str) -> bytes: ...


DeliverFile = Callable[[str, str], Awaitable[bool]]


class RenderService:
    """Renders, uploads and caches generated diagrams per session."""

    def __init__(
        self,
        *,
        settings: RenderSettings,
        uploader: UploadService | None,
        schematic_renderer: Renderer | None = None,
        diagram_renderer: Renderer | None = None,
    ) -> None:
        self.settings = settings
        self.uploader = uploader
        self.schematic_renderer = schematic_renderer
        self.diagram_renderer = diagram_renderer
        self._cache: OrderedDict[tuple[str, str, str, str], RenderResult] = OrderedDict()

    async def render_schematic(
        self,
        source: str,
        *,
        session_id: str | None,
        format: str = "png",
        ensure_network: Callable[[str], None] | None = None,
        deliver_file: DeliverFile | None = None,
    ) -> RenderResult:
        if self.schematic_renderer is None:
            raise RenderError("schematic_unavailable")
        if len(source.encode("utf-8")) > self.settings.max_source_bytes:
            raise RenderError(
                "source_too_large",
                bytes=len(source.encode("utf-8")),
                limit=self.settings.max_source_bytes,
            )
        return await self._render(
            kind="schematic",
            source=source,
            format=format,
            session_id=session_id,
            renderer=self.schematic_renderer,
            ensure_network=ensure_network,
            deliver_file=deliver_file,
        )

    async def render_diagram(
        self,
        source: str,
        *,
        session_id: str | None,
        format: str = "png",
        engine: str = "dot",
        ensure_network: Callable[[str], None] | None = None,
        deliver_file: DeliverFile | None = None,
    ) -> RenderResult:
        if engine != "dot":
            raise RenderError("unsupported_engine", engine=engine)
        if self.diagram_renderer is None:
            raise RenderError("diagram_unavailable")
        return await self._render(
            kind="diagram",
            source=source,
            format=format,
            session_id=session_id,
            renderer=self.diagram_renderer,
            ensure_network=ensure_network,
            deliver_file=deliver_file,
        )

    async def _render(
        self,
        *,
        kind: str,
        source: str,
        format: str,
        session_id: str | None,
        renderer: Renderer,
        ensure_network: Callable[[str], None] | None,
        deliver_file: DeliverFile | None,
    ) -> RenderResult:
        if format != "png":
            raise RenderError("unsupported_format", format=format)
        if self.uploader is None:
            raise RenderError("upload_unavailable")
        if not isinstance(source, str) or not source.strip():
            raise RenderError("empty_source")
        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        key = (session_id or "", kind, format, source_hash)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            log.info(
                "Render cached kind=%s sha256=%s format=%s width=%d height=%d bytes=%d url=%s",
                kind,
                source_hash,
                format,
                cached.width,
                cached.height,
                cached.bytes,
                cached.url,
            )
            return RenderResult(
                url=cached.url,
                mime=cached.mime,
                width=cached.width,
                height=cached.height,
                bytes=cached.bytes,
                cached=True,
            )

        data = await renderer.render(source)
        width, height = validate_png_output(data, settings=self.settings)
        slug = "schematic" if kind == "schematic" else "diagram"
        filename = f"{slug}-{secrets.token_hex(4)}.png"
        try:
            async with asyncio.timeout(self.settings.upload_timeout):
                uploaded = await self.uploader.upload_generated_image(
                    filename=filename,
                    content=data,
                    content_type="image/png",
                    max_bytes=self.settings.max_output_bytes,
                    ensure_network=ensure_network,
                )
        except TimeoutError as exc:
            raise RenderError("upload_timeout", timeout=self.settings.upload_timeout) from exc
        except UploadError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RenderError("upload_failed") from exc

        result = RenderResult(
            url=uploaded.url,
            mime=uploaded.content_type,
            width=width,
            height=height,
            bytes=len(data),
            cached=False,
        )
        if self.settings.cache_max_entries > 0:
            self._cache[key] = result
            while len(self._cache) > self.settings.cache_max_entries:
                self._cache.popitem(last=False)
        if self.settings.deliver_oob and deliver_file is not None:
            try:
                await deliver_file(result.url, uploaded.filename)
            except Exception:  # noqa: BLE001 - delivery is optional; link remains valid
                log.warning("Render OOB delivery failed kind=%s", kind)
        log.info(
            "Render kind=%s sha256=%s format=%s width=%d height=%d bytes=%d url=%s",
            kind,
            source_hash,
            format,
            width,
            height,
            len(data),
            result.url,
        )
        return result
