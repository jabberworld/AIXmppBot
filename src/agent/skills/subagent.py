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

    def __init__(self, agent_names: list[str]) -> None:
        self.agent_names = sorted(agent_names)
        self.schema = {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "enum": self.agent_names,
                    "description": "Configured sub-agent name.",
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
