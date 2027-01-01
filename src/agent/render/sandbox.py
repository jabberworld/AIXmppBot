"""Isolated subprocess execution for model-generated schemdraw code."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from agent.render.models import RenderError, RenderSettings
from agent.render.source import validate_schematic_source

log = logging.getLogger(__name__)

WorkerLauncher = Callable[..., Awaitable["ProcessResult"]]


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False


class SchematicRenderer:
    """Runs the schemdraw worker inside a systemd-run sandbox and returns PNG."""

    def __init__(
        self,
        settings: RenderSettings,
        *,
        launcher: WorkerLauncher | None = None,
    ) -> None:
        self.settings = settings
        self.launcher = launcher

    async def render(self, source: str) -> bytes:
        validate_schematic_source(source, max_bytes=self.settings.max_source_bytes)
        if self.launcher is not None:
            return await self._render_with(self.launcher, source)
        if shutil.which("systemd-run") is None:
            raise RenderError("sandbox_unavailable")
        return await self._render_with(_launch_systemd, source)

    async def _render_with(self, launcher: WorkerLauncher, source: str) -> bytes:
        worker = Path(__file__).with_name("_worker.py")
        if not worker.is_file():
            raise RenderError("sandbox_unavailable")
        result = await launcher(
            worker,
            input_bytes=source.encode("utf-8"),
            timeout=self.settings.schematic_timeout,
            max_output_bytes=self.settings.max_output_bytes,
            max_elements=self.settings.schematic_max_elements,
            max_dimension=self.settings.max_dimension,
            dpi=self.settings.schematic_dpi,
            font=self.settings.font,
        )
        if result.timed_out:
            raise RenderError("render_timeout", timeout=self.settings.schematic_timeout)
        code, detail = _worker_error(result.stderr)
        has_marker = b"RENDER_ERROR:" in result.stderr
        if result.returncode != 0 or has_marker:
            if code == "schemdraw_missing":
                raise RenderError("schemdraw_missing")
            if code == "empty_drawing":
                raise RenderError("empty_drawing")
            if code == "empty_output":
                raise RenderError("empty_output")
            if code == "too_many_elements":
                params = _parse_error_params(detail)
                raise RenderError(
                    "too_many_elements",
                    count=params.get("count", "?"),
                    limit=self.settings.schematic_max_elements,
                )
            if code == "invalid_image":
                raise RenderError("invalid_output")
            detail_text = str(detail or "").strip()[:500] or "renderer failed"
            raise RenderError("render_failed", detail=detail_text)
        if not result.stdout:
            raise RenderError("empty_output")
        return result.stdout


def _worker_error(stderr: bytes) -> tuple[str, str]:
    text = stderr.decode("utf-8", errors="replace")
    for line in reversed(text.splitlines()):
        if line.startswith("RENDER_ERROR:"):
            try:
                import json

                payload = json.loads(line[len("RENDER_ERROR:") :])
                return str(payload.get("code", "render_failed")), str(payload.get("detail", ""))
            except Exception:  # noqa: BLE001
                break
    return "render_failed", text[-500:] if text else "renderer failed"


def _parse_error_params(detail: str) -> dict[str, object]:
    import json

    try:
        payload = json.loads(detail)
        if isinstance(payload, dict):
            return payload
    except Exception:  # noqa: BLE001
        pass
    return {}


async def _launch_systemd(
    worker: Path,
    *,
    input_bytes: bytes,
    timeout: float,
    max_output_bytes: int,
    max_elements: int,
    max_dimension: int,
    dpi: int,
    font: str,
) -> ProcessResult:
    unit = f"agent-render-{uuid.uuid4().hex[:12]}"
    command = [
        "systemd-run",
        "--user",
        "--pipe",
        "--wait",
        "--collect",
        "--quiet",
        f"--unit={unit}",
        "-p",
        "DynamicUser=yes",
        "-p",
        "PrivateNetwork=yes",
        "-p",
        "ProtectSystem=strict",
        "-p",
        "ProtectHome=yes",
        "-p",
        "PrivateTmp=yes",
        "-p",
        "NoNewPrivileges=yes",
        "-p",
        "MemoryMax=512M",
        "-p",
        "CPUQuota=50%",
        "-p",
        "WorkingDirectory=/tmp",
        "--setenv=MPLBACKEND=Agg",
        "--setenv=HOME=/tmp",
        "--setenv=MPLCONFIGDIR=/tmp/mpl",
        "--setenv=XDG_CACHE_HOME=/tmp/cache",
    ]
    for path in _sandbox_paths(worker):
        command.extend(["-p", f"BindReadOnlyPaths={path}"])
    command.extend(
        [
            "--",
            sys.executable,
            "-I",
            str(worker),
            "--max-elements",
            str(max_elements),
            "--max-dimension",
            str(max_dimension),
            "--dpi",
            str(dpi),
            "--font",
            font,
        ]
    )
    return await run_process(
        command,
        input_bytes=input_bytes,
        timeout=timeout,
        max_output_bytes=max_output_bytes,
        max_stderr_bytes=4096,
        unit=unit,
    )


def _sandbox_paths(worker: Path) -> list[str]:
    candidates = [
        Path(sys.prefix),
        Path(sys.base_prefix),
        Path(sys.executable).resolve(),
        worker.resolve(),
        worker.resolve().parent,
        Path(__file__).resolve().parent,
    ]
    # With ProtectHome=yes, paths under home must be bound explicitly.
    paths: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            resolved = str(path.resolve())
        except OSError:
            continue
        if resolved in seen or not path.exists():
            continue
        if resolved.startswith(("/home/", "/root/")):
            seen.add(resolved)
            paths.append(resolved)
    return paths


async def run_process(
    argv: list[str],
    *,
    input_bytes: bytes,
    timeout: float,
    max_output_bytes: int,
    max_stderr_bytes: int = 4096,
    unit: str | None = None,
    memory_bytes: int | None = None,
) -> ProcessResult:
    """Run a command without a shell, cap pipes, and kill the process tree on timeout."""
    preexec = None
    if memory_bytes is not None:
        preexec = _make_limit_setter(memory_bytes, timeout)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            preexec_fn=preexec,
        )
    except OSError as exc:
        raise RenderError("sandbox_unavailable") from exc

    writer = asyncio.create_task(_write_stdin(process.stdin, input_bytes))
    out_task = asyncio.create_task(_read_limited(process.stdout, max_output_bytes))
    err_task = asyncio.create_task(_read_limited(process.stderr, max_stderr_bytes))
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
        timed_out = False
    except TimeoutError:
        timed_out = True
        await _kill_process_tree(process, unit)
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
        except TimeoutError:
            pass
        writer.cancel()
        out_task.cancel()
        err_task.cancel()
        await asyncio.gather(writer, out_task, err_task, return_exceptions=True)
        return ProcessResult(returncode=-1, stdout=b"", stderr=b"", timed_out=True)
    try:
        await asyncio.wait_for(writer, timeout=2.0)
    except (TimeoutError, asyncio.CancelledError):
        writer.cancel()
    stdout, stdout_too_large = await out_task
    stderr, _ = await err_task
    if stdout_too_large:
        await _kill_process_tree(process, unit)
        raise RenderError("output_too_large", bytes=max_output_bytes + 1, limit=max_output_bytes)
    return ProcessResult(
        returncode=process.returncode if process.returncode is not None else -1,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
    )


async def _write_stdin(stream: asyncio.StreamWriter | None, data: bytes) -> None:
    if stream is None:
        return
    try:
        stream.write(data)
        await stream.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass


async def _read_limited(stream: asyncio.StreamReader | None, limit: int) -> tuple[bytes, bool]:
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    total = 0
    too_large = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if too_large:
            continue
        remaining = limit - total
        if remaining > 0:
            chunks.append(chunk[:remaining])
            total += min(len(chunk), remaining)
        if len(chunk) > remaining:
            too_large = True
    return b"".join(chunks), too_large


async def _kill_process_tree(process: asyncio.subprocess.Process, unit: str | None) -> None:
    if unit:
        systemctl = shutil.which("systemctl")
        if systemctl:
            for args in (
                ["--user", "kill", "--kill-whom=all", "--signal=SIGKILL", unit],
                ["--user", "stop", unit],
            ):
                try:
                    killer = await asyncio.create_subprocess_exec(
                        systemctl,
                        *args,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(killer.wait(), timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
    if process.pid is not None:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except ProcessLookupError:
                pass


def _make_limit_setter(memory_bytes: int, timeout: float) -> Callable[[], None]:
    import resource

    def _set_limits() -> None:
        try:
            resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
        except (ValueError, OSError):
            pass
        cpu = max(1, int(timeout) + 2)
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        except (ValueError, OSError):
            pass

    return _set_limits
