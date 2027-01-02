"""Shared types and limits for generated diagram/schematic rendering."""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass
from typing import Any

from agent.errors import AgentError

MAX_OUTPUT_BYTES = 5 * 1024 * 1024
MAX_DIMENSION = 4000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class RenderError(AgentError):
    """Render or upload failure with a localizable code and safe parameters."""

    def __init__(self, code: str, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.params = params


@dataclass(frozen=True)
class RenderSettings:
    enabled: bool = True
    schematic_enabled: bool = True
    diagram_enabled: bool = True
    allow_public_rooms: bool = False
    deliver_oob: bool = False
    max_output_bytes: int = MAX_OUTPUT_BYTES
    max_dimension: int = MAX_DIMENSION
    max_source_bytes: int = 200_000
    schematic_timeout: float = 20.0
    diagram_timeout: float = 15.0
    upload_timeout: float = 30.0
    schematic_max_elements: int = 200
    diagram_max_nodes: int = 300
    diagram_max_edges: int = 600
    diagram_max_input_bytes: int = 200_000
    diagram_dpi: int = 150
    schematic_dpi: int = 200
    cache_max_entries: int = 256
    font: str = "DejaVu Sans"
    work_dir: str = ""
    python_venv: str = ""

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> RenderSettings:
        data = raw or {}
        defaults = cls()
        return cls(
            enabled=_bool(data.get("enabled"), defaults.enabled),
            schematic_enabled=_bool(data.get("schematic_enabled"), defaults.schematic_enabled),
            diagram_enabled=_bool(data.get("diagram_enabled"), defaults.diagram_enabled),
            allow_public_rooms=_bool(data.get("allow_public_rooms"), defaults.allow_public_rooms),
            deliver_oob=_bool(data.get("deliver_oob"), defaults.deliver_oob),
            max_output_bytes=_int(data.get("max_output_bytes"), defaults.max_output_bytes),
            max_dimension=_int(data.get("max_dimension"), defaults.max_dimension),
            max_source_bytes=_int(data.get("max_source_bytes"), defaults.max_source_bytes),
            schematic_timeout=_float(data.get("schematic_timeout"), defaults.schematic_timeout),
            diagram_timeout=_float(data.get("diagram_timeout"), defaults.diagram_timeout),
            upload_timeout=_float(data.get("upload_timeout"), defaults.upload_timeout),
            schematic_max_elements=_int(
                data.get("schematic_max_elements"), defaults.schematic_max_elements
            ),
            diagram_max_nodes=_int(data.get("diagram_max_nodes"), defaults.diagram_max_nodes),
            diagram_max_edges=_int(data.get("diagram_max_edges"), defaults.diagram_max_edges),
            diagram_max_input_bytes=_int(
                data.get("diagram_max_input_bytes"), defaults.diagram_max_input_bytes
            ),
            diagram_dpi=_int(data.get("diagram_dpi"), defaults.diagram_dpi),
            schematic_dpi=_int(data.get("schematic_dpi"), defaults.schematic_dpi),
            cache_max_entries=_int(data.get("cache_max_entries"), defaults.cache_max_entries),
            font=str(data.get("font") or defaults.font),
            work_dir=str(data.get("work_dir") or ""),
            python_venv=str(data.get("python_venv") or ""),
        )


@dataclass(frozen=True)
class RenderedImage:
    data: bytes
    width: int
    height: int
    mime: str = "image/png"

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class RenderResult:
    url: str
    mime: str
    width: int
    height: int
    bytes: int
    cached: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "url": self.url,
            "mime": self.mime,
            "width": self.width,
            "height": self.height,
            "bytes": self.bytes,
            "cached": self.cached,
        }


def png_dimensions(data: bytes) -> tuple[int, int]:
    """Return PNG width/height after validating the signature and IHDR."""
    if len(data) < 24 or not data.startswith(PNG_SIGNATURE):
        raise RenderError("invalid_output")
    if data[12:16] != b"IHDR":
        raise RenderError("invalid_output")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise RenderError("invalid_output")
    return width, height


def validate_png_output(data: bytes, *, settings: RenderSettings) -> tuple[int, int]:
    if not data:
        raise RenderError("empty_output")
    if len(data) > settings.max_output_bytes:
        raise RenderError(
            "output_too_large",
            bytes=len(data),
            limit=settings.max_output_bytes,
        )
    width, height = png_dimensions(data)
    if width > settings.max_dimension or height > settings.max_dimension:
        raise RenderError(
            "too_large_canvas",
            width=width,
            height=height,
            limit=settings.max_dimension,
        )
    return width, height


def render_error_text(exc: RenderError) -> str:
    from agent.i18n import get_translator

    tr = get_translator()
    key = f"render.error.{exc.code}"
    rendered = tr.t(key, **exc.params)
    if rendered == key:
        return str(tr.t("render.error.failed"))
    return str(rendered)


def _bool(value: object, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    return int(value) if isinstance(value, int) else default


def _float(value: object, default: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def flatten_png_white(data: bytes) -> bytes:
    """Flatten a PNG with alpha onto white when Pillow is available."""
    try:
        from PIL import Image
    except ImportError:
        return data
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.getchannel("A"))
                out = io.BytesIO()
                background.save(out, format="PNG", optimize=True)
                return out.getvalue()
            if image.mode not in {"RGB", "L"}:
                rgb = image.convert("RGB")
                out = io.BytesIO()
                rgb.save(out, format="PNG", optimize=True)
                return out.getvalue()
    except Exception:  # noqa: BLE001 - leave raw output for caller validation
        return data
    return data
