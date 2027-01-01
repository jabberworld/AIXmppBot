"""Image input pipeline: magic bytes, processing, limits, vision and OOB."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from agent.config.loader import validate_config
from agent.config.models import LLMTierConfig
from agent.errors import ConfigError
from agent.i18n import get_translator
from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.net.attachments import AttachmentHandler
from agent.net.fetch import SafeFetcher
from agent.net.images import (
    ImageError,
    ImageLimits,
    detect_image_mime,
    image_error_text,
    process_image_bytes,
)
from agent.personas.manager import PersonaManager
from agent.runtime.runtime import AgentRuntime
from agent.security.capabilities import CapabilityGrant, CapabilitySet
from agent.security.credentials import Redactor
from agent.skills.base import SkillContext
from agent.skills.registry import SkillRegistry
from agent.skills.url_fetch import UrlFetchSkill
from tests.conftest import FakeLLMClient, make_config
from tests.test_runtime import FakeRouter


def _png_bytes(size: tuple[int, int] = (2, 2)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (12, 34, 56)).save(out, format="PNG")
    return out.getvalue()


def _jpeg_with_exif(size: tuple[int, int] = (2000, 1000)) -> bytes:
    image = Image.new("RGB", size, (200, 100, 50))
    exif = Image.Exif()
    exif[274] = 6  # Orientation: rotate 90
    exif[34853] = {1: "N", 2: (10.0, 20.0, 0.0)}  # GPS IFD-ish metadata
    out = io.BytesIO()
    image.save(out, format="JPEG", exif=exif)
    return out.getvalue()


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_magic_bytes_detection_and_false_extension() -> None:
    assert detect_image_mime(b"\x89PNG\r\n\x1a\n" + b"x") == "image/png"
    assert detect_image_mime(b"\xff\xd8\xff\xe0" + b"x") == "image/jpeg"
    assert detect_image_mime(b"GIF89a" + b"x") == "image/gif"
    assert detect_image_mime(b"RIFF1234WEBP" + b"x") == "image/webp"
    assert detect_image_mime(b"BM" + b"x") == "image/bmp"
    assert detect_image_mime(b"II*\x00" + b"x") == "image/tiff"
    assert detect_image_mime(b"plain text") is None
    with pytest.raises(ImageError) as exc:
        process_image_bytes(b"plain text", content_type="image/jpeg")
    assert exc.value.code == "invalid_magic"
    assert image_error_text(exc.value) == get_translator().t("image.invalid_magic")


def test_exif_orientation_resize_and_metadata_stripped() -> None:
    raw = _jpeg_with_exif()
    result = process_image_bytes(raw, limits=ImageLimits(max_bytes=len(raw) + 1))
    assert result.mime == "image/jpeg"
    assert result.height == 1568 and result.width == 784
    assert result.original_size == len(raw)
    assert result.processed_size < len(raw)
    decoded = Image.open(io.BytesIO(base64.b64decode(result.data_url.split(",", 1)[1])))
    assert decoded.size == (784, 1568)
    exif = decoded.getexif()
    assert not exif
    assert "exif" not in decoded.info
    assert "gps" not in result.data_url.lower()


def test_image_size_limit_reports_actual_megabytes() -> None:
    raw = b"\x89PNG\r\n\x1a\n" + b"x" * 1500
    with pytest.raises(ImageError) as exc:
        process_image_bytes(raw, limits=ImageLimits(max_bytes=100))
    assert exc.value.code == "too_large"
    text = image_error_text(exc.value)
    assert "0.00" in text or "MB" in text


def _context(*, vision: bool) -> SkillContext:
    return SkillContext(
        jid="alice@example.com",
        capabilities=CapabilitySet.from_mapping({"network": []}),
        vision_enabled=vision,
    )


async def test_url_fetch_image_returns_transient_image_only_on_vision() -> None:
    raw = _png_bytes((10, 10))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw, headers={"content-type": "text/plain"})

    skill = UrlFetchSkill(SafeFetcher(client=_client(handler)))
    denied = await skill.execute({"url": "http://example.com/p.png"}, _context(vision=False))
    assert not denied.ok
    assert denied.error == get_translator().t("image.unsupported_tier")
    allowed = await skill.execute({"url": "http://example.com/p.png"}, _context(vision=True))
    assert allowed.ok
    assert len(allowed.images) == 1
    assert allowed.images[0].startswith("data:image/png;base64,")
    assert allowed.images[0] not in allowed.content
    assert "ERROR" not in allowed.content


async def test_url_fetch_false_jpeg_extension_rejected_by_magic() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not an image", headers={"content-type": "text/plain"})

    skill = UrlFetchSkill(SafeFetcher(client=_client(handler)))
    result = await skill.execute({"url": "http://example.com/photo.jpg"}, _context(vision=True))
    assert not result.ok
    assert result.error == image_error_text(ImageError("invalid_magic"))


async def test_attachment_image_limits_and_dropped_counter() -> None:
    raw = _png_bytes((10, 10))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw, headers={"content-type": "image/png"})

    handler_obj = AttachmentHandler(
        fetcher=SafeFetcher(client=_client(handler)),
        image_limits=ImageLimits(max_images=4),
    )
    urls = [f"http://example.com/{index}.png" for index in range(6)]
    bundle = await handler_obj.process(urls)
    try:
        assert len(bundle.images) == 4
        assert bundle.dropped_images == 2
        assert "2 extra image" in bundle.text_summary()
        assert all(item.data_url.startswith("data:image/png") for item in bundle.attachments)
    finally:
        handler_obj.cleanup(bundle)


async def test_url_fetch_tool_image_reaches_next_model_call_without_persisting(
    tmp_path: Path,
) -> None:
    raw = _png_bytes((20, 20))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=raw, headers={"content-type": "image/png"})

    config = make_config()
    config.llm.tiers = LLMTierConfig(vision="vision-model", standard="std")
    client = FakeLLMClient()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    registry = SkillRegistry()
    skill = UrlFetchSkill(SafeFetcher(client=_client(handler)))
    registry.register(skill, grants=[CapabilityGrant.parse("network")])
    personas = PersonaManager(layout, config.personas, global_dirs=[tmp_path / "personas"])
    # Use a persona with tier=vision.
    pdir = tmp_path / "personas" / "visionary"
    pdir.mkdir(parents=True)
    (pdir / "persona.toml").write_text(
        '[persona]\nid = "visionary"\nname = "Vision"\n[persona.defaults]\ntier = "vision"\n',
        encoding="utf-8",
    )
    personas.set_active_persona("alice@example.com", "visionary")
    runtime = AgentRuntime(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        registry,
        store,
        layout,
        redactor=Redactor(),
        personas=personas,
    )
    client.queue_tool("url_fetch", {"url": "http://example.com/p.png"})
    client.queue_text("I see the image")
    reply = await runtime.handle_dm("alice@example.com", "look at this")
    assert reply == "I see the image"
    assert len(client.calls) >= 2
    second_messages = client.calls[1]
    image_messages = [m for m in second_messages if m.images]
    assert image_messages and image_messages[0].images[0].startswith("data:image/png")
    transcript = store.load_lenient(layout.scope_for_user("alice@example.com"))[0]
    assert all("base64" not in event.content for event in transcript)


def test_image_config_limits_are_validated(tmp_path: Path) -> None:
    body = """
[xmpp]
mode = "c2s"
jid = "agent@example.com"
password = "secret"

[security]
allowed_domains = ["example.com"]

[llm]
provider = "openai"
model = "test-model"

[attachments]
max_image_size_mb = 10
max_images_per_message = 4
image_max_dimension = 1568
image_timeout = 15.0
image_max_redirects = 3
allow_private = false

[skills.url_fetch]
allow_private = true
"""
    path = tmp_path / "agent.toml"
    path.write_text(body, encoding="utf-8")
    config = validate_config(path)
    assert config.attachments.max_image_size_mb == 10
    assert config.attachments.max_images_per_message == 4
    assert config.attachments.image_max_dimension == 1568
    assert config.skills.url_fetch["allow_private"] is True

    path.write_text(body.replace("max_images_per_message = 4", "max_images_per_message = 0"))
    with pytest.raises(ConfigError, match="max_images_per_message"):
        validate_config(path)
    path.write_text(body.replace("image_max_dimension = 1568", "image_max_dimension = 20"))
    with pytest.raises(ConfigError, match="image_max_dimension"):
        validate_config(path)
