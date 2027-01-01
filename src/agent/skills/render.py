"""Tools for rendering electrical schematics and Graphviz diagrams to PNG."""

from __future__ import annotations

from typing import Any, cast

from agent.i18n import get_translator
from agent.net.upload import UploadError, format_size
from agent.render.models import RenderError, RenderResult, RenderSettings, render_error_text
from agent.security.injection import wrap_untrusted
from agent.skills.base import BaseSkill, SkillContext, SkillResult


class _RenderSkillBase(BaseSkill):
    required_capabilities = ["render", "network", "xmpp"]
    kind = ""

    def __init__(self, settings: RenderSettings) -> None:
        self.settings = settings
        self.schema = {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "maxLength": max(1, settings.max_source_bytes),
                    "description": self._source_description(),
                },
                "format": {
                    "type": "string",
                    "enum": ["png"],
                    "default": "png",
                    "description": "Output format; PNG only for now.",
                },
            },
            "required": ["source"],
            "additionalProperties": False,
        }

    def _source_description(self) -> str:
        raise NotImplementedError

    async def _run(
        self,
        arguments: dict[str, Any],
        context: SkillContext,
    ) -> RenderResult:
        raise NotImplementedError

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        tr = get_translator()
        if context.room_jid and not context.pm_identity and not self.settings.allow_public_rooms:
            return SkillResult.failure(tr.t("render.error.public_room"))
        if context.renderer is None:
            return SkillResult.failure(tr.t("render.error.service_unavailable"))
        try:
            result = await self._run(arguments, context)
        except RenderError as exc:
            return SkillResult.failure(render_error_text(exc))
        except UploadError as exc:
            return SkillResult.failure(_upload_error_text(exc))
        except Exception:  # noqa: BLE001 - tool must not crash the turn
            return SkillResult.failure(tr.t("render.error.failed"))
        return _success(result)


class RenderSchematicSkill(_RenderSkillBase):
    skill_name = "render_schematic"
    skill_description = (
        "Render an electrical schematic from schemdraw Python code and upload "
        "the generated PNG to the current XMPP HTTP Upload service, returning a "
        "link with dimensions. Use only for electrical symbols and circuits "
        "(sources, resistors, diodes, switches, etc.). Pass the complete Python "
        "source using schemdraw; never pass file paths, base64 images or URLs. "
        "The source runs in an isolated sandbox with no network or filesystem "
        "access beyond rendering."
    )
    kind = "schematic"

    def _source_description(self) -> str:
        return (
            "Schemdraw Python source using schemdraw / schemdraw.elements / math. "
            "Create a Drawing and add elements; the tool saves it as PNG."
        )

    async def _run(self, arguments: dict[str, Any], context: SkillContext) -> RenderResult:
        source = str(arguments.get("source", "") or "")
        format_name = str(arguments.get("format", "png") or "png")
        renderer = cast(Any, context.renderer)
        return cast(
            RenderResult,
            await renderer.render_schematic(
                source,
                session_id=context.session_id,
                format=format_name,
                ensure_network=context.ensure_network,
                deliver_file=context.deliver_file if self.settings.deliver_oob else None,
            ),
        )


class RenderDiagramSkill(_RenderSkillBase):
    skill_name = "render_diagram"
    skill_description = (
        "Render a block diagram, flowchart, graph or state diagram from a "
        "Graphviz DOT source with automatic layout and upload the generated PNG "
        "to the current XMPP HTTP Upload service, returning a link with "
        "dimensions. Use for nodes and arrows (not electrical symbols); only the "
        "dot engine is supported. Never pass file paths, base64 images or URLs."
    )
    kind = "diagram"

    def __init__(self, settings: RenderSettings) -> None:
        super().__init__(settings)
        self.schema["properties"]["engine"] = {
            "type": "string",
            "enum": ["dot"],
            "default": "dot",
            "description": "Graphviz layout engine; only dot is supported.",
        }

    def _source_description(self) -> str:
        return "Graphviz DOT source, e.g. digraph G { A -> B; }."

    async def _run(self, arguments: dict[str, Any], context: SkillContext) -> RenderResult:
        source = str(arguments.get("source", "") or "")
        format_name = str(arguments.get("format", "png") or "png")
        engine = str(arguments.get("engine", "dot") or "dot")
        renderer = cast(Any, context.renderer)
        return cast(
            RenderResult,
            await renderer.render_diagram(
                source,
                session_id=context.session_id,
                format=format_name,
                engine=engine,
                ensure_network=context.ensure_network,
                deliver_file=context.deliver_file if self.settings.deliver_oob else None,
            ),
        )


def _success(result: RenderResult) -> SkillResult:
    tr = get_translator()
    content = tr.t(
        "render.success",
        url=result.url,
        width=result.width,
        height=result.height,
        bytes=result.bytes,
    )
    if result.cached:
        content = f"{content} {tr.t('render.cached')}"
    return SkillResult(
        ok=True,
        content=wrap_untrusted(content, source="render"),
        data=result.to_dict(),
    )


def _upload_error_text(exc: UploadError) -> str:
    tr = get_translator()
    params = dict(exc.params)
    if exc.code == "too_large":
        params["size"] = format_size(int(str(params.get("size", 0) or 0)))
        params["limit"] = format_size(int(str(params.get("limit", 0) or 0)))
    key = f"upload.error.{exc.code}"
    return str(tr.t(key, **params))
