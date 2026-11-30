"""Per-room runtime settings and override persistence."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent.config.models import RoomConfig
from agent.runtime.room_settings import (
    RoomSettingsStore,
    apply_room_settings,
    parse_room_setting,
)


def test_room_defaults_to_address_activation() -> None:
    room = RoomConfig(jid="room@conference.example.com")
    assert room.activation == "address"
    assert room.min_affiliation == "member"


def test_parse_room_settings() -> None:
    assert parse_room_setting("activation", "ignore") == "ignore"
    assert parse_room_setting("ACTIVATION", "ADDRESS") == "address"
    assert parse_room_setting("min_affiliation", "admin") == "admin"
    assert parse_room_setting("activation", "sometimes") is None
    assert parse_room_setting("unknown", "x") is None


def test_apply_room_settings_validates() -> None:
    room = RoomConfig(jid="room@conference.example.com")
    updated = apply_room_settings(room, {"activation": "all", "min_affiliation": "owner"})
    assert updated.activation == "all"
    assert updated.min_affiliation == "owner"
    assert room.activation == "address"  # original untouched
    with pytest.raises(ValueError):
        apply_room_settings(room, {"password": "oops"})
    with pytest.raises(ValidationError):
        apply_room_settings(room, {"activation": "sometimes"})


def test_room_settings_store_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "state" / "room_settings.json"
    store = RoomSettingsStore(path)
    store.update(
        "Room@Conference.Example.com",
        {"activation": "mention", "min_affiliation": "admin"},
    )
    assert store.overrides_for("room@conference.example.com") == {
        "activation": "mention",
        "min_affiliation": "admin",
    }

    reloaded = RoomSettingsStore(path)
    reloaded.load()
    assert reloaded.overrides_for("room@conference.example.com")["activation"] == "mention"


def test_room_settings_store_ignores_corrupt_data(tmp_path: Path) -> None:
    path = tmp_path / "room_settings.json"
    path.write_text("not json", encoding="utf-8")
    assert RoomSettingsStore(path).load() == {}

    path.write_text(
        '{"room@conference.example.com": {"activation": "all", "unknown": "x"}}',
        encoding="utf-8",
    )
    store = RoomSettingsStore(path)
    store.load()
    assert store.overrides_for("room@conference.example.com") == {"activation": "all"}
