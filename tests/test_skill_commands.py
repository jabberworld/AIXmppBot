"""Runtime skill management commands (SPEC §30)."""

from __future__ import annotations

from pathlib import Path

from agent.i18n import Translator
from agent.llm.tokenizer import TokenEstimator
from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.runtime.commands import CommandContext, CommandHandler
from agent.runtime.sessions import Session
from agent.runtime.skills_state import SkillStateStore
from agent.skills.registry import SkillRegistry
from tests.conftest import make_config
from tests.test_skills import EchoSkill


def _context(
    tmp_path: Path,
    *,
    is_dev: bool = True,
    registry: SkillRegistry | None = None,
    state: SkillStateStore | None = None,
):
    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    session = Session.load(
        layout.scope_for_user("alice@example.com"),
        store,
        TokenEstimator("test"),
        budget=1000,
    )
    registry = registry or SkillRegistry()
    if registry.get("echo") is None:
        registry.register(EchoSkill())
    state = state or SkillStateStore(layout.state_dir / "skills.json").load()
    context = CommandContext(
        session=session,
        config=config,
        jid="admin@example.com" if is_dev else "alice@example.com",
        is_dev=is_dev,
        translator=Translator("en"),
        skills_registry=registry,
        skill_state=state,
    )
    return CommandHandler(config, translator=Translator("en")), context, registry, state


def test_skill_info(tmp_path: Path) -> None:
    handler, context, _, _ = _context(tmp_path)
    result = handler.dispatch("/skill info echo", context)
    assert result is not None
    assert "echo" in result.reply
    assert "Echo the input." in result.reply
    assert "enabled" in result.reply


def test_skill_disable_persists(tmp_path: Path) -> None:
    handler, context, registry, state = _context(tmp_path)
    result = handler.dispatch("/skill disable echo", context)
    assert result is not None
    assert "disabled" in result.reply
    registration = registry.get("echo")
    assert registration is not None and not registration.enabled

    reloaded = SkillStateStore(state.path).load()
    assert reloaded.disabled == {"echo"}


def test_skill_enable_clears_state(tmp_path: Path) -> None:
    handler, context, registry, state = _context(tmp_path)
    handler.dispatch("/skill disable echo", context)
    result = handler.dispatch("/skill enable echo", context)
    assert result is not None
    registration = registry.get("echo")
    assert registration is not None and registration.enabled
    assert SkillStateStore(state.path).load().disabled == set()


def test_skill_management_is_admin_only(tmp_path: Path) -> None:
    handler, context, registry, _ = _context(tmp_path, is_dev=False)
    result = handler.dispatch("/skill disable echo", context)
    assert result is not None
    assert "administrators" in result.reply.lower()
    registration = registry.get("echo")
    assert registration is not None and registration.enabled


def test_skill_list_shows_status(tmp_path: Path) -> None:
    handler, context, registry, _ = _context(tmp_path)
    registry.set_enabled("echo", False)
    result = handler.dispatch("/skill list", context)
    assert result is not None
    assert "echo" in result.reply
    assert "disabled" in result.reply


def test_skill_delete_is_staged(tmp_path: Path) -> None:
    handler, context, registry, _ = _context(tmp_path)
    result = handler.dispatch("/skill delete echo", context)
    assert result is not None
    assert "generated" in result.reply.lower()
    assert registry.get("echo") is not None


def test_unknown_skill(tmp_path: Path) -> None:
    handler, context, _, _ = _context(tmp_path)
    result = handler.dispatch("/skill info missing", context)
    assert result is not None
    assert "unknown" in result.reply.lower()
