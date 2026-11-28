"""Sub-agents: configuration, isolation and bounded depth (SPEC §35)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent.config.models import SubAgentConfig
from agent.errors import ConfigError
from agent.llm.tokenizer import TokenEstimator
from agent.runtime.subagents import SubAgentResult, SubAgentService
from agent.security.credentials import EnvCredentialStore, Redactor
from agent.skills.base import BaseSkill, SkillContext, SkillResult
from agent.skills.registry import SkillRegistry
from agent.skills.subagent import SpawnAgentSkill
from tests.conftest import FakeLLMClient, make_config
from tests.test_runtime import FakeRouter


class ProbeSkill(BaseSkill):
    skill_name = "probe"
    skill_description = "Probe."
    schema = {
        "type": "object",
        "properties": {"x": {"type": "string"}},
        "required": ["x"],
        "additionalProperties": False,
    }

    def __init__(self) -> None:
        self.seen: list[SkillContext] = []

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        self.seen.append(context)
        return SkillResult.success(f"probe:{arguments['x']}")


def _service(
    tmp_path: Path,
    *,
    skills: list[str] | None = None,
    persona: str = "",
    client: FakeLLMClient | None = None,
) -> tuple[SubAgentService, ProbeSkill, FakeLLMClient]:
    config = make_config()
    config.llm = config.llm.model_copy(
        update={
            "agents": {
                "researcher": SubAgentConfig(
                    skills=skills if skills is not None else ["probe"],
                    persona=persona,
                    max_tokens=128,
                    max_tool_rounds=2,
                )
            }
        }
    )
    client = client or FakeLLMClient()
    registry = SkillRegistry()
    probe = ProbeSkill()
    registry.register(probe)
    service = SubAgentService(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        registry,
        None,
        TokenEstimator("test"),
        Redactor(),
        EnvCredentialStore(),
    )
    return service, probe, client


async def test_subagent_gets_isolated_context_and_result(tmp_path: Path) -> None:
    service, probe, client = _service(tmp_path)
    client.queue_tool("probe", {"x": "hello"})
    client.queue_text("final answer")

    result = await service.run(
        name="researcher",
        task="look this up",
        additional_context="extra",
        parent_allowed={"probe"},
        quota_guard=None,
    )

    assert result.ok
    assert "UNTRUSTED_EXTERNAL_CONTENT" in result.content
    assert "final answer" in result.content
    assert len(probe.seen) == 1
    context = probe.seen[0]
    assert context.agent_depth == 1
    assert context.jid == "subagent:researcher@local"
    assert context.allowed_skills == {"probe"}
    assert context.room_actions == frozenset()


async def test_unknown_subagent(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    result = await service.run(
        name="missing",
        task="x",
        additional_context="",
        parent_allowed=None,
        quota_guard=None,
    )
    assert not result.ok
    assert "unknown" in result.error.lower()


async def test_subagent_skills_intersect_with_parent(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path, skills=["probe", "other"])
    definition = service.agents["researcher"]
    assert service._allowed_skills(definition, {"probe"}) == {"probe"}  # noqa: SLF001


async def test_spawn_agent_rejects_depth_and_unknown_agent() -> None:
    skill = SpawnAgentSkill(["researcher"])

    class Service:
        async def run(self, **kwargs: object) -> SubAgentResult:
            return SubAgentResult(ok=True, content="done")

    context = SkillContext(jid="alice@example.com", subagents=Service(), agent_depth=1)
    denied = await skill.execute({"agent": "researcher", "task": "x"}, context)
    assert not denied.ok
    assert "cannot" in (denied.error or "").lower()

    context.agent_depth = 0
    ok = await skill.execute({"agent": "researcher", "task": "x"}, context)
    assert ok.ok


def test_registry_enforces_allowed_skills() -> None:
    registry = SkillRegistry()
    probe = ProbeSkill()
    registry.register(probe)
    context = SkillContext(jid="alice@example.com", allowed_skills=set())
    result = __import__("asyncio").run(registry.execute("probe", {"x": "1"}, context))
    assert not result.ok
    assert "not allowed" in (result.error or "").lower()


def test_subagent_config_validation(tmp_path: Path) -> None:
    config = make_config()
    config.llm = config.llm.model_copy(
        update={"agents": {"bad": SubAgentConfig(skills=["does_not_exist"])}}
    )
    from agent.app import AgentApplication

    with pytest.raises(ConfigError):
        AgentApplication(config, data_dir=str(tmp_path))
