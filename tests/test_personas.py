"""Persona resolution, isolation and lifecycle (SPEC §12–14)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from agent.config.models import PersonaConfig
from agent.errors import AuthorizationError, ConfigError
from agent.memory.store import DataLayout
from agent.personas.manager import PersonaManager


def _write_persona(
    directory: Path,
    name: str,
    *,
    identity: str = "",
    instructions: str = "",
    personality: str = "",
    context: str = "",
    tier: str = "standard",
    skills: list[str] | None = None,
    max_tokens_per_message: int = 8192,
    display_name: str | None = None,
    description: str = "",
) -> None:
    persona_dir = directory / name
    persona_dir.mkdir(parents=True, exist_ok=True)
    skills_toml = ", ".join(f'"{s}"' for s in (skills or []))
    label = display_name if display_name is not None else name.title()
    (persona_dir / "persona.toml").write_text(
        f'[persona]\nid = "{name}"\nname = "{label}"\ndescription = "{description}"\n'
        f'[persona.defaults]\ntier = "{tier}"\nskills = [{skills_toml}]\n'
        f"max_tokens_per_message = {max_tokens_per_message}\n",
        encoding="utf-8",
    )
    for key, value in (
        ("identity", identity),
        ("personality", personality),
        ("instructions", instructions),
        ("context", context),
    ):
        if value:
            (persona_dir / f"{key}.md").write_text(value, encoding="utf-8")


def _manager(tmp_path: Path, global_dir: Path, **cfg) -> PersonaManager:
    layout = DataLayout(tmp_path / "data")
    config = PersonaConfig(default_persona="general", **cfg)
    return PersonaManager(layout, config, global_dirs=[global_dir])


@pytest.fixture
def globals_dir(tmp_path: Path) -> Path:
    root = tmp_path / "personas"
    _write_persona(root, "general", identity="I am the general assistant.")
    _write_persona(
        root, "coder", identity="I am a coding mentor.", tier="heavy", skills=["web_search"]
    )
    (root / "global_identity.md").write_text("", encoding="utf-8")
    return root


def test_resolve_global_persona(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    persona = manager.resolve("alice@example.com")
    assert persona.id == "general"
    assert "general assistant" in persona.render()


def test_resolve_custom_active(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    manager.set_active_persona("alice@example.com", "coder")
    persona = manager.resolve("alice@example.com")
    assert persona.id == "coder"
    assert persona.tier == "heavy"
    assert persona.skills == ["web_search"]


def test_resolution_prefers_user_identity(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    user_dir = manager.layout.user_dir("alice@example.com")
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "identity.md").write_text("I am Alice's personal assistant.", encoding="utf-8")

    persona = manager.resolve("alice@example.com")
    assert persona.identity == "I am Alice's personal assistant."
    assert persona.layers["identity"] == "scope"
    # Non-overridden documents still come from the persona layer.
    assert persona.layers.get("identity") == "scope"


def test_active_persona_is_per_user(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    manager.set_active_persona("alice@example.com", "coder")
    # Bob is unaffected.
    assert manager.active_persona("bob@example.com") == "general"


def test_unknown_persona_rejected(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    with pytest.raises(ConfigError):
        manager.set_active_persona("alice@example.com", "does-not-exist")


def test_user_persona_lifecycle(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    manager.create_user_persona("alice@example.com", "study-buddy")
    assert "study-buddy" in manager.list_user_personas("alice@example.com")

    manager.set_active_persona("alice@example.com", "study-buddy")
    assert manager.active_persona("alice@example.com") == "study-buddy"

    manager.delete_user_persona("alice@example.com", "study-buddy")
    assert "study-buddy" not in manager.list_user_personas("alice@example.com")
    assert manager.active_persona("alice@example.com") == "general"


def test_user_persona_limit(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir, max_user_personas=1)
    manager.create_user_persona("alice@example.com", "one")
    with pytest.raises(AuthorizationError):
        manager.create_user_persona("alice@example.com", "two")


def test_user_personas_can_be_disabled(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir, allow_user_personas=False)
    with pytest.raises(AuthorizationError):
        manager.create_user_persona("alice@example.com", "nope")


def test_user_personas_are_isolated(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    manager.create_user_persona("alice@example.com", "alice-only")
    assert "alice-only" in manager.list_user_personas("alice@example.com")
    assert "alice-only" not in manager.list_user_personas("bob@example.com")


def test_invalid_persona_name_rejected(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    with pytest.raises(ConfigError):
        manager.create_user_persona("alice@example.com", "../escape")


# -- room personas -----------------------------------------------------------


def test_room_persona_is_separate_from_user(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    manager.set_active_persona("alice@example.com", "coder")
    manager.set_room_active_persona("room@conference.example.com", "general")

    assert manager.active_persona("alice@example.com") == "coder"
    assert manager.active_room_persona("room@conference.example.com") == "general"


def test_room_persona_lifecycle(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    manager.create_room_persona("room@conference.example.com", "study-buddy")
    assert "study-buddy" in manager.list_room_personas("room@conference.example.com")

    manager.set_room_active_persona("room@conference.example.com", "study-buddy")
    assert manager.active_room_persona("room@conference.example.com") == "study-buddy"

    manager.delete_room_persona("room@conference.example.com", "study-buddy")
    assert "study-buddy" not in manager.list_room_personas("room@conference.example.com")
    assert manager.active_room_persona("room@conference.example.com") == "general"


def test_room_personas_are_isolated(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    manager.create_room_persona("room1@conference.example.com", "only-room1")
    assert "only-room1" in manager.list_room_personas("room1@conference.example.com")
    assert "only-room1" not in manager.list_room_personas("room2@conference.example.com")


def test_room_persona_resolution(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    room_dir = manager.layout.room_dir("room@conference.example.com")
    room_dir.mkdir(parents=True, exist_ok=True)
    (room_dir / "identity.md").write_text("I am the room assistant.", encoding="utf-8")

    persona = manager.resolve_room("room@conference.example.com")
    assert persona.identity == "I am the room assistant."
    assert persona.layers["identity"] == "scope"


def test_create_persona_escapes_description_and_skills(tmp_path: Path, globals_dir: Path) -> None:
    manager = _manager(tmp_path, globals_dir)
    description = 'Strict "reviewer"\n[persona.defaults]\ntier = "heavy"'
    manager.create_user_persona(
        "alice@example.com",
        "safe-persona",
        description=description,
        skills=["web_search"],
    )

    persona = manager.resolve("alice@example.com", "safe-persona")
    assert persona.definition.description == description
    assert persona.tier == "standard"
    assert persona.skills == ["web_search"]


def test_default_persona_exposes_schedule_task() -> None:
    root = Path(__file__).resolve().parents[1]
    body = (root / "config/personas/general-assistant/persona.toml").read_text(encoding="utf-8")
    defaults = tomllib.loads(body)["persona"]["defaults"]
    assert "schedule_task" in defaults["skills"]
    assert "room_presence_trigger" in defaults["skills"]
    assert "room_permissions" in defaults["skills"]
    assert "room_presence_lookup" in defaults["skills"]
    assert "upload_text_file" in defaults["skills"]


def test_persona_max_tokens_and_metadata(tmp_path: Path, globals_dir: Path) -> None:
    _write_persona(
        globals_dir,
        "limited",
        identity="I have a cap.",
        max_tokens_per_message=2048,
        display_name="Limited Assistant",
        description="Capped persona",
    )
    manager = _manager(tmp_path, globals_dir)
    persona = manager.resolve("alice@example.com", "limited")
    assert persona.max_tokens_per_message == 2048
    assert persona.name == "Limited Assistant"
    assert persona.description == "Capped persona"
    assert manager.describe_user_persona("alice@example.com", "limited") == (
        "Limited Assistant",
        "Capped persona",
    )

    manager.create_user_persona(
        "alice@example.com",
        "custom-cap",
        description="Custom limit",
        max_tokens_per_message=1024,
    )
    created = manager.resolve("alice@example.com", "custom-cap")
    assert created.max_tokens_per_message == 1024
    assert created.description == "Custom limit"
    with pytest.raises(ConfigError, match="max_tokens_per_message"):
        manager.create_user_persona("alice@example.com", "too-big", max_tokens_per_message=999999)
    invalid = manager.layout.user_dir("alice@example.com") / "personas" / "bad-load"
    invalid.mkdir(parents=True)
    (invalid / "persona.toml").write_text(
        '[persona]\nid = "bad-load"\nname = "Bad"\n'
        "[persona.defaults]\nmax_tokens_per_message = 10\n",
        encoding="utf-8",
    )
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        manager.resolve("alice@example.com", "bad-load")
