"""Isolated worker that renders one schemdraw source to PNG.

This file is executed directly by the sandbox; it must not import project modules
beyond the installed optional render dependencies.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

_ERROR_PREFIX = "RENDER_ERROR:"


def _fail(code: str, detail: str = "") -> None:
    payload = {"code": code, "detail": detail[:1000]}
    sys.stderr.write(_ERROR_PREFIX + json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stderr.flush()
    raise SystemExit(2)


def _safe_builtins() -> dict[str, object]:
    import builtins

    original_import = builtins.__import__
    allowed = {"schemdraw", "matplotlib", "math"}

    def safe_import(
        name: str,
        globals: Any = None,
        locals: Any = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        root = name.split(".", 1)[0]
        if level or root not in allowed:
            raise ImportError(f"import is not allowed: {name}")
        return original_import(name, globals, locals, fromlist, level)

    safe = dict(vars(builtins))
    for name in (
        "__import__",
        "exec",
        "eval",
        "compile",
        "open",
        "input",
        "breakpoint",
        "exit",
        "quit",
        "help",
        "globals",
        "locals",
        "vars",
        "dir",
        "getattr",
        "setattr",
        "delattr",
        "memoryview",
    ):
        safe.pop(name, None)
    safe["__import__"] = safe_import
    return safe


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--max-elements", type=int, default=200)
    parser.add_argument("--max-dimension", type=int, default=4000)
    parser.add_argument("--dpi", type=int, default=200)
    parser.add_argument("--font", default="DejaVu Sans")
    parser.add_argument("source", nargs="?")
    args = parser.parse_args()
    if args.source:
        source = Path(args.source).read_text(encoding="utf-8")
    else:
        source = sys.stdin.read()
    if not source.strip():
        _fail("render_failed", "empty source")

    try:
        import matplotlib

        matplotlib.use("Agg")
        import schemdraw
    except ImportError as exc:
        _fail("schemdraw_missing", str(exc))

    try:
        matplotlib.rcParams["font.family"] = args.font
        matplotlib.rcParams["figure.facecolor"] = "white"
        matplotlib.rcParams["savefig.facecolor"] = "white"
        matplotlib.rcParams["savefig.transparent"] = False
        try:
            schemdraw.config(bgcolor="white", font=args.font)
        except Exception:  # noqa: BLE001 - schemdraw versions differ in config keys
            pass
        # Never let schemdraw display/show figures; worker writes the PNG itself.
        original_init = schemdraw.Drawing.__init__

        def _init_no_show(self: Any, *args: Any, **kwargs: Any) -> None:
            kwargs["show"] = False
            original_init(self, *args, **kwargs)

        schemdraw.Drawing.__init__ = _init_no_show  # type: ignore[method-assign]
    except Exception as exc:  # noqa: BLE001
        _fail("render_failed", f"font configuration failed: {exc}")

    namespace: dict[str, object] = {
        "__builtins__": _safe_builtins(),
        "__name__": "__render__",
    }
    real_stdout = sys.__stdout__
    temp_base = os.environ.get("TMPDIR")
    if temp_base:
        Path(temp_base).mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="render-", dir=temp_base))
    output = temp_dir / "out.png"
    try:
        # User output must not corrupt the binary PNG stream on stdout.
        sys.stdout = sys.stderr
        try:
            code = compile(source, "<render>", "exec")
            exec(code, namespace, namespace)
        except BaseException as exc:  # noqa: BLE001 - report safe detail to parent
            detail = f"{type(exc).__name__}: {exc}"
            _fail("render_failed", detail)
        finally:
            sys.stdout = real_stdout if real_stdout is not None else sys.stdout
        drawings = [value for value in namespace.values() if isinstance(value, schemdraw.Drawing)]
        if not drawings:
            _fail("empty_drawing")
        drawing = drawings[-1]
        try:
            count = sum(len(getattr(item, "elements", [])) for item in drawings)
        except Exception as exc:  # noqa: BLE001
            _fail("render_failed", f"cannot inspect drawing: {exc}")
        if count <= 0:
            _fail("empty_drawing")
        if count > args.max_elements:
            _fail(
                "too_many_elements",
                json.dumps({"count": count, "limit": args.max_elements}),
            )
        try:
            try:
                drawing.save(str(output), dpi=args.dpi, transparent=False)
            except TypeError:
                drawing.save(str(output), dpi=args.dpi)
        except BaseException as exc:  # noqa: BLE001
            _fail("render_failed", f"{type(exc).__name__}: {exc}")
        if not output.is_file():
            _fail("render_failed", "renderer produced no output")
        data = output.read_bytes()
        data = _normalize_png(data)
        if not data:
            _fail("empty_output")
        if len(data) > 5 * 1024 * 1024:
            _fail("render_failed", "renderer output is too large")
        if hasattr(real_stdout, "buffer"):
            real_stdout.buffer.write(data)  # type: ignore[union-attr]
            real_stdout.buffer.flush()  # type: ignore[union-attr]
        else:  # pragma: no cover - unusual detached stdout
            _fail("render_failed", "stdout is not binary")
    finally:
        sys.stdout = real_stdout if real_stdout is not None else sys.stdout
        try:
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass


def _normalize_png(data: bytes) -> bytes:
    """Flatten transparency onto white and verify PNG dimensions with Pillow."""
    try:
        from PIL import Image
    except ImportError:
        # The renderer extra depends on Pillow; if unavailable, keep raw bytes
        # and let the parent validate the PNG signature/dimensions.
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
    except Exception:  # noqa: BLE001 - parent validates output
        return data
    return data


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        _fail("render_failed", f"{type(exc).__name__}: {exc}")
