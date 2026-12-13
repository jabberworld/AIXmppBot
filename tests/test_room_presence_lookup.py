"""Last-seen lookup for room occupants."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.i18n import Translator
from agent.llm.tokenizer import TokenEstimator
from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.runtime.commands import CommandContext, CommandHandler
from agent.runtime.room_presence import RoomPresenceLookup, RoomPresenceStore
from agent.runtime.sessions import Session
from agent.skills.base import SkillContext
from agent.skills.room_presence import RoomPresenceLookupSkill
from tests.conftest import make_config

ROOM = "room@conference.example.com"


def _store(tmp_path: Path) -> RoomPresenceStore:
    return RoomPresenceStore(tmp_path / "room_presence.json")


def test_last_seen_tracks_join_present_and_leave(tmp_path: Path) -> None:
    store = _store(tmp_path)
    joined = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    left = joined + timedelta(hours=2)
    store.update(ROOM, jid="alice@example.com", nick="Alice", available=True, now=joined)
    occupant = store.find(ROOM, nick="Alice")
    assert occupant is not None
    assert occupant.available
    assert occupant.last_join_at == joined.isoformat()
    assert occupant.last_present_at == joined.isoformat()

    store.update(ROOM, jid="alice@example.com", nick="Alice", available=False, now=left)
    occupant = store.find(ROOM, jid="alice@example.com")
    assert occupant is not None
    assert not occupant.available
    assert occupant.last_leave_at == left.isoformat()
    assert occupant.last_present_at == joined.isoformat()


def test_lookup_and_describe(tmp_path: Path) -> None:
    store = _store(tmp_path)
    at = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    store.update(ROOM, jid="alice@example.com", nick="Alice", available=True, now=at)
    lookup = RoomPresenceLookup(store, UTC)
    occupant = lookup.lookup(ROOM, nick="alice")
    assert occupant is not None
    text = lookup.describe(occupant, "alice", Translator("en"))
    assert "currently in the room" in text
    assert "2026-12-01 09:00" in text


def test_lookup_reports_last_present_and_leave(tmp_path: Path) -> None:
    store = _store(tmp_path)
    joined = datetime(2026, 12, 12, 23, 0, tzinfo=UTC)
    left = datetime(2026, 12, 13, 17, 39, tzinfo=UTC)
    store.update(ROOM, jid="alice@example.com", nick="Alice", available=True, now=joined)
    store.update(ROOM, jid="alice@example.com", nick="Alice", available=False, now=left)
    lookup = RoomPresenceLookup(store, UTC)
    occupant = lookup.lookup(ROOM, nick="Alice")
    assert occupant is not None
    text = lookup.describe(occupant, "Alice", Translator("en"))
    assert "not currently in the room" in text
    assert "2026-12-12 23:00" in text
    assert "2026-12-13 17:39" in text


def test_old_presence_format_falls_back(tmp_path: Path) -> None:
    path = tmp_path / "room_presence.json"
    path.write_text(
        '{"room@conference.example.com": {"nick:alice": '
        '{"available": false, "last_seen": "2026-12-01T10:00:00+00:00", '
        '"jid": "", "nick": "Alice"}}}',
        encoding="utf-8",
    )
    store = RoomPresenceStore(path).load()
    occupant = store.find(ROOM, nick="Alice")
    assert occupant is not None
    assert occupant.last_leave_at == "2026-12-01T10:00:00+00:00"
    assert occupant.last_present_at == ""


async def test_presence_lookup_skill(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.update(ROOM, jid="alice@example.com", nick="Alice", available=True)
    skill = RoomPresenceLookupSkill(RoomPresenceLookup(store, UTC))
    context = SkillContext(jid="bob@example.com", room_jid=ROOM)
    result = await skill.execute({"nick": "Alice"}, context)
    assert result.ok
    assert result.data["available"] is True

    missing = await skill.execute({"nick": "Nobody"}, context)
    assert missing.ok
    assert "No presence history" in missing.content


async def test_lastseen_command(tmp_path: Path) -> None:
    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    session = Session.load(
        layout.scope_for_user("alice@example.com"),
        store,
        TokenEstimator("test"),
        budget=1000,
    )
    presence = _store(tmp_path)
    presence.update(ROOM, jid="alice@example.com", nick="Alice", available=True)
    context = CommandContext(
        session=session,
        config=config,
        jid="alice@example.com",
        translator=Translator("en"),
        room_presence_lookup=RoomPresenceLookup(presence, UTC),
    )
    from agent.config.models import RoomConfig

    context.current_room = RoomConfig(jid=ROOM, nick="Bot")
    handler = CommandHandler(config, translator=Translator("en"))
    result = handler.dispatch("/lastseen Alice", context)
    assert result is not None
    assert "currently in the room" in result.reply
