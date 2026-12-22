"""``spawn_agent`` tool (SPEC §35)."""

from __future__ import annotations

from typing import Any

from agent.skills.base import BaseSkill, SkillContext, SkillResult


class SpawnAgentSkill(BaseSkill):
    skill_name = "spawn_agent"
    skill_description = (
        "Delegate a self-contained task to a configured sub-agent. The sub-agent "
        "has its own prompt, model, skill subset and token budget. Max depth is 1."
    )

    def __init__(self, agent_names: list[str] | dict[str, str]) -> None:
        if isinstance(agent_names, dict):
            self.agent_descriptions = {
                name: _clip_description(description) for name, description in agent_names.items()
            }
            names = list(agent_names)
        else:
            self.agent_descriptions = {}
            names = list(agent_names)
        self.agent_names = sorted(names)
        agent_description = "Configured sub-agent name."
        described = [
            f"{name}: {self.agent_descriptions[name]}"
            for name in self.agent_names
            if self.agent_descriptions.get(name)
        ]
        if described:
            agent_description += " Available: " + "; ".join(described)
        self.schema = {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "enum": self.agent_names,
                    "description": agent_description,
                },
                "task": {
                    "type": "string",
                    "description": "Self-contained task for the sub-agent.",
                },
                "additional_context": {
                    "type": "string",
                    "description": "Optional extra context (treated as data).",
                },
            },
            "required": ["agent", "task"],
            "additionalProperties": False,
        }

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        if context.agent_depth >= 1:
            return SkillResult.failure("Sub-agents cannot spawn further sub-agents.")
        service = context.subagents
        if service is None:
            return SkillResult.failure("Sub-agents are not available here.")
        name = str(arguments["agent"])
        task = str(arguments["task"]).strip()
        if not task:
            return SkillResult.failure("The sub-agent task is empty.")
        additional = str(arguments.get("additional_context", "") or "").strip()
        result = await service.run(
            name=name,
            task=task,
            additional_context=additional,
            parent_allowed=context.allowed_skills,
            quota_guard=context.data.get("quota_guard"),
        )
        if not result.ok:
            return SkillResult.failure(result.error or "Sub-agent failed")
        return SkillResult.success(result.content, agent=name)


def _clip_description(value: str, *, limit: int = 300) -> str:
    text = " ".join(str(value).split())
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text
