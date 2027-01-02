"""Render pipeline: validation, sanitization, cache, upload contract and errors."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from agent.config.loader import validate_config
from agent.errors import ConfigError
from agent.net.upload import UploadedFile, UploadError
from agent.render.dot_source import sanitize_dot_source
from agent.render.graphviz import GraphvizRenderer
from agent.render.models import RenderError, RenderSettings
from agent.render.sandbox import (
    ProcessResult,
    RenderPython,
    SchematicRenderer,
    build_bwrap_command,
    resolve_render_python,
    validate_render_python,
)
from agent.render.service import RenderService
from agent.render.source import validate_schematic_source
from agent.skills.base import SkillContext
from agent.skills.render import RenderDiagramSkill, RenderSchematicSkill

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def _png(width: int = 1, height: int = 1) -> bytes:
    import struct

    raw = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
    raw += struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw += struct.pack(">I", 0)  # bad CRC only footer; validate only reads IHDR
    return raw


class FakeRenderer:
    def __init__(self, data: bytes | None = None, error: Exception | None = None) -> None:
        self.data = data if data is not None else PNG
        self.error = error
        self.calls: list[str] = []

    async def render(self, source: str) -> bytes:
        self.calls.append(source)
        if self.error is not None:
            raise self.error
        return self.data


class FakeUploader:
    def __init__(self, *, error: Exception | None = None, sleep: float = 0.0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error
        self.sleep = sleep

    async def upload_generated_image(self, **kwargs: Any) -> UploadedFile:
        if self.sleep:
            import asyncio

            await asyncio.sleep(self.sleep)
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        name = kwargs["filename"]
        return UploadedFile(
            url=f"https://upload.example/u/token/{name}",
            filename=name,
            content_type=kwargs["content_type"],
            size=len(kwargs["content"]),
        )


def _service(
    *,
    settings: RenderSettings | None = None,
    uploader: FakeUploader | None = None,
    schematic: FakeRenderer | None = None,
    diagram: FakeRenderer | None = None,
) -> tuple[RenderService, FakeUploader, FakeRenderer, FakeRenderer]:
    up = uploader or FakeUploader()
    sch = schematic or FakeRenderer()
    dia = diagram or FakeRenderer()
    service = RenderService(
        settings=settings or RenderSettings(),
        uploader=up,  # type: ignore[arg-type]
        schematic_renderer=sch,
        diagram_renderer=dia,
    )
    return service, up, sch, dia


def test_schematic_source_whitelist_and_errors() -> None:
    validate_schematic_source(
        "import schemdraw\nimport schemdraw.elements as elm\nimport math\n"
        "with schemdraw.Drawing() as d:\n    d += elm.Resistor()\n"
    )
    with pytest.raises(RenderError) as exc:
        validate_schematic_source("import os\nos.system('id')")
    assert exc.value.code == "forbidden_import"
    assert exc.value.params["name"] == "os"

    for source in (
        "import socket\n",
        "from subprocess import run\n",
        "__import__('os')\n",
        "exec('1')\n",
        "x = (1).__class__\n",
    ):
        with pytest.raises(RenderError):
            validate_schematic_source(source)

    with pytest.raises(RenderError) as exc:
        validate_schematic_source("import schemdraw\nwith schemdraw.Drawing(:\n")
    assert exc.value.code == "syntax_error"
    assert int(str(exc.value.params["line"])) >= 1

    with pytest.raises(RenderError) as exc:
        validate_schematic_source("   ")
    assert exc.value.code == "empty_source"
    with pytest.raises(RenderError) as exc:
        validate_schematic_source("x = 1\n" * 500, max_bytes=100)
    assert exc.value.code == "source_too_large"


def test_dot_sanitizer_rejects_dangerous_attributes_and_constructs() -> None:
    for source, code in (
        ('digraph G { a [image="/etc/passwd"]; }', "forbidden_attribute"),
        ('digraph G { a [shapefile="/etc/passwd"]; }', "forbidden_attribute"),
        ('digraph G { a [fontpath="/etc"]; }', "forbidden_attribute"),
        ('digraph G { a [href="javascript:alert(1)"]; }', "forbidden_attribute"),
        ('digraph G { a [URL="javascript:alert(1)"]; }', "forbidden_attribute"),
        ('digraph G { a [target="_blank"]; }', "forbidden_attribute"),
        ('digraph G { a [label=<<IMG SRC="x">>]; }', "forbidden_html_link"),
        ("digraph G { a [label=<<SCRIPT>alert(1)</SCRIPT>>]; }", "forbidden_script"),
        ('digraph G { a [onclick="alert(1)"]; }', "forbidden_event_handler"),
        ('<!DOCTYPE svg [<!ENTITY x "y">]> digraph G { a; }', "forbidden_doctype"),
    ):
        with pytest.raises(RenderError) as exc:
            sanitize_dot_source(source)
        assert exc.value.code == code, source

    stats = sanitize_dot_source(
        'digraph G { rankdir=LR; node [shape=box]; A -> B -> C; A [label="x"]; }'
    )
    assert (stats.nodes, stats.edges) == (3, 2)
    with pytest.raises(RenderError) as exc:
        sanitize_dot_source("digraph G {}")
    assert exc.value.code == "empty_graph"

    nodes = "\n".join(f"n{i};" for i in range(300))
    with pytest.raises(RenderError) as exc:
        sanitize_dot_source(f"digraph G {{ {nodes} n300; }}", max_nodes=300)
    assert exc.value.code == "too_many_nodes"
    assert exc.value.params["count"] == 301

    edges = "a -> b -> c -> d"
    with pytest.raises(RenderError) as exc:
        sanitize_dot_source(f"digraph G {{ {edges} }}", max_edges=2)
    assert exc.value.code == "too_many_edges"


async def test_render_service_cache_upload_and_log_redaction(caplog) -> None:
    source = "digraph G { A -> B; }"
    service, uploader, _, _ = _service()
    with caplog.at_level("INFO"):
        first = await service.render_diagram(source, session_id="scope-1")
        second = await service.render_diagram(source, session_id="scope-1")
        other = await service.render_diagram(source, session_id="scope-2")
    assert first.cached is False
    assert second.cached is True
    assert first.url == second.url
    assert other.url != first.url
    assert first.mime == "image/png"
    assert len(uploader.calls) == 2
    assert len(service.diagram_renderer.calls) == 2  # type: ignore[union-attr]
    assert uploader.calls[0]["filename"].startswith("diagram-")
    assert uploader.calls[0]["filename"].endswith(".png")
    import re

    assert re.fullmatch(r"diagram-[0-9a-f]{8}\.png", uploader.calls[0]["filename"])
    assert source not in caplog.text
    assert "data:image" not in caplog.text
    assert base64.b64encode(PNG).decode() not in caplog.text


async def test_render_service_errors_and_limits() -> None:
    service, uploader, sch, _ = _service()
    with pytest.raises(RenderError) as exc:
        await service.render_schematic("x = 1", session_id="s", format="svg")
    assert exc.value.code == "unsupported_format"
    with pytest.raises(RenderError) as exc:
        await service.render_diagram("digraph G { A; }", session_id="s", engine="neato")
    assert exc.value.code == "unsupported_engine"
    with pytest.raises(RenderError) as exc:
        await service.render_schematic("  ", session_id="s")
    assert exc.value.code == "empty_source"

    bad = _service(schematic=FakeRenderer(_png(5000, 10)))[0]
    with pytest.raises(RenderError) as exc:
        await bad.render_schematic("x", session_id="s")
    assert exc.value.code == "too_large_canvas"
    assert exc.value.params["width"] == 5000

    unavailable = RenderService(
        settings=RenderSettings(), uploader=None, schematic_renderer=FakeRenderer()
    )
    with pytest.raises(RenderError) as exc:
        await unavailable.render_schematic("x", session_id="s")
    assert exc.value.code == "upload_unavailable"

    timeout_up = FakeUploader(sleep=0.2)
    timeout_service = RenderService(
        settings=RenderSettings(upload_timeout=0.01),
        uploader=timeout_up,  # type: ignore[arg-type]
        schematic_renderer=FakeRenderer(),
    )
    with pytest.raises(RenderError) as exc:
        await timeout_service.render_schematic("x", session_id="s")
    assert exc.value.code == "upload_timeout"
    assert timeout_up.calls == []


async def test_render_skills_return_link_and_gate_public_rooms() -> None:
    service, uploader, _, _ = _service()
    context = SkillContext(jid="alice@example.com", session_id="scope", renderer=service)
    skill = RenderSchematicSkill(RenderSettings())
    result = await skill.execute({"source": "x", "format": "png"}, context)
    assert result.ok
    assert result.data["url"] in result.content
    assert result.data["mime"] == "image/png"
    assert result.data["cached"] is False
    assert len(uploader.calls) == 1
    assert "data:image" not in result.content

    public = SkillContext(
        jid="room@conference.example.com/Alice",
        room_jid="room@conference.example.com",
        session_id="room",
        renderer=service,
    )
    denied = await skill.execute({"source": "x"}, public)
    assert not denied.ok
    assert denied.error

    diagram_skill = RenderDiagramSkill(RenderSettings())
    out = await diagram_skill.execute({"source": "digraph G { A -> B; }", "engine": "dot"}, context)
    assert out.ok and out.data["url"] in out.content


async def test_render_skill_localizes_upload_errors() -> None:
    up = FakeUploader(error=UploadError("server_failed", status=503))
    service, _, _, _ = _service(uploader=up)
    skill = RenderSchematicSkill(RenderSettings())
    result = await skill.execute(
        {"source": "x"}, SkillContext(jid="a@example.com", session_id="s", renderer=service)
    )
    assert not result.ok
    assert "503" in (result.error or "")


class FakeProbe:
    def __init__(self, error: RenderError | None = None) -> None:
        self.error = error
        self.calls = 0

    def check(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


def test_bwrap_command_flags_and_isolation(tmp_path: Path) -> None:
    settings = RenderSettings()
    command = build_bwrap_command(tmp_path, settings, RenderPython.system(), timeout=20)
    assert command[:6] == [
        "prlimit",
        f"--as={512 * 1024 * 1024}",
        "--cpu=20",
        "--nofile=256",
        "--nproc=64",
        "--",
    ]
    assert command[6:10] == ["timeout", "--kill-after=2", "20", "bwrap"]
    assert "--unshare-all" in command
    assert "--share-net" not in command
    assert "--share-net=false" not in command
    assert "--die-with-parent" in command
    assert "--new-session" in command
    assert "--clearenv" in command
    ro_binds = [command[i + 1 : i + 3] for i in range(len(command)) if command[i] == "--ro-bind"]
    assert ro_binds == [
        [src, src] for src in ("/usr", "/lib", "/lib64", "/etc/fonts", "/etc/ld.so.cache")
    ]
    assert "--proc" in command and "--dev" in command
    assert "--dev-bind" not in command
    assert "--tmpfs" in command
    bind_index = command.index("--bind")
    assert command[bind_index + 1 : bind_index + 3] == [str(tmp_path), "/work"]
    assert str(tmp_path) in command
    assert "--chdir" in command and command[command.index("--chdir") + 1] == "/work"
    assert command[-4:] == ["python3", "-I", "/work/_worker.py", "/work/schem.py"]
    assert "/home" not in " ".join(command)
    assert "/root" not in " ".join(command)


def test_bwrap_command_with_venv_mounts_only_venv_readonly(tmp_path: Path) -> None:
    venv = tmp_path / "agent-venv"
    runtime = RenderPython(
        venv=venv,
        host_python=str(venv / "bin" / "python"),
        sandbox_python="/opt/render-venv/bin/python",
        path_prefix="/opt/render-venv/bin",
    )
    command = build_bwrap_command(tmp_path / "work", RenderSettings(), runtime, timeout=20)
    ro_binds = [command[i + 1 : i + 3] for i in range(len(command)) if command[i] == "--ro-bind"]
    assert [str(venv), "/opt/render-venv"] in ro_binds
    assert [str(venv), "/opt/render-venv"] == ro_binds[-1]
    assert command[command.index("HOME") - 1 : command.index("HOME") + 2] == [
        "--setenv",
        "HOME",
        "/work",
    ]
    assert "/opt/render-venv/bin:/usr/local/bin:/usr/bin:/bin" in command
    assert command[-4:] == [
        "/opt/render-venv/bin/python",
        "-I",
        "/work/_worker.py",
        "/work/schem.py",
    ]
    assert command.count("--bind") == 1
    assert str(tmp_path / "work") in command
    assert "/home" not in str(venv)


def test_render_python_resolution_and_venv_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit-venv"
    (explicit / "bin").mkdir(parents=True)
    (explicit / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (explicit / "bin" / "python").symlink_to(Path("/usr/bin/python3"))
    settings = RenderSettings(python_venv=str(explicit))
    runtime = resolve_render_python(settings)
    assert runtime.venv == explicit
    assert runtime.sandbox_python == "/opt/render-venv/bin/python"
    assert runtime.host_python == str(explicit / "bin" / "python")
    validate_render_python(runtime)

    auto = tmp_path / "auto-venv"
    (auto / "bin").mkdir(parents=True)
    (auto / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (auto / "bin" / "python").symlink_to(Path("/usr/bin/python3"))
    monkeypatch.setattr("agent.render.sandbox.sys.prefix", str(auto))
    monkeypatch.setattr("agent.render.sandbox.sys.base_prefix", "/usr")
    auto_runtime = resolve_render_python(RenderSettings())
    assert auto_runtime.venv == auto

    monkeypatch.setattr("agent.render.sandbox.sys.prefix", "/usr")
    monkeypatch.setattr("agent.render.sandbox.sys.base_prefix", "/usr")
    assert resolve_render_python(RenderSettings()).venv is None

    bad = RenderPython(
        venv=tmp_path / "missing",
        host_python="/nonexistent/python",
        sandbox_python="/opt/render-venv/bin/python",
    )
    with pytest.raises(RenderError) as exc:
        validate_render_python(bad)
    assert exc.value.code == "sandbox_unavailable"


async def test_schematic_renderer_uses_bwrap_launcher_and_cleans_workdir(
    tmp_path: Path,
) -> None:
    seen: list[dict[str, Any]] = []
    source_dir: list[Path] = []

    async def launcher(command: list[str], **kwargs: Any) -> ProcessResult:
        seen.append({"command": command, **kwargs})
        bind = command[command.index("--bind") + 1]
        source_dir.append(Path(bind))
        assert (Path(bind) / "schem.py").read_text() == "import math\nx = 1"
        assert (Path(bind) / "_worker.py").is_file()
        assert (Path(bind) / ".mpl").is_dir()
        return ProcessResult(returncode=0, stdout=PNG, stderr=b"")

    probe = FakeProbe()
    renderer = SchematicRenderer(
        RenderSettings(), launcher=launcher, probe=probe, work_root=tmp_path
    )
    assert await renderer.render("import math\nx = 1") == PNG
    assert probe.calls == 1
    assert seen[0]["max_output_bytes"] == 5 * 1024 * 1024
    assert source_dir and not source_dir[0].exists()

    with pytest.raises(RenderError) as exc:
        await renderer.render("import os")
    assert exc.value.code == "forbidden_import"
    assert len(seen) == 1

    async def timeout_launcher(command: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(returncode=-1, stdout=b"", stderr=b"", timed_out=True)

    timeout_renderer = SchematicRenderer(
        RenderSettings(),
        launcher=timeout_launcher,
        probe=FakeProbe(),
        work_root=tmp_path,
    )
    with pytest.raises(RenderError) as exc:
        await timeout_renderer.render("x = 1")
    assert exc.value.code == "render_timeout"
    assert not list(tmp_path.iterdir())

    async def element_error(command: list[str], **kwargs: Any) -> ProcessResult:
        payload = json.dumps({"code": "too_many_elements", "detail": '{"count": 201}'})
        return ProcessResult(
            returncode=2,
            stdout=b"",
            stderr=("RENDER_ERROR:" + payload + "\n").encode(),
        )

    with pytest.raises(RenderError) as exc:
        await SchematicRenderer(
            RenderSettings(),
            launcher=element_error,
            probe=FakeProbe(),
            work_root=tmp_path,
        ).render("x = 1")
    assert exc.value.code == "too_many_elements"
    assert exc.value.params["count"] == 201

    async def failed(command: list[str], **kwargs: Any) -> ProcessResult:
        payload = json.dumps({"code": "render_failed", "detail": "AttributeError: NoSuchElement"})
        return ProcessResult(
            returncode=2,
            stdout=b"",
            stderr=("RENDER_ERROR:" + payload + "\n").encode(),
        )

    with pytest.raises(RenderError) as exc:
        await SchematicRenderer(
            RenderSettings(),
            launcher=failed,
            probe=FakeProbe(),
            work_root=tmp_path,
        ).render("x = 1")
    assert exc.value.code == "render_failed"
    assert "NoSuchElement" in str(exc.value.params["detail"])


async def test_schematic_preflight_fail_closed_and_stale_cleanup(tmp_path: Path) -> None:
    stale = tmp_path / "render.stale"
    stale.mkdir()
    (stale / "schem.py").write_text("old")
    error = RenderError("sandbox_unavailable", detail="bwrap is not installed")
    launched = False

    async def launcher(command: list[str], **kwargs: Any) -> ProcessResult:
        nonlocal launched
        launched = True
        return ProcessResult(returncode=0, stdout=PNG, stderr=b"")

    renderer = SchematicRenderer(
        RenderSettings(), launcher=launcher, probe=FakeProbe(error), work_root=tmp_path
    )
    assert renderer.preflight() is not None
    with pytest.raises(RenderError) as exc:
        await renderer.render("x = 1")
    assert exc.value.code == "sandbox_unavailable"
    assert not stale.exists()
    assert not launched

    async def broken(command: list[str], **kwargs: Any) -> ProcessResult:
        return ProcessResult(returncode=1, stdout=b"", stderr=b"bwrap: setup failed")

    probe = FakeProbe()
    renderer2 = SchematicRenderer(
        RenderSettings(), launcher=broken, probe=probe, work_root=tmp_path
    )
    with pytest.raises(RenderError) as exc:
        await renderer2.render("x = 1")
    assert exc.value.code == "sandbox_unavailable"
    # initial probe + re-probe after sandbox failure
    assert probe.calls == 2
    assert not list(tmp_path.iterdir())


def test_sandbox_probe_checks_environment_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.render.sandbox import SandboxProbe

    probe = SandboxProbe(RenderSettings())
    monkeypatch.setattr("agent.render.sandbox.shutil.which", lambda name: None)
    with pytest.raises(RenderError) as exc:
        probe.check()
    assert exc.value.code == "sandbox_unavailable"

    monkeypatch.setattr("agent.render.sandbox.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        "agent.render.sandbox._check_userns_filesystem",
        lambda: (_ for _ in ()).throw(RenderError("sandbox_unavailable", detail="userns")),
    )
    with pytest.raises(RenderError) as exc:
        probe.check()
    assert exc.value.code == "sandbox_unavailable"


async def test_graphviz_renderer_rejects_before_runner_and_reports_syntax() -> None:
    called: list[str] = []

    async def runner(source: str, **kwargs: Any) -> ProcessResult:
        called.append(source)
        return ProcessResult(returncode=0, stdout=PNG, stderr=b"")

    renderer = GraphvizRenderer(RenderSettings(), runner=runner)
    source = "digraph G { A -> B; }"
    rendered = await renderer.render(source)
    assert rendered.startswith(b"\x89PNG\r\n\x1a\n")
    assert called == [source]

    with pytest.raises(RenderError) as exc:
        await renderer.render('digraph G { A [image="/etc/passwd"]; }')
    assert exc.value.code == "forbidden_attribute"
    assert len(called) == 1

    async def syntax(source: str, **kwargs: Any) -> ProcessResult:
        return ProcessResult(
            returncode=1,
            stdout=b"",
            stderr=b"Error: syntax error in line 3 near '}'\n",
        )

    with pytest.raises(RenderError) as exc:
        await GraphvizRenderer(RenderSettings(), runner=syntax).render("digraph G { A -> B;")
    assert exc.value.code == "syntax_error"
    assert exc.value.params["line"] == 3


def test_render_config_validation_and_defaults(tmp_path: Path) -> None:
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

[skills.render]
enabled = true
max_output_bytes = 5242880
max_dimension = 4000
schematic_timeout = 20
diagram_timeout = 15
diagram_max_nodes = 300
diagram_max_edges = 600
work_dir = "/var/lib/xmpp-ai-agent/render"
python_venv = "/service/aixmppbot/AIXmppBot/.venv"
"""
    path = tmp_path / "agent.toml"
    path.write_text(body, encoding="utf-8")
    config = validate_config(path)
    assert config.skills.render["max_dimension"] == 4000
    settings = RenderSettings.from_mapping(config.skills.render)
    assert settings.max_output_bytes == 5 * 1024 * 1024
    assert settings.work_dir == "/var/lib/xmpp-ai-agent/render"
    assert settings.python_venv == "/service/aixmppbot/AIXmppBot/.venv"

    path.write_text(
        body.replace(
            'python_venv = "/service/aixmppbot/AIXmppBot/.venv"', 'python_venv = "relative/venv"'
        )
    )
    with pytest.raises(ConfigError, match="python_venv"):
        validate_config(path)
    path.write_text(body)

    path.write_text(
        body.replace('work_dir = "/var/lib/xmpp-ai-agent/render"', 'work_dir = "/tmp/render"')
    )
    with pytest.raises(ConfigError, match="outside /tmp"):
        validate_config(path)
    path.write_text(
        body.replace('work_dir = "/var/lib/xmpp-ai-agent/render"', 'work_dir = "relative/render"')
    )
    with pytest.raises(ConfigError, match="absolute"):
        validate_config(path)
    path.write_text(body)

    path.write_text(body.replace("max_dimension = 4000", "max_dimension = 5000"))
    with pytest.raises(ConfigError, match="max_dimension"):
        validate_config(path)
    path.write_text(body.replace("diagram_timeout = 15", "diagram_timeout = 0"))
    with pytest.raises(ConfigError, match="diagram_timeout"):
        validate_config(path)
