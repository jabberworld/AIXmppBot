"""Graphviz ``dot`` renderer with conservative DOT source sanitization."""

from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Awaitable, Callable

from agent.render.dot_source import DotStats, sanitize_dot_source
from agent.render.models import (
    RenderError,
    RenderSettings,
    flatten_png_white,
    validate_png_output,
)
from agent.render.sandbox import ProcessResult, run_process

log = logging.getLogger(__name__)
_DEFAULT_MEMORY_BYTES = 512 * 1024 * 1024
_LINE_RE = re.compile(r"(?i)\bline\s+(\d+)\b")

ProcessRunner = Callable[..., Awaitable[ProcessResult]]


class GraphvizRenderer:
    """Renders sanitized DOT to PNG using only the ``dot`` engine."""

    def __init__(
        self,
        settings: RenderSettings,
        *,
        runner: ProcessRunner | None = None,
    ) -> None:
        self.settings = settings
        self.runner = runner

    async def render(self, source: str) -> bytes:
        stats = sanitize_dot_source(
            source,
            max_input_bytes=self.settings.diagram_max_input_bytes,
            max_nodes=self.settings.diagram_max_nodes,
            max_edges=self.settings.diagram_max_edges,
        )
        runner: ProcessRunner
        if self.runner is None:
            if shutil.which("dot") is None:
                raise RenderError("graphviz_missing")
            _check_font(self.settings.font)
            runner = _launch_dot
        else:
            runner = self.runner
        result = await runner(
            source,
            settings=self.settings,
            timeout=self.settings.diagram_timeout,
            max_output_bytes=self.settings.max_output_bytes,
            memory_bytes=_DEFAULT_MEMORY_BYTES,
        )
        if result.timed_out:
            raise RenderError("render_timeout", timeout=self.settings.diagram_timeout)
        if result.returncode != 0:
            raise _dot_error(result, stats)
        validate_png_output(result.stdout, settings=self.settings)
        data = flatten_png_white(result.stdout)
        validate_png_output(data, settings=self.settings)
        return data


async def _launch_dot(
    source: str,
    *,
    settings: RenderSettings,
    timeout: float,
    max_output_bytes: int,
    memory_bytes: int,
) -> ProcessResult:
    command = [
        "dot",
        "-Tpng",
        f"-Gdpi={settings.diagram_dpi}",
        "-Gbgcolor=white",
        f"-Gfontname={settings.font}",
        f"-Nfontname={settings.font}",
        f"-Efontname={settings.font}",
    ]
    return await run_process(
        command,
        input_bytes=source.encode("utf-8"),
        timeout=timeout,
        max_output_bytes=max_output_bytes,
        max_stderr_bytes=4096,
        memory_bytes=memory_bytes,
    )


def _check_font(font: str) -> None:
    fc_match = shutil.which("fc-match")
    if fc_match is None:
        return
    import subprocess

    try:
        result = subprocess.run(
            [fc_match, "-f", "%{family}", font],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:  # noqa: BLE001 - fontconfig is a best-effort preflight
        return
    families = (result.stdout or "").lower()
    if result.returncode == 0 and font.lower() not in families:
        raise RenderError("font_missing", font=font)


def _dot_error(result: ProcessResult, stats: DotStats) -> RenderError:
    text = result.stderr.decode("utf-8", errors="replace").strip()
    line_match = _LINE_RE.search(text)
    if line_match and "syntax" in text.lower():
        return RenderError(
            "syntax_error",
            line=int(line_match.group(1)),
            detail=text[:500],
        )
    detail = text[:500] or "graphviz failed"
    return RenderError("graphviz_failed", detail=detail)
