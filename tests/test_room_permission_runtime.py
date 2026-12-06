"""Runtime room-permission overrides."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.config.models import RoomConfig
from agent.errors import ConfigError
from agent.runtime.room_permissions import (
    RoomPermissionStore,
    apply_permission_overrides,
    validate_permission_override,
)

ROOM = "room@conference.example.com"


def test_permission_store_roundtrip_and_reset(tmp_path: Path) -> None:
    path = tmp_path / "room_permissions.json"
    store = RoomPermissionStore(path)
    store.set(ROOM, "manage_triggers", ["owner", "member"])
    assert store.overrides_for(ROOM) == {"manage_triggers": ["owner", "member"]}

    reloaded = RoomPermissionStore(path)
    reloaded.load()
    assert reloaded.overrides_for(ROOM)["manage_triggers"] == ["owner", "member"]
    assert reloaded.reset(ROOM, "manage_triggers")
    assert reloaded.overrides_for(ROOM) == {}


def test_permission_override_validation() -> None:
    assert validate_permission_override("manage_triggers", ["owner", "admin"]) == (
        "manage_triggers",
        ["owner", "admin"],
    )
    with pytest.raises(ConfigError):
        validate_permission_override("change_permissions", ["owner"])
    with pytest.raises(ConfigError):
        validate_permission_override("manage_triggers", ["superuser"])
    with pytest.raises(ConfigError):
        validate_permission_override("manage_triggers", [])


def test_apply_permission_overrides_keeps_base() -> None:
    room = RoomConfig(
        jid=ROOM,
        permissions={"invite": ["owner", "admin"]},
    )
    updated = apply_permission_overrides(room, {"manage_triggers": ["owner", "member"]})
    assert updated.permissions["invite"] == ["owner", "admin"]
    assert updated.permissions["manage_triggers"] == ["owner", "member"]
    assert "manage_triggers" not in room.permissions
