"""Room-presence triggers: matching, recurrence, persistence and permissions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent.config.models import RoomPresenceTriggerConfig
from agent.errors import ConfigError
from agent.runtime.room_triggers import (
    RoomPresenceEvent,
    RoomPresenceTriggerManager,
    RoomPresenceTriggerService,
    RoomPresenceTriggerStore,
    RoomTriggerStateStore,
    StoredRoomTrigger,
    validate_room_trigger,
)
from agent.security.room_permissions import RoomAction
from agent.skills.base import SkillContext
from agent.skills.room_trigger import RoomPresenceTriggerSkill

ROOM = "room@conference.example.com"


def _trigger(**overrides: object) -> RoomPresenceTriggerConfig:
    data = {
        "id": "birthday",
        "room_jid": ROOM,
        "nick": "Alice",
        "recurrence": "once",
        "start_at": "2026-12-01T06:00:00+00:00",
        "end_at": "2026-12-01T12:00:00+00:00",
        "prompt": "Congratulate {nick}",
    }
    data.update(overrides)
    return RoomPresenceTriggerConfig.model_validate(data)


def _event(
    *,
    at: datetime = datetime(2026, 12, 1, 7, 0, tzinfo=UTC),
    nick: str = "Alice",
    jid: str = "alice@example.com",
    previous: bool | None = False,
    initial: bool = False,
) -> RoomPresenceEvent:
    return RoomPresenceEvent(
        room_jid=ROOM,
        jid=jid,
        nick=nick,
        affiliation="member",
        available=True,
        previous_available=previous,
        initial=initial,
        at=at,
    )


class Runner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, trigger, event) -> bool:
        self.calls.append(trigger.id)
        return True


def _manager(tmp_path: Path, triggers: list[RoomPresenceTriggerConfig]):
    store = RoomPresenceTriggerStore(tmp_path / "triggers.json")
    state = RoomTriggerStateStore(tmp_path / "state.json")
    runner = Runner()
    manager = RoomPresenceTriggerManager(triggers, store, state, runner, UTC)
    return manager, runner, store, state


async def test_once_trigger_fires_inside_window_once(tmp_path: Path) -> None:
    manager, runner, _, _ = _manager(tmp_path, [_trigger()])
    assert await manager.handle(_event()) == ["birthday"]
    assert await manager.handle(_event()) == []
    assert runner.calls == ["birthday"]


async def test_trigger_ignores_outside_window_target_and_initial(tmp_path: Path) -> None:
    manager, runner, _, _ = _manager(tmp_path, [_trigger()])
    assert await manager.handle(_event(at=datetime(2026, 12, 1, 13, 0, tzinfo=UTC))) == []
    assert await manager.handle(_event(nick="Bob")) == []
    assert await manager.handle(_event(previous=True)) == []
    assert await manager.handle(_event(previous=None)) == []
    assert await manager.handle(_event(initial=True)) == []
    assert runner.calls == []


async def test_daily_trigger_fires_once_per_day(tmp_path: Path) -> None:
    trigger = _trigger(
        recurrence="daily",
        start_at="",
        end_at="",
        window_start="06:00",
        window_end="12:00",
    )
    manager, runner, _, _ = _manager(tmp_path, [trigger])
    day1 = datetime(2026, 12, 1, 7, 0, tzinfo=UTC)
    day2 = day1 + timedelta(days=1)
    assert await manager.handle(_event(at=day1)) == ["birthday"]
    assert await manager.handle(_event(at=day1 + timedelta(hours=1))) == []
    assert await manager.handle(_event(at=day2)) == ["birthday"]
    assert runner.calls == ["birthday", "birthday"]


async def test_weekly_trigger_checks_weekday(tmp_path: Path) -> None:
    trigger = _trigger(
        recurrence="weekly",
        start_at="",
        end_at="",
        window_start="06:00",
        window_end="12:00",
        weekdays=["mon"],
    )
    manager, _, _, _ = _manager(tmp_path, [trigger])
    monday = datetime(2026, 12, 7, 7, 0, tzinfo=UTC)
    assert monday.weekday() == 0
    assert await manager.handle(_event(at=monday)) == ["birthday"]
    assert await manager.handle(_event(at=monday + timedelta(days=1))) == []


async def test_target_jid_and_affiliation(tmp_path: Path) -> None:
    trigger = _trigger(nick="", jid="alice@example.com", min_affiliation="admin")
    manager, _, _, _ = _manager(tmp_path, [trigger])
    event = _event()
    event = RoomPresenceEvent(
        room_jid=event.room_jid,
        jid=event.jid,
        nick="ignored",
        affiliation="admin",
        available=True,
        previous_available=False,
        initial=False,
        at=event.at,
    )
    assert await manager.handle(event) == ["birthday"]


def test_validate_trigger_fields() -> None:
    validate_room_trigger(_trigger(), UTC)
    with pytest.raises(ConfigError):
        validate_room_trigger(_trigger(jid="", nick=""), UTC)
    with pytest.raises(ConfigError):
        validate_room_trigger(_trigger(recurrence="daily", start_at="", end_at=""), UTC)
    with pytest.raises(ConfigError):
        validate_room_trigger(
            _trigger(
                recurrence="weekly",
                start_at="",
                end_at="",
                window_start="06:00",
                window_end="12:00",
                weekdays=[],
            ),
            UTC,
        )


async def test_trigger_tool_permissions_and_lifecycle(tmp_path: Path) -> None:
    store = RoomPresenceTriggerStore(tmp_path / "triggers.json")
    service = RoomPresenceTriggerService([], store, UTC)
    skill = RoomPresenceTriggerSkill(service)
    context = SkillContext(jid="alice@example.com", room_jid=ROOM)

    denied = await skill.execute({"action": "list"}, context)
    assert not denied.ok

    context.room_actions = frozenset({RoomAction.MANAGE_TRIGGERS})
    created = await skill.execute(
        {
            "action": "create",
            "nick": "Alice",
            "recurrence": "once",
            "start_at": "2026-12-01T06:00:00+00:00",
            "end_at": "2026-12-01T12:00:00+00:00",
            "prompt": "Congratulate {nick}",
        },
        context,
    )
    assert created.ok
    trigger_id = created.data["trigger_id"]
    listed = await skill.execute({"action": "list"}, context)
    assert trigger_id in listed.content
    deleted = await skill.execute({"action": "delete", "trigger_id": trigger_id}, context)
    assert deleted.ok
    assert service.list(ROOM) == []


async def test_dynamic_trigger_create_list_delete(tmp_path: Path) -> None:
    store = RoomPresenceTriggerStore(tmp_path / "triggers.json")
    service = RoomPresenceTriggerService([], store, UTC)
    stored, error = service.create(
        owner_jid="alice@example.com",
        owner_nick="Alice",
        room_jid=ROOM,
        trigger=_trigger(id="dynamic"),
    )
    assert error == "" and stored is not None
    assert [view.trigger.id for view in service.list(ROOM)] == ["dynamic"]

    denied, error = service.delete(owner_jid="bob@example.com", room_jid=ROOM, trigger_id="dynamic")
    assert not denied and "creator" in error
    assert service.delete(owner_jid="alice@example.com", room_jid=ROOM, trigger_id="dynamic")[0]


async def test_dynamic_once_trigger_is_removed_after_fire(tmp_path: Path) -> None:
    store = RoomPresenceTriggerStore(tmp_path / "triggers.json")
    state = RoomTriggerStateStore(tmp_path / "state.json")
    runner = Runner()
    stored, _ = RoomPresenceTriggerService([], store, UTC).create(
        owner_jid="alice@example.com",
        owner_nick="Alice",
        room_jid=ROOM,
        trigger=_trigger(id="dynamic"),
    )
    assert stored is not None
    manager = RoomPresenceTriggerManager([], store, state, runner, UTC)
    assert await manager.handle(_event()) == ["dynamic"]
    assert store.for_room(ROOM) == []


async def test_dynamic_trigger_moderation_and_stable_owner_keys(tmp_path: Path) -> None:
    store = RoomPresenceTriggerStore(tmp_path / "triggers.json")
    service = RoomPresenceTriggerService([], store, UTC)
    stored, error = service.create(
        owner_jid=f"{ROOM}/Alice",
        owner_nick="Alice",
        room_jid=ROOM,
        trigger=_trigger(id="dynamic-mod"),
        actor_key="jid:alice@example.com",
    )
    assert error == "" and stored is not None

    # Another user with a grant cannot delete, even with a synthetic JID.
    denied, error = service.delete(
        actor_key="jid:bob@example.com",
        room_jid=ROOM,
        trigger_id="dynamic-mod",
    )
    assert not denied and "moderator" in error
    denied, _ = service.delete(
        actor_key="",
        room_jid=ROOM,
        trigger_id="dynamic-mod",
    )
    assert not denied
    # Owner/admin/bot-admin moderation bypasses creator checks.
    assert service.delete(
        actor_key="jid:owner@example.com",
        room_jid=ROOM,
        trigger_id="dynamic-mod",
        is_moderator=True,
    )[0]

    # Legacy synthetic room/nick cannot prove ownership to non-moderators.
    legacy = StoredRoomTrigger(
        trigger=_trigger(id="legacy"),
        owner_jid=f"{ROOM}/Alice",
        owner_nick="Alice",
        created_at="2026-01-01T00:00:00+00:00",
    )
    store.add(legacy)
    assert not service.delete(
        actor_key="jid:alice@example.com", room_jid=ROOM, trigger_id="legacy"
    )[0]
    assert service.delete(
        actor_key="jid:owner@example.com",
        room_jid=ROOM,
        trigger_id="legacy",
        is_moderator=True,
    )[0]


async def test_dynamic_trigger_legacy_real_jid_owner_can_delete(tmp_path: Path) -> None:
    store = RoomPresenceTriggerStore(tmp_path / "triggers.json")
    service = RoomPresenceTriggerService([], store, UTC)
    store.add(
        StoredRoomTrigger(
            trigger=_trigger(id="legacy-real"),
            owner_jid="alice@example.com",
            owner_nick="Alice",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    assert service.delete(
        actor_key="jid:alice@example.com", room_jid=ROOM, trigger_id="legacy-real"
    )[0]


async def test_trigger_skill_creator_and_moderation(tmp_path: Path) -> None:
    store = RoomPresenceTriggerStore(tmp_path / "triggers.json")
    service = RoomPresenceTriggerService([], store, UTC)
    skill = RoomPresenceTriggerSkill(service)
    actions = frozenset({RoomAction.MANAGE_TRIGGERS})
    creator = SkillContext(
        jid=f"{ROOM}/Alice",
        room_jid=ROOM,
        room_actions=actions,
        actor_key="jid:alice@example.com",
    )
    created = await skill.execute(
        {
            "action": "create",
            "nick": "Alice",
            "recurrence": "once",
            "start_at": "2026-12-01T06:00:00+00:00",
            "end_at": "2026-12-01T12:00:00+00:00",
            "prompt": "Congratulate {nick}",
        },
        creator,
    )
    assert created.ok
    trigger_id = created.data["trigger_id"]
    other = SkillContext(
        jid=f"{ROOM}/Bob",
        room_jid=ROOM,
        room_actions=actions,
        actor_key="jid:bob@example.com",
    )
    assert not (await skill.execute({"action": "delete", "trigger_id": trigger_id}, other)).ok
    owner = SkillContext(
        jid=f"{ROOM}/Owner",
        room_jid=ROOM,
        room_actions=actions,
        actor_key="jid:owner@example.com",
        affiliation="owner",
    )
    assert (await skill.execute({"action": "delete", "trigger_id": trigger_id}, owner)).ok
