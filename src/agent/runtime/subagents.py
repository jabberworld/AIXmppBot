"""Bounded sub-agent execution (SPEC §35).

A sub-agent gets its own prompt, model/tier, tool budget and skill subset. Its
history is ephemeral; only the fenced final result returns to the parent. Depth
is capped at one by the spawn skill and the synthetic context passed here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from agent.config.models import AppConfig, SubAgentConfig
from agent.llm.base import ChatMessage
from agent.llm.router import LLMRouter
from agent.llm.tokenizer import TokenEstimator
from agent.personas.manager import PersonaManager
from agent.quotas.manager import QuotaGuard
from agent.runtime.loop import AgentLoop
from agent.runtime.prompts import build_system_message
from agent.security.credentials import CredentialStore, Redactor
from agent.security.injection import wrap_untrusted
from agent.skills.base import SkillContext
from agent.skills.registry import SkillRegistry

log = logging.getLogger(__name__)

_MAX_RESULT_CHARS = 8000


@dataclass(frozen=True)
class SubAgentResult:
    ok: bool
    content: str = ""
    error: str = ""


class SubAgentService:
    def __init__(
        self,
        config: AppConfig,
        router: LLMRouter,
        skills: SkillRegistry,
        personas: PersonaManager | None,
        estimator: TokenEstimator,
        redactor: Redactor,
        credentials: CredentialStore,
    ) -> None:
        self.config = config
        self.router = router
        self.skills = skills
        self.personas = personas
        self.estimator = estimator
        self.redactor = redactor
        self.credentials = credentials

    @property
    def agents(self) -> dict[str, SubAgentConfig]:
        return self.config.llm.agents

    async def run(
        self,
        *,
        name: str,
        task: str,
        additional_context: str,
        parent_allowed: set[str] | None,
        quota_guard: QuotaGuard | None,
    ) -> SubAgentResult:
        definition = self.agents.get(name)
        if definition is None:
            return SubAgentResult(ok=False, error=f"Unknown sub-agent: {name}")

        persona = None
        if definition.persona:
            if self.personas is None:
                return SubAgentResult(
                    ok=False, error=f"Sub-agent {name} references an unavailable persona"
                )
            try:
                persona = self.personas.resolve_global(definition.persona)
            except Exception as exc:  # noqa: BLE001 - config validated at startup
                return SubAgentResult(ok=False, error=f"Persona error: {exc}")

        tier = persona.tier if persona is not None else "standard"
        max_tokens = definition.max_tokens
        if persona is not None:
            max_tokens = min(max_tokens, persona.max_tokens_per_message)
        allowed = self._allowed_skills(definition, parent_allowed)
        system = build_system_message(
            self.config,
            persona_text=persona.render() if persona is not None else "",
            long_term_memory="",
            extra_instructions=(
                f"You are sub-agent {name!r}. Complete the task and return a concise "
                "result. Do not ask for confirmation."
            ),
        )
        user_text = task
        if additional_context:
            user_text = f"{task}\n\nAdditional context:\n{additional_context}"
        loop = AgentLoop(
            self.router,
            self.skills,
            max_tool_rounds=definition.max_tool_rounds,
            tier=tier,
            model=definition.model or None,
            max_tokens=max_tokens,
            quota=quota_guard,
        )
        context = SkillContext(
            jid=f"subagent:{name}@local",
            redactor=self.redactor,
            credential_store=self.credentials,
            data={"available_skills": [registration.name for registration in self.skills.all()]},
            agent_depth=1,
            allowed_skills=allowed,
        )
        try:
            outcome = await loop.run(
                [system, ChatMessage(role="user", content=user_text)],
                context,
                allowed_skills=allowed,
            )
        except Exception as exc:  # noqa: BLE001 - a failed sub-agent must not crash the parent
            log.exception("Sub-agent %s failed", name)
            return SubAgentResult(ok=False, error=f"Sub-agent failed: {exc}")

        if outcome.confirmation is not None:
            return SubAgentResult(ok=False, error="Sub-agent requested confirmation; not permitted")
        if outcome.quota_exceeded:
            return SubAgentResult(ok=False, error=outcome.content)
        content = self.redactor.redact(outcome.content.strip())
        if not content:
            return SubAgentResult(ok=False, error="Sub-agent returned an empty result")
        if len(content) > _MAX_RESULT_CHARS:
            content = content[:_MAX_RESULT_CHARS] + "\n… [truncated]"
        return SubAgentResult(
            ok=True,
            content=wrap_untrusted(content, source=f"sub-agent:{name}"),
        )

    def _allowed_skills(
        self, definition: SubAgentConfig, parent_allowed: set[str] | None
    ) -> set[str]:
        enabled = {registration.name for registration in self.skills.all() if registration.enabled}
        parent = parent_allowed if parent_allowed is not None else enabled
        effective = set(definition.skills) & enabled & parent
        effective -= {
            "spawn_agent",
            "persona_create",
            "schedule_task",
            "room_presence_trigger",
            "room_permissions",
            "room_presence_lookup",
            "ttrss",
        }
        confirmations = self.skills.confirmations.required
        effective -= {name for name, required in confirmations.items() if required}
        return effective

    def validate(self) -> None:
        """Fail fast for unknown skills/personas and forbidden recursion."""
        from agent.errors import ConfigError

        known = {registration.name for registration in self.skills.all()}
        forbidden = {
            "spawn_agent",
            "persona_create",
            "schedule_task",
            "room_presence_trigger",
            "room_permissions",
            "room_presence_lookup",
            "ttrss",
        }
        for name, definition in self.agents.items():
            if not name.replace("-", "_").replace("_", "").isalnum():
                raise ConfigError(f"Invalid sub-agent name: {name!r}")
            unknown = {
                skill
                for skill in definition.skills
                if skill not in known and not skill.startswith("mcp_")
            }
            if unknown:
                raise ConfigError(
                    f"Sub-agent {name!r} references unknown skills: {', '.join(sorted(unknown))}"
                )
            overlap = set(definition.skills) & forbidden
            if overlap:
                raise ConfigError(f"Sub-agent {name!r} may not use: {', '.join(sorted(overlap))}")
            if definition.persona and (
                self.personas is None or not self.personas.exists(definition.persona)
            ):
                raise ConfigError(
                    f"Sub-agent {name!r} references an unknown persona: {definition.persona}"
                )
