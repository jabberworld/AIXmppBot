"""Bubblewrap-isolated execution for model-generated schemdraw code."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent.render.models import RenderError, RenderSettings
from agent.render.source import validate_schematic_source

log = logging.getLogger(__name__)

_WORKDIR_PREFIX = "render."
_PROBE_TIMEOUT = 10.0
_BWRAP_MEMORY_BYTES = 512 * 1024 * 1024
_REQUIRED_MOUNTS = (
    Path("/usr"),
    Path("/lib"),
    Path("/lib64"),
    Path("/etc/fonts"),
    Path("/etc/ld.so.cache"),
)
_FONT_DIRS = (
    Path("/usr/share/fonts/dejavu"),
    Path("/usr/share/fonts/truetype/dejavu"),
)

_PROBE_SCRIPT = (
    "import os, sys\n"
    "try:\n"
    "    import matplotlib\n"
    "    import schemdraw\n"
    "    from matplotlib import font_manager\n"
    "    path = font_manager.findfont('DejaVu Sans', fallback_to_default=False)\n"
    "    if not os.path.isfile(path):\n"
    "        raise RuntimeError('DejaVu Sans font file is missing')\n"
    "    print('ok')\n"
    "except Exception as exc:\n"
    "    print(f'{type(exc).__name__}: {exc}', file=sys.stderr)\n"
    "    sys.exit(3)\n"
)

ProcessLauncher = Callable[..., Awaitable["ProcessResult"]]


class Probe(Protocol):
    def check(self) -> None: ...


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False


@dataclass(frozen=True)
class RenderPython:
    """Interpreter used inside the bwrap sandbox."""

    venv: Path | None
    host_python: str
    sandbox_python: str
    path_prefix: str = ""

    @classmethod
    def system(cls) -> RenderPython:
        python = shutil.which("python3") or "python3"
        return cls(
            venv=None,
            host_python=python,
            sandbox_python="python3",
            path_prefix="",
        )

    @property
    def is_venv(self) -> bool:
        return self.venv is not None


def resolve_render_python(settings: RenderSettings) -> RenderPython:
    """Use explicit/auto-detected agent venv, otherwise system python3."""
    explicit = settings.python_venv.strip()
    if explicit:
        venv = Path(explicit)
    elif sys.prefix != sys.base_prefix and (Path(sys.prefix) / "pyvenv.cfg").is_file():
        venv = Path(sys.prefix)
    else:
        return RenderPython.system()
    return RenderPython(
        venv=venv,
        host_python=str(venv / "bin" / "python"),
        sandbox_python="/opt/render-venv/bin/python",
        path_prefix="/opt/render-venv/bin",
    )


def validate_render_python(runtime: RenderPython) -> None:
    if runtime.venv is None:
        if shutil.which("python3") is None:
            raise RenderError("sandbox_unavailable", detail="python3 is not installed")
        return
    venv = runtime.venv
    if not venv.is_absolute():
        raise RenderError(
            "sandbox_unavailable",
            detail="python_venv must be an absolute path",
        )
    python = venv / "bin" / "python"
    if not (venv / "pyvenv.cfg").is_file() or not python.exists():
        raise RenderError(
            "sandbox_unavailable",
            detail="python_venv must contain pyvenv.cfg and bin/python",
        )
    try:
        resolved = python.resolve()
        venv_resolved = venv.resolve()
    except OSError as exc:
        raise RenderError("sandbox_unavailable", detail="python_venv cannot be resolved") from exc
    allowed_roots = (Path("/usr"), Path("/bin"), venv_resolved)
    if not any(resolved.is_relative_to(root.resolve()) for root in allowed_roots):
        raise RenderError(
            "sandbox_unavailable",
            detail="venv base interpreter must be accessible under /usr",
        )


class SandboxProbe:
    """Environment checks from requirements S0/T13/T14; fail closed."""

    def __init__(self, settings: RenderSettings, runtime: RenderPython | None = None) -> None:
        self.settings = settings
        self.runtime = runtime or resolve_render_python(settings)

    def check(self) -> None:
        for tool in ("bwrap", "prlimit", "timeout"):
            if shutil.which(tool) is None:
                raise RenderError("sandbox_unavailable", detail=f"{tool} is not installed")
        validate_render_python(self.runtime)
        _check_userns_filesystem()
        font_dirs = [path for path in _FONT_DIRS if path.is_dir()]
        if not font_dirs:
            raise RenderError("sandbox_unavailable", detail="DejaVu fonts directory is missing")
        for path in (*_REQUIRED_MOUNTS, font_dirs[0]):
            if not path.exists():
                raise RenderError(
                    "sandbox_unavailable",
                    detail=f"required sandbox path is missing: {path}",
                )
        self._run_version_check()
        self._run_host_python_check()
        self._run_bwrap_probe()

    @staticmethod
    def _run_version_check() -> None:
        try:
            result = subprocess.run(
                ["bwrap", "--version"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            raise RenderError(
                "sandbox_unavailable", detail=f"bwrap version check failed: {exc}"
            ) from exc
        if result.returncode != 0:
            raise RenderError("sandbox_unavailable", detail="bwrap version check failed")

    def _run_host_python_check(self) -> None:
        python = self.runtime.host_python
        if not os.path.exists(python):
            raise RenderError("sandbox_unavailable", detail="python3 is not installed")
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp"}
        try:
            result = subprocess.run(
                [python, "-I", "-c", "import schemdraw, matplotlib"],
                capture_output=True,
                text=True,
                timeout=8,
                env=env,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            raise RenderError("sandbox_unavailable", detail=f"python check failed: {exc}") from exc
        if result.returncode != 0:
            raise RenderError(
                "sandbox_unavailable",
                detail=_probe_failure_detail(result.stderr or result.stdout, "python check failed"),
            )

    def _run_bwrap_probe(self) -> None:
        command = _build_bwrap_probe_command(self.runtime)
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=_PROBE_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RenderError("sandbox_unavailable", detail="sandbox probe timed out") from exc
        except Exception as exc:  # noqa: BLE001
            raise RenderError("sandbox_unavailable", detail=f"sandbox probe failed: {exc}") from exc
        if result.returncode != 0 or result.stdout.strip() != "ok":
            raise RenderError(
                "sandbox_unavailable",
                detail=_probe_failure_detail(
                    result.stderr or result.stdout, "sandbox probe failed"
                ),
            )


class SchematicRenderer:
    """Runs the schemdraw worker inside a bubblewrap sandbox and returns PNG."""

    def __init__(
        self,
        settings: RenderSettings,
        *,
        launcher: ProcessLauncher | None = None,
        probe: Probe | None = None,
        work_root: Path | None = None,
    ) -> None:
        self.settings = settings
        self.launcher = launcher
        self.python = resolve_render_python(settings)
        self.probe: Probe = probe or SandboxProbe(settings, self.python)
        if work_root is not None:
            self.work_root: Path | None = work_root
        elif settings.work_dir:
            self.work_root = Path(settings.work_dir)
        else:
            self.work_root = None
        self._preflight_checked = False
        self._preflight_error: RenderError | None = None
        self._stale_cleaned = False

    def preflight(self) -> RenderError | None:
        """Run startup/probe checks once; return a localized-renderable error."""
        if self._preflight_checked:
            return self._preflight_error
        self._preflight_checked = True
        try:
            self._prepare_work_root()
            self.probe.check()
            self._preflight_error = None
        except RenderError as exc:
            self._preflight_error = exc
        except Exception as exc:  # noqa: BLE001 - never break application startup
            self._preflight_error = RenderError("sandbox_unavailable", detail=type(exc).__name__)
        return self._preflight_error

    def _invalidate_preflight(self) -> None:
        self._preflight_checked = False
        self._preflight_error = None

    def _ensure_preflight(self) -> None:
        error = self.preflight()
        if error is not None:
            raise error

    async def render(self, source: str) -> bytes:
        validate_schematic_source(source, max_bytes=self.settings.max_source_bytes)
        self._ensure_preflight()
        assert self.work_root is not None  # guaranteed by _prepare_work_root
        try:
            workdir = Path(tempfile.mkdtemp(prefix=_WORKDIR_PREFIX, dir=str(self.work_root)))
        except OSError as exc:
            raise RenderError(
                "sandbox_unavailable", detail="cannot create render work directory"
            ) from exc
        try:
            (workdir / "schem.py").write_text(source, encoding="utf-8")
            (workdir / "_worker.py").write_text(
                Path(__file__).with_name("_worker.py").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (workdir / ".mpl").mkdir(exist_ok=True)
            (workdir / "tmp").mkdir(exist_ok=True)
            command = build_bwrap_command(
                workdir,
                self.settings,
                self.python,
                timeout=self.settings.schematic_timeout,
            )
            launcher = self.launcher or _launch_bwrap
            try:
                result = await launcher(
                    command,
                    timeout=self.settings.schematic_timeout + 4.0,
                    max_output_bytes=self.settings.max_output_bytes,
                )
            except RenderError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._invalidate_preflight()
                probe_error = self.preflight()
                if probe_error is not None:
                    raise probe_error from exc
                raise RenderError(
                    "sandbox_unavailable", detail=f"launcher failed: {type(exc).__name__}"
                ) from exc
            return self._handle_result(result)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _handle_result(self, result: ProcessResult) -> bytes:
        if result.timed_out or result.returncode in {124, 137}:
            raise RenderError("render_timeout", timeout=self.settings.schematic_timeout)
        code, detail = _worker_error(result.stderr)
        has_marker = b"RENDER_ERROR:" in result.stderr
        if result.returncode != 0 or has_marker:
            if has_marker:
                return self._raise_worker_error(code, detail)
            self._invalidate_preflight()
            probe_error = self.preflight()
            if probe_error is not None:
                raise probe_error
            detail_text = _safe_stderr(result.stderr) or f"exit {result.returncode}"
            raise RenderError("sandbox_unavailable", detail=detail_text)
        if not result.stdout:
            raise RenderError("empty_output")
        return result.stdout

    def _raise_worker_error(self, code: str, detail: str) -> bytes:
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

    def _prepare_work_root(self) -> None:
        if self.work_root is None:
            raise RenderError("sandbox_unavailable", detail="work_dir is not configured")
        root = self.work_root
        if self.settings.work_dir and root.resolve().is_relative_to(Path("/tmp")):
            raise RenderError("sandbox_unavailable", detail="work_dir must be outside /tmp")
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RenderError(
                "sandbox_unavailable", detail="cannot create render work root"
            ) from exc
        if not self._stale_cleaned:
            for child in root.glob(f"{_WORKDIR_PREFIX}*"):
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
            self._stale_cleaned = True

    def cleanup_stale(self) -> None:
        """Remove stale per-invocation workdirs (safe to call at startup)."""
        if self.work_root is None:
            return
        try:
            for child in self.work_root.glob(f"{_WORKDIR_PREFIX}*"):
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
            self._stale_cleaned = True
        except OSError:
            pass


def build_bwrap_command(
    workdir: Path,
    settings: RenderSettings,
    python: RenderPython | None = None,
    *,
    timeout: float,
) -> list[str]:
    runtime = python or resolve_render_python(settings)
    path_value = (
        f"{runtime.path_prefix}:/usr/local/bin:/usr/bin:/bin"
        if runtime.path_prefix
        else "/usr/local/bin:/usr/bin:/bin"
    )
    seconds = max(1, math.ceil(timeout))
    command: list[str] = [
        "prlimit",
        f"--as={_BWRAP_MEMORY_BYTES}",
        f"--cpu={seconds}",
        "--nofile=256",
        "--nproc=64",
        "--",
        "timeout",
        "--kill-after=2",
        str(seconds),
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv",
        "HOME",
        "/work",
        "--setenv",
        "MPLCONFIGDIR",
        "/work/.mpl",
        "--setenv",
        "PATH",
        path_value,
        "--setenv",
        "MPLBACKEND",
        "Agg",
        "--setenv",
        "TMPDIR",
        "/work/tmp",
        "--setenv",
        "LANG",
        "C.UTF-8",
    ]
    for path in _REQUIRED_MOUNTS:
        command.extend(["--ro-bind", str(path), str(path)])
    if runtime.venv is not None:
        command.extend(["--ro-bind", str(runtime.venv), "/opt/render-venv"])
    command.extend(
        [
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--bind",
            str(workdir),
            "/work",
            "--chdir",
            "/work",
            "--",
            runtime.sandbox_python,
            "-I",
            "/work/_worker.py",
            "/work/schem.py",
        ]
    )
    return command


def _build_bwrap_probe_command(runtime: RenderPython | None = None) -> list[str]:
    runtime = runtime or RenderPython.system()
    path_value = (
        f"{runtime.path_prefix}:/usr/local/bin:/usr/bin:/bin"
        if runtime.path_prefix
        else "/usr/local/bin:/usr/bin:/bin"
    )
    command: list[str] = [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "MPLCONFIGDIR",
        "/tmp/.mpl",
        "--setenv",
        "PATH",
        path_value,
        "--setenv",
        "MPLBACKEND",
        "Agg",
        "--setenv",
        "LANG",
        "C.UTF-8",
    ]
    for path in _REQUIRED_MOUNTS:
        command.extend(["--ro-bind", str(path), str(path)])
    if runtime.venv is not None:
        command.extend(["--ro-bind", str(runtime.venv), "/opt/render-venv"])
    command.extend(
        [
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--chdir",
            "/tmp",
            "--",
            runtime.sandbox_python,
            "-I",
            "-c",
            _PROBE_SCRIPT,
        ]
    )
    return command


def _check_userns_filesystem() -> None:
    userns = Path("/proc/sys/kernel/unprivileged_userns_clone")
    try:
        if userns.exists() and userns.read_text(encoding="utf-8").strip() != "1":
            raise RenderError(
                "sandbox_unavailable",
                detail="unprivileged_userns_clone is not 1",
            )
    except OSError:
        pass
    apparmor = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    try:
        if apparmor.exists() and apparmor.read_text(encoding="utf-8").strip() == "1":
            raise RenderError(
                "sandbox_unavailable",
                detail="apparmor_restrict_unprivileged_userns is 1",
            )
    except OSError:
        pass


async def _launch_bwrap(
    command: list[str],
    *,
    timeout: float,
    max_output_bytes: int,
) -> ProcessResult:
    return await run_process(
        command,
        input_bytes=b"",
        timeout=timeout,
        max_output_bytes=max_output_bytes,
        max_stderr_bytes=4096,
    )


async def run_process(
    argv: list[str],
    *,
    input_bytes: bytes,
    timeout: float,
    max_output_bytes: int,
    max_stderr_bytes: int = 4096,
    memory_bytes: int | None = None,
) -> ProcessResult:
    """Run a command without a shell, cap pipes, and kill the process tree on timeout."""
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
        await _kill_process_tree(process)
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
    except (TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
        writer.cancel()
    stdout, stdout_too_large = await out_task
    stderr, _ = await err_task
    if stdout_too_large:
        await _kill_process_tree(process)
        raise RenderError(
            "output_too_large",
            bytes=max_output_bytes + 1,
            limit=max_output_bytes,
        )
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


async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    if process.pid is not None:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except ProcessLookupError:
                pass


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


def _safe_stderr(stderr: bytes) -> str:
    text = stderr.decode("utf-8", errors="replace").strip()
    return text[:500]


def _probe_failure_detail(text: str, fallback: str) -> str:
    lowered = text.lower()
    if "schemdraw" in lowered or "matplotlib" in lowered:
        return "schemdraw/matplotlib are not available to system python3"
    if "font" in lowered:
        return "DejaVu Sans font is not available inside the sandbox"
    clean = " ".join(text.split())[:300]
    return clean or fallback


def _make_limit_setter(memory_bytes: int | None, timeout: float) -> Callable[[], None]:
    import ctypes
    import resource

    def _set_limits() -> None:
        # Tie the sandbox/child process to the agent process as well as bwrap's
        # --die-with-parent, so wrapping in prlimit/timeout cannot leak orphans.
        try:
            libc = ctypes.CDLL(None)
            libc.prctl(1, signal.SIGKILL, 0, 0, 0)  # PR_SET_PDEATHSIG
        except Exception:  # noqa: BLE001
            pass
        if memory_bytes is not None:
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
