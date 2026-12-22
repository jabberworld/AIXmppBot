"""Dynamic scheduled-task service and tool."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.config.models import AgentConfig, TaskConfig
from agent.memory.store import DataLayout
from agent.runtime.scheduling import MAX_TASKS_PER_SCOPE, ScheduleService
from agent.scheduler.scheduler import Scheduler
from agent.security.room_permissions import RoomAction
from agent.skills.base import SkillContext
from agent.skills.schedule import ScheduleTaskSkill
from agent.storage.db import Database
from agent.storage.tasks import (
    FilesystemTaskDefinitionStore,
    SQLiteTaskDefinitionStore,
    StoredTask,
)
from tests.conftest import make_config


class Runner:
    async def __call__(self, task: object) -> None:
        return None


def _service(tmp_path: Path, *, now: datetime, timezone: str = "Europe/Moscow"):
    config = make_config(agent=AgentConfig(name="Test Agent", timezone=timezone))
    layout = DataLayout(tmp_path / "data")
    store = FilesystemTaskDefinitionStore(tmp_path / "state" / "tasks.json")
    scheduler = Scheduler(
        [],
        tmp_path / "state" / "scheduler.json",
        Runner(),
        clock=lambda: now,
        default_timezone=ZoneInfo(timezone),
    )
    service = ScheduleService(
        config,
        scheduler,
        store,
        layout,
        timezone=ZoneInfo(timezone),
        clock=lambda: now,
    )
    return service, scheduler, store


async def test_naive_at_uses_task_timezone(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, scheduler, store = _service(tmp_path, now=now)
    stored, error = service.create(
        jid="alice@example.com",
        room_jid=None,
        prompt="wake up",
        at="2026-12-01T09:00:00",
    )
    assert error == ""
    assert stored is not None
    assert stored.task.run_at == "2026-12-01T06:00:00+00:00"
    assert stored.task.timezone == "Europe/Moscow"
    assert [task.id for task in scheduler.list_tasks()] == [stored.task.id]
    assert [item.task.id for item in store.load()] == [stored.task.id]


async def test_create_delay_and_delete(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, scheduler, store = _service(tmp_path, now=now)
    stored, error = service.create(
        jid="alice@example.com",
        room_jid=None,
        prompt="remind me",
        delay_seconds=60,
    )
    assert error == "" and stored is not None
    assert stored.task.run_at == "2026-01-01T12:01:00+00:00"
    assert service.delete(jid="alice@example.com", room_jid=None, task_id=stored.task.id)
    assert scheduler.list_tasks() == []
    assert store.load() == []
    assert not service.delete(jid="alice@example.com", room_jid=None, task_id=stored.task.id)


async def test_notify_if_away_create_and_update(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, scheduler, store = _service(tmp_path, now=now)
    stored, error = service.create(
        jid="alice@example.com",
        room_jid=None,
        prompt="remind me",
        delay_seconds=60,
        notify_if_away=True,
    )
    assert error == "" and stored is not None
    assert stored.task.notify_if_away is True

    updated, error = service.set_notify_if_away(
        jid="alice@example.com",
        room_jid=None,
        task_id=stored.task.id,
        enabled=False,
    )
    assert error == "" and updated is not None
    assert updated.task.notify_if_away is False
    assert scheduler.list_tasks()[0].notify_if_away is False
    assert store.load()[0].task.notify_if_away is False


async def test_pm_task_scope_and_public_visibility(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    room = "room@conference.example.com"
    private, error = service.create(
        jid=f"{room}/Alice",
        room_jid=room,
        prompt="private reminder",
        delay_seconds=60,
        pm_nick="Alice",
        pm_identity="occ_abc",
        pm_occupant_id="abc",
    )
    assert error == "" and private is not None
    assert private.task.pm_nick == "Alice"
    assert private.task.pm_occupant_id == "abc"
    assert private.owner_scope.startswith("rooms/") and "/pm/" in private.owner_scope
    assert service.list(jid="alice@example.com", room_jid=room, pm_identity="occ_abc")
    assert service.list(jid="alice@example.com", room_jid=room) == []

    public, error = service.create(
        jid=f"{room}/Alice",
        room_jid=room,
        prompt="public reminder",
        delay_seconds=60,
        pm_nick="Alice",
        pm_identity="occ_abc",
        visibility="room",
    )
    assert error == "" and public is not None
    assert public.task.pm_nick == ""
    assert "/pm/" not in public.owner_scope
    assert [item.task.id for item in service.list(jid="alice@example.com", room_jid=room)] == [
        public.task.id
    ]


async def test_only_creator_can_update_notify_flag(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    stored, error = service.create(
        jid="alice@example.com",
        room_jid="room@conference.example.com",
        prompt="room reminder",
        interval_seconds=120,
    )
    assert error == "" and stored is not None
    denied, error = service.set_notify_if_away(
        jid="bob@example.com",
        room_jid="room@conference.example.com",
        task_id=stored.task.id,
        enabled=True,
    )
    assert denied is None
    assert "creator" in error


async def test_schedule_skill_can_update_notify_flag(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    skill = ScheduleTaskSkill(service)
    context = SkillContext(jid="alice@example.com")
    created = await skill.execute(
        {"action": "create", "prompt": "remind me", "delay_seconds": 60},
        context,
    )
    assert created.ok
    task_id = created.data["task_id"]
    updated = await skill.execute(
        {"action": "update", "task_id": task_id, "notify_if_away": True},
        context,
    )
    assert updated.ok
    listed = await skill.execute({"action": "list"}, context)
    assert "notify_if_away=on" in listed.content


async def test_room_tasks_are_scoped_to_room(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    stored, error = service.create(
        jid="alice@example.com",
        room_jid="room@conference.example.com",
        prompt="room reminder",
        interval_seconds=120,
    )
    assert error == "" and stored is not None
    assert stored.owner_scope.startswith("rooms/")
    assert service.list(jid="alice@example.com", room_jid="room@conference.example.com")
    assert service.list(jid="alice@example.com", room_jid=None) == []


async def test_validation_and_limits(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    _, error = service.create(
        jid="alice@example.com", room_jid=None, prompt="x", interval_seconds=30
    )
    assert "at least 60" in error
    _, error = service.create(
        jid="alice@example.com",
        room_jid=None,
        prompt="x",
        at="2025-01-01T00:00:00+00:00",
    )
    assert "past" in error
    for index in range(MAX_TASKS_PER_SCOPE):
        _, error = service.create(
            jid="alice@example.com",
            room_jid=None,
            prompt=f"task {index}",
            interval_seconds=60,
        )
        assert error == ""
    _, error = service.create(
        jid="alice@example.com", room_jid=None, prompt="too many", interval_seconds=60
    )
    assert "limit" in error


async def test_pm_can_create_public_room_task_with_permission(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    skill = ScheduleTaskSkill(service)
    room = "room@conference.example.com"
    context = SkillContext(
        jid=f"{room}/Alice",
        room_jid=room,
        pm_nick="Alice",
        pm_identity="occ_abc",
        pm_occupant_id="abc",
        room_actions=frozenset({RoomAction.SCHEDULE_TASKS, RoomAction.MANAGE_PUBLIC_TASKS}),
    )
    result = await skill.execute(
        {
            "action": "create",
            "prompt": "public morning greeting",
            "delay_seconds": 60,
            "visibility": "room",
        },
        context,
    )
    assert result.ok
    assert service.list(jid="alice@example.com", room_jid=room, pm_identity="occ_abc") == []
    public = service.list(jid="alice@example.com", room_jid=room)
    assert len(public) == 1
    assert public[0].task.pm_nick == ""


async def test_schedule_skill_requires_room_permission(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    skill = ScheduleTaskSkill(service)
    denied = await skill.execute(
        {"action": "list"},
        SkillContext(jid="alice@example.com", room_jid="room@conference.example.com"),
    )
    assert not denied.ok
    allowed = await skill.execute(
        {"action": "create", "prompt": "hello", "delay_seconds": 60},
        SkillContext(
            jid="alice@example.com",
            room_jid="room@conference.example.com",
            room_actions=frozenset({RoomAction.SCHEDULE_TASKS}),
        ),
    )
    assert allowed.ok
    assert "task_id" in allowed.data


def test_sqlite_task_store_roundtrip(tmp_path: Path) -> None:
    store = SQLiteTaskDefinitionStore(Database(tmp_path / "agent.db"))
    task = TaskConfig(
        id="dyn_test",
        prompt="check",
        jid="alice@example.com",
        interval_seconds=60,
        timezone="Europe/Moscow",
        notify_if_away=True,
        notify_jid="alice@example.com",
        notify_nick="Alice",
        pm_nick="Alice",
        pm_occupant_id="abc",
    )
    stored = StoredTask(
        task=task,
        owner_scope="users/alice",
        owner_jid="alice@example.com",
        created_at="2026-01-01T12:00:00+00:00",
        owner_key="jid:alice@example.com",
    )
    store.add(stored)
    loaded = store.load()
    assert len(loaded) == 1
    assert loaded[0].task.id == "dyn_test"
    assert loaded[0].task.timezone == "Europe/Moscow"
    assert loaded[0].owner_key == "jid:alice@example.com"
    assert loaded[0].task.notify_if_away is True
    assert loaded[0].task.notify_jid == "alice@example.com"
    assert loaded[0].task.notify_nick == "Alice"
    assert loaded[0].task.pm_nick == "Alice"
    assert loaded[0].task.pm_occupant_id == "abc"
    assert store.delete("dyn_test")
    assert store.load() == []


async def test_room_task_deletion_owner_and_moderator(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    room = "room@conference.example.com"
    stored, error = service.create(
        jid=f"{room}/Alice",
        room_jid=room,
        prompt="greet",
        interval_seconds=120,
        actor_key="jid:alice@example.com",
    )
    assert error == "" and stored is not None
    assert stored.owner_key == "jid:alice@example.com"
    assert not service.delete(
        jid=f"{room}/Bob",
        room_jid=room,
        task_id=stored.task.id,
        actor_key="jid:bob@example.com",
    )
    assert service.delete(
        jid=f"{room}/Alice",
        room_jid=room,
        task_id=stored.task.id,
        actor_key="jid:alice@example.com",
    )

    second, _ = service.create(
        jid=f"{room}/Alice",
        room_jid=room,
        prompt="greet 2",
        interval_seconds=120,
        actor_key="jid:alice@example.com",
    )
    assert second is not None
    assert service.delete(
        jid=f"{room}/Owner",
        room_jid=room,
        task_id=second.task.id,
        actor_key="jid:owner@example.com",
        is_moderator=True,
    )


async def test_room_task_legacy_synthetic_owner_requires_moderator(tmp_path: Path) -> None:
    from agent.storage.tasks import StoredTask

    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, store = _service(tmp_path, now=now)
    room = "room@conference.example.com"
    task = StoredTask(
        task=TaskConfig(
            id="legacy-room",
            prompt="legacy",
            room_jid=room,
            interval_seconds=120,
        ),
        owner_scope=service.layout.scope_for_room(room),
        owner_jid=f"{room}/Alice",
        created_at="2026-01-01T00:00:00+00:00",
    )
    store.add(task)
    assert not service.delete(
        jid=f"{room}/Alice",
        room_jid=room,
        task_id="legacy-room",
        actor_key="jid:alice@example.com",
    )
    assert service.delete(
        jid=f"{room}/Owner",
        room_jid=room,
        task_id="legacy-room",
        actor_key="jid:owner@example.com",
        is_moderator=True,
    )


async def test_schedule_skill_passes_owner_and_moderator(tmp_path: Path) -> None:
    from agent.security.room_permissions import RoomAction
    from agent.skills.base import SkillContext

    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, _, _ = _service(tmp_path, now=now)
    skill = ScheduleTaskSkill(service)
    room = "room@conference.example.com"
    creator = SkillContext(
        jid=f"{room}/Alice",
        room_jid=room,
        room_actions=frozenset({RoomAction.SCHEDULE_TASKS}),
        actor_key="jid:alice@example.com",
    )
    created = await skill.execute(
        {"action": "create", "prompt": "greet", "interval_seconds": 120}, creator
    )
    assert created.ok
    task_id = created.data["task_id"]
    other = SkillContext(
        jid=f"{room}/Bob",
        room_jid=room,
        room_actions=frozenset({RoomAction.SCHEDULE_TASKS}),
        actor_key="jid:bob@example.com",
    )
    denied = await skill.execute({"action": "delete", "task_id": task_id}, other)
    assert not denied.ok
    owner = SkillContext(
        jid=f"{room}/Owner",
        room_jid=room,
        room_actions=frozenset({RoomAction.SCHEDULE_TASKS}),
        actor_key="jid:owner@example.com",
        affiliation="owner",
    )
    assert (await skill.execute({"action": "delete", "task_id": task_id}, owner)).ok
