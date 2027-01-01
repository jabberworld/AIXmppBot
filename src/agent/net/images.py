"""Image validation, safe decoding, EXIF orientation and bounded resizing."""

from __future__ import annotations

import base64
import hashlib
import io
import logging
from dataclasses import dataclass

from agent.errors import AgentError

log = logging.getLogger(__name__)

_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
    (b"II*\x00", "image/tiff"),
    (b"MM\x00*", "image/tiff"),
)
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}


class ImageError(AgentError):
    def __init__(self, code: str, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.params = params


@dataclass(frozen=True)
class ImageLimits:
    max_bytes: int = 10 * 1024 * 1024
    max_dimension: int = 1568
    max_images: int = 4
    timeout: float = 15.0
    max_redirects: int = 3
    allow_private: bool = False
    max_pixels: int = 40_000_000


@dataclass(frozen=True)
class ProcessedImage:
    mime: str
    data_url: str
    original_size: int
    processed_size: int
    width: int
    height: int
    sha256: str


def detect_image_mime(body: bytes) -> str | None:
    if not body:
        return None
    for magic, mime in _IMAGE_MAGIC:
        if body.startswith(magic):
            return mime
    if len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    return None


def looks_like_image_hint(url: str, content_type: str = "") -> bool:
    if content_type.lower().split(";", 1)[0].strip().startswith("image/"):
        return True
    path = url.split("?", 1)[0].lower()
    return any(path.endswith(ext) for ext in _IMAGE_EXTENSIONS)


def process_image_bytes(
    body: bytes,
    *,
    limits: ImageLimits | None = None,
    content_type: str = "",
) -> ProcessedImage:
    limits = limits or ImageLimits()
    if not body:
        raise ImageError("invalid_magic")
    if len(body) > limits.max_bytes:
        raise ImageError(
            "too_large",
            size_mb=f"{len(body) / (1024 * 1024):.2f}",
            limit_mb=f"{limits.max_bytes / (1024 * 1024):.1f}",
        )
    mime = detect_image_mime(body)
    if mime is None:
        if looks_like_image_hint("", content_type):
            raise ImageError("invalid_magic")
        raise ImageError("unsupported_image")
    if mime not in {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/tiff",
    }:
        raise ImageError("unsupported_image")
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError as exc:
        raise ImageError("pillow_missing") from exc
    try:
        with Image.open(io.BytesIO(body)) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > limits.max_pixels:
                raise ImageError("too_many_pixels", pixels=width * height, limit=limits.max_pixels)
            opened.load()
            image = ImageOps.exif_transpose(opened)
            has_alpha = image.mode in {"RGBA", "LA"} or (
                image.mode == "P" and "transparency" in image.info
            )
            if has_alpha or mime != "image/jpeg":
                image = image.convert("RGBA" if has_alpha else "RGB")
                out_mime, out_format = "image/png", "PNG"
            else:
                image = image.convert("RGB")
                out_mime, out_format = "image/jpeg", "JPEG"
            long_side = max(image.width, image.height)
            if long_side > limits.max_dimension:
                scale = limits.max_dimension / long_side
                new_size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
                image = image.resize(new_size, Image.Resampling.LANCZOS)
            # Copy into a fresh image so EXIF/GPS/ICC/comment metadata cannot leak.
            clean = Image.new(image.mode, image.size)
            clean.paste(image)
            out = io.BytesIO()
            if out_format == "JPEG":
                clean.save(out, format="JPEG", quality=85, optimize=True)
            else:
                clean.save(out, format="PNG", optimize=True)
            payload = out.getvalue()
            return ProcessedImage(
                mime=out_mime,
                data_url=f"data:{out_mime};base64,{base64.b64encode(payload).decode('ascii')}",
                original_size=len(body),
                processed_size=len(payload),
                width=clean.width,
                height=clean.height,
                sha256=hashlib.sha256(body).hexdigest(),
            )
    except ImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ImageError("invalid_image") from exc
    except Exception as exc:  # noqa: BLE001 - Pillow decompression bomb/other errors
        raise ImageError("invalid_image") from exc


def image_error_text(err: ImageError) -> str:
    from agent.i18n import get_translator

    tr = get_translator()
    key = f"image.{err.code}"
    rendered = tr.t(key, **err.params)
    if rendered == key:
        return str(tr.t("image.invalid_image"))
    return str(rendered)
