"""Missed-reminder and room-presence stores."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.runtime.missed import MissedReminderStore
from agent.runtime.room_presence import RoomPresenceStore

ROOM = "room@conference.example.com"


def test_missed_dm_and_room_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "state" / "missed.json"
    store = MissedReminderStore(path)
    store.add(
        task_id="dm1",
        channel="dm",
        recipient_jid="alice@example.com",
        prompt="prompt",
        result="dm result",
    )
    store.add(
        task_id="room1",
        channel="room",
        recipient_jid="bob@example.com",
        room_jid=ROOM,
        nick="Bob",
        prompt="room prompt",
        result="room result",
    )

    reloaded = MissedReminderStore(path).load()
    assert len(reloaded.pending_dm("alice@example.com")) == 1
    assert len(reloaded.pending_room(ROOM, jid="bob@example.com", nick="Bob")) == 1
    assert reloaded.pending_room(ROOM, nick="Other") == []


def test_missed_room_pm_matches_nick(tmp_path: Path) -> None:
    store = MissedReminderStore(tmp_path / "missed.json")
    store.add(
        task_id="pm1",
        channel="room_pm",
        recipient_jid=f"{ROOM}/Alice",
        room_jid=ROOM,
        nick="Alice",
        result="private result",
    )
    assert store.pending_room_pm(ROOM, nick="Alice")
    assert store.pending_room_pm(ROOM, nick="Bob") == []


def test_missed_anonymous_matches_by_nick(tmp_path: Path) -> None:
    store = MissedReminderStore(tmp_path / "missed.json")
    store.add(
        task_id="room2",
        channel="room",
        recipient_jid=f"{ROOM}/Alice",
        room_jid=ROOM,
        nick="Alice",
        prompt="prompt",
        result="result",
    )
    assert store.pending_room(ROOM, jid=f"{ROOM}/Alice", nick="Alice")
    assert not store.pending_room(ROOM, jid=f"{ROOM}/Bob", nick="Bob")


def test_missed_deduplicates_and_marks_delivered(tmp_path: Path) -> None:
    store = MissedReminderStore(tmp_path / "missed.json")
    first = store.add(
        task_id="same",
        channel="dm",
        recipient_jid="alice@example.com",
        result="one",
    )
    second = store.add(
        task_id="same",
        channel="dm",
        recipient_jid="alice@example.com",
        result="two",
    )
    assert first is not None and second is None
    store.mark_delivered([first.id])
    assert store.pending_dm("alice@example.com") == []


def test_missed_prunes_old_and_limits(tmp_path: Path) -> None:
    store = MissedReminderStore(tmp_path / "missed.json")
    old = datetime.now(UTC) - timedelta(days=40)
    store.add(
        task_id="old",
        channel="dm",
        recipient_jid="alice@example.com",
        result="old",
        now=old,
    )
    store.prune()
    assert store.items == []

    now = datetime.now(UTC)
    for index in range(25):
        store.add(
            task_id=f"t{index}",
            channel="dm",
            recipient_jid="alice@example.com",
            result=str(index),
            now=now,
        )
    assert len(store.pending_dm("alice@example.com")) == 20


def test_room_presence_tracks_join_leave(tmp_path: Path) -> None:
    path = tmp_path / "room_presence.json"
    store = RoomPresenceStore(path)
    store.update(ROOM, jid="alice@example.com", nick="Alice", available=True)
    assert store.is_present(ROOM, jid="alice@example.com", nick="Alice")
    assert store.nick_for(ROOM, "alice@example.com") == "Alice"
    store.update(ROOM, jid="alice@example.com", nick="Alice", available=False)
    assert not store.is_present(ROOM, jid="alice@example.com", nick="Alice")

    reloaded = RoomPresenceStore(path).load()
    assert not reloaded.is_present(ROOM, jid="alice@example.com", nick="Alice")
    assert reloaded.nick_for(ROOM, "alice@example.com") == "Alice"


def test_room_presence_occupant_id_follows_nick_change(tmp_path: Path) -> None:
    store = RoomPresenceStore(tmp_path / "room_presence.json")
    store.update(ROOM, jid=f"{ROOM}/Old", nick="Old", available=True, occupant_id="stable")
    assert store.occupant_id_for(ROOM, nick="Old") == "stable"
    store.update(ROOM, jid=f"{ROOM}/New", nick="New", available=True, occupant_id="stable")
    assert store.nick_for_occupant_id(ROOM, "stable") == "New"


def test_room_presence_anonymous_by_nick(tmp_path: Path) -> None:
    store = RoomPresenceStore(tmp_path / "room_presence.json")
    store.update(ROOM, jid=f"{ROOM}/Alice", nick="Alice", available=True)
    assert store.is_present(ROOM, jid=f"{ROOM}/Alice", nick="Alice")
    store.update(ROOM, jid=f"{ROOM}/Alice", nick="Alice", available=False)
    assert not store.is_present(ROOM, jid=f"{ROOM}/Alice", nick="Alice")
