"""Nextcloud room access levels and XEP-0317 Hats."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from slixmpp.stanza import Presence

from agent.config.models import RoomConfig
from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.runtime.room_presence import RoomPresenceStore
from agent.runtime.runtime import AgentRuntime
from agent.security.credentials import Redactor
from agent.security.nextcloud_access import (
    NextcloudAccessError,
    NextcloudAccessPolicy,
    NextcloudAccessStore,
    level_allows,
    resolve_hat_selector,
)
from agent.security.room_permissions import RoomAction
from agent.skills.base import BaseSkill, SkillContext, SkillResult
from agent.skills.nextcloud import NextcloudSkill
from agent.skills.registry import SkillRegistry
from agent.xmpp.base import _extract_hats
from tests.conftest import FakeLLMClient, make_config
from tests.test_runtime import FakeRouter

ROOM = "room@conference.example.com"
EDITOR = "https://example.org/hats#editor"
HOST = "urn:example:hats:host"


def _policy(tmp_path: Path) -> tuple[NextcloudAccessPolicy, NextcloudAccessStore]:
    store = NextcloudAccessStore(tmp_path / "nextcloud_access.json").load()
    return NextcloudAccessPolicy(store), store


def test_access_defaults_roles_hats_and_persistence(tmp_path: Path) -> None:
    policy, store = _policy(tmp_path)
    assert policy.resolve_levels(ROOM, affiliation="owner") == {
        "contacts": "full",
        "calendar": "full",
        "tasks": "full",
        "notes": "full",
    }
    member = policy.resolve_levels(ROOM, affiliation="member")
    assert member == {"contacts": "read", "calendar": "read", "tasks": "read", "notes": "read"}
    guest = policy.resolve_levels(ROOM, affiliation="none")
    assert guest == {"contacts": "none", "calendar": "none", "tasks": "none", "notes": "none"}
    assert policy.resolve_levels(ROOM, affiliation="member", is_dev=True)["notes"] == "full"

    policy.set_role(ROOM, "notes", "member", "none")
    assert policy.resolve_levels(ROOM, affiliation="member")["notes"] == "none"
    assert policy.resolve_levels(ROOM, affiliation="member")["contacts"] == "read"
    policy.set_role(ROOM, "notes", "member", "full")
    assert policy.resolve_levels(ROOM, affiliation="member")["notes"] == "full"

    known = [(EDITOR, "Редактор"), (HOST, "Ведущий")]
    selector = policy.set_hat(ROOM, "notes", "Редактор", "full", known)
    assert selector == f"uri:{EDITOR}"
    # Hats only raise the effective level; other resources stay at role default.
    with_hat = policy.resolve_levels(ROOM, affiliation="member", hats=[(EDITOR, "Редактор")])
    assert with_hat["notes"] == "full"
    assert with_hat["calendar"] == "read"
    # A guest with the hat gets only the notes grant.
    guest_hat = policy.resolve_levels(ROOM, affiliation="none", hats=[(EDITOR, "Редактор")])
    assert guest_hat["notes"] == "full"
    assert guest_hat["calendar"] == "none"
    # Multiple hats use the highest grant.
    policy.set_hat(ROOM, "notes", HOST, "read", known)
    assert (
        policy.resolve_levels(
            ROOM,
            affiliation="none",
            hats=[(EDITOR, "Редактор"), (HOST, "Ведущий")],
        )["notes"]
        == "full"
    )

    reloaded = NextcloudAccessPolicy(
        NextcloudAccessStore(tmp_path / "nextcloud_access.json").load()
    )
    assert (
        reloaded.resolve_levels(ROOM, affiliation="member", hats=[(EDITOR, "Редактор")])["notes"]
        == "full"
    )
    info = reloaded.list_access(ROOM)
    assert info["role_overrides"]["notes"]["member"] == "full"
    assert info["hat_rules"]["notes"][f"uri:{EDITOR}"] == "full"


def test_access_hat_selectors_ambiguity_and_reset(tmp_path: Path) -> None:
    known = [
        ("https://example.org/hats#one", "Редактор"),
        ("https://example.org/hats#two", "редактор"),
    ]
    with pytest.raises(NextcloudAccessError) as exc:
        resolve_hat_selector("Редактор", known)
    assert exc.value.code == "hat_ambiguous"
    assert f"uri:{known[0][0]}" == resolve_hat_selector(known[0][0], known)
    unknown = resolve_hat_selector("БудущаяШапка", known)
    assert unknown == "title:будущаяшапка"

    policy, _ = _policy(tmp_path)
    assert policy.set_hat(ROOM, "notes", "БудущаяШапка", "read") == "title:будущаяшапка"
    assert (
        policy.resolve_levels(
            ROOM,
            affiliation="none",
            hats=[("https://x.test/new", "Будущаяшапка")],
        )["notes"]
        == "read"
    )

    policy.set_role(ROOM, "notes", "member", "none")
    policy.set_role(ROOM, "notes", "none", "read")
    policy.set_hat(ROOM, "notes", "Редактор", "full", known[:1])
    assert policy.reset_role(ROOM, "notes", "member")
    assert policy.resolve_levels(ROOM, affiliation="member")["notes"] == "read"
    assert policy.reset_resource(ROOM, "notes")
    assert policy.resolve_levels(ROOM, affiliation="member")["notes"] == "read"
    assert (
        policy.resolve_levels(ROOM, affiliation="member", hats=[(known[0][0], "Редактор")])["notes"]
        == "read"
    )
    assert policy.reset_all(ROOM) is False
    policy.set_role(ROOM, "calendar", "member", "none")
    assert policy.reset_all(ROOM) is True

    with pytest.raises(NextcloudAccessError) as exc:
        policy.set_role(ROOM, "unknown", "member", "read")
    assert exc.value.code == "invalid_resource"
    with pytest.raises(NextcloudAccessError) as exc:
        policy.set_role(ROOM, "notes", "bad", "read")
    assert exc.value.code == "invalid_role"
    with pytest.raises(NextcloudAccessError) as exc:
        policy.set_role(ROOM, "notes", "member", "admin")
    assert exc.value.code == "invalid_level"
    with pytest.raises(NextcloudAccessError) as exc:
        policy.set_hat(ROOM, "notes", "", "full")
    assert exc.value.code == "invalid_hat"


def test_level_allows() -> None:
    assert level_allows("full", "read")
    assert level_allows("full", "full")
    assert level_allows("read", "read")
    assert not level_allows("none", "read")
    assert not level_allows("read", "full")


def test_extract_hats_from_presence_and_room_store(tmp_path: Path) -> None:
    xml = (
        '<presence from="room@conference.example.com/Alice">'
        '<x xmlns="http://jabber.org/protocol/muc#user"><item affiliation="member"/></x>'
        '<hats xmlns="urn:xmpp:hats:0">'
        '<hat uri="https://example.org/hats#editor" title="Редактор"/>'
        '<hat uri="urn:example:hats:host" title="Ведущий"/>'
        '<hat title="No URI"/>'
        "</hats></presence>"
    )
    presence = Presence(xml=__import__("xml.etree.ElementTree").etree.ElementTree.fromstring(xml))
    assert _extract_hats(presence) == ((EDITOR, "Редактор"), (HOST, "Ведущий"))

    store = RoomPresenceStore(tmp_path / "presence.json")
    store.update(
        ROOM,
        jid="alice@example.com",
        nick="Alice",
        available=True,
        occupant_id="occ-a",
        hats=[(EDITOR, "Редактор")],
    )
    assert store.hats_for(ROOM, jid="alice@example.com", nick="Alice") == ((EDITOR, "Редактор"),)
    assert store.hats_for(ROOM, occupant_id="occ-a") == ((EDITOR, "Редактор"),)
    assert store.known_hats(ROOM) == ((EDITOR, "Редактор"),)
    # A PM update without hats preserves the presence hats.
    store.update(ROOM, jid="alice@example.com", nick="Alice", available=True)
    assert store.hats_for(ROOM, nick="Alice") == ((EDITOR, "Редактор"),)
    loaded = RoomPresenceStore(tmp_path / "presence.json").load()
    assert loaded.hats_for(ROOM, jid="alice@example.com") == ((EDITOR, "Редактор"),)
    # Unavailable clears hats.
    store.update(
        ROOM,
        jid="alice@example.com",
        nick="Alice",
        available=False,
        hats=((EDITOR, "Редактор"),),
    )
    assert store.hats_for(ROOM, nick="Alice") == ()
    assert store.known_hats(ROOM) == ()


class ProbeSkill(BaseSkill):
    skill_name = "probe"
    skill_description = "Capture skill context."
    schema = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self) -> None:
        self.contexts: list[SkillContext] = []

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        self.contexts.append(context)
        return SkillResult.success("ok")


async def test_runtime_injects_room_levels_from_hats(tmp_path: Path) -> None:
    config = make_config()
    config.room_presence_triggers = []
    config.rooms = [RoomConfig(jid=ROOM, nick="Agent", activation="all")]
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    registry = SkillRegistry()
    probe = ProbeSkill()
    registry.register(probe)
    client = FakeLLMClient()
    runtime = AgentRuntime(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        registry,
        store,
        layout,
        redactor=Redactor(),
    )
    policy, _ = _policy(tmp_path)
    policy.set_hat(ROOM, "notes", "Редактор", "full", ((EDITOR, "Редактор"),))
    policy.set_public_access(ROOM, True)
    runtime.nextcloud_access = policy
    presence = RoomPresenceStore(tmp_path / "presence.json")
    presence.update(
        ROOM,
        jid="alice@example.com",
        nick="Alice",
        available=True,
        occupant_id="occ-a",
        hats=[(EDITOR, "Редактор")],
    )
    runtime.room_presence_store = presence

    room = config.rooms[0]
    client.queue_tool("probe", {})
    client.queue_text("done")
    reply = await runtime.handle_muc(
        room,
        "alice@example.com",
        "hi",
        mentioned=True,
        addressed=True,
        affiliation="member",
        nick="Alice",
    )
    assert reply == "done"
    assert len(probe.contexts) == 1
    context = probe.contexts[0]
    assert context.nextcloud_levels is not None
    assert context.nextcloud_levels["notes"] == "full"
    assert context.nextcloud_levels["calendar"] == "read"
    assert context.known_room_hats == ((EDITOR, "Редактор"),)
    assert context.nextcloud_access is policy
    assert context.nextcloud_access.public_enabled(ROOM)
    assert runtime._actor_hats(  # noqa: SLF001
        room, real_jid="alice@example.com", nick="Alice"
    ) == ((EDITOR, "Редактор"),)


class FakeAccessService:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.last_scope = ""
        self.last_kwargs: dict[str, Any] = {}

    def account_for(self, scope: str) -> Any:
        return None

    async def list_notes(self, scope: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append("list_notes")
        self.last_scope = scope
        return [{"id": 1, "title": "Note"}]

    async def create_note(self, scope: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("create_note")
        self.last_scope = scope
        return {"id": 1, "title": "Note", "content": kwargs.get("content", "")}

    async def list_contacts(self, scope: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append("list_contacts")
        self.last_scope = scope
        return [{"uid": "c1", "name": "Bob"}]

    async def add_contact(self, scope: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("add_contact")
        self.last_scope = scope
        return {"uid": "c1", "name": kwargs.get("name", "")}

    async def get_contact(self, scope: str, selector: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("get_contact")
        self.last_scope = scope
        return {
            "uid": "c1",
            "name": "Bob",
            "birthday": "--12-20",
            "birthday_parsed": {"month": 12, "day": 20},
        }

    async def list_events(self, scope: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append("list_events")
        self.last_scope = scope
        return []

    async def add_event(self, scope: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("add_event")
        self.last_scope = scope
        self.last_kwargs = dict(kwargs)
        return {"uid": "e1"}

    async def list_tasks(self, scope: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append("list_tasks")
        self.last_scope = scope
        return []

    async def add_task(self, scope: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("add_task")
        self.last_scope = scope
        self.last_kwargs = dict(kwargs)
        return {"uid": "t1", "time_fallback": False}


def _pm_context(
    policy: NextcloudAccessPolicy | None,
    *,
    levels: dict[str, str] | None = None,
    actions: frozenset[RoomAction] = frozenset({RoomAction.MANAGE_NEXTCLOUD}),
) -> SkillContext:
    return SkillContext(
        jid=f"{ROOM}/Alice",
        room_jid=ROOM,
        pm_identity="occ_a",
        pm_nick="Alice",
        room_actions=actions,
        nextcloud_levels=levels,
        nextcloud_access=policy,
        known_room_hats=((EDITOR, "Редактор"),),
    )


def _public_context(
    policy: NextcloudAccessPolicy | None,
    *,
    levels: dict[str, str] | None = None,
    actions: frozenset[RoomAction] = frozenset(),
    actor_key: str = "occ:alice",
) -> SkillContext:
    return SkillContext(
        jid=f"{ROOM}/Alice",
        room_jid=ROOM,
        room_actions=actions,
        actor_key=actor_key,
        nextcloud_levels=levels,
        nextcloud_access=policy,
        known_room_hats=((EDITOR, "Редактор"),),
    )


async def test_access_actions_require_pm_and_manage_permission(tmp_path: Path) -> None:
    policy, _ = _policy(tmp_path)
    skill = NextcloudSkill(FakeAccessService())
    owner = _pm_context(policy)
    listed = await skill.execute({"action": "list_access"}, owner)
    assert listed.ok and "defaults" in listed.content
    hats = await skill.execute({"action": "list_room_hats"}, owner)
    assert hats.ok and EDITOR in hats.content and "Редактор" in hats.content

    set_result = await skill.execute(
        {
            "action": "set_access",
            "resource": "notes",
            "hat": "Редактор",
            "level": "full",
        },
        owner,
    )
    assert set_result.ok
    assert (
        policy.resolve_levels(ROOM, affiliation="member", hats=[(EDITOR, "Редактор")])["notes"]
        == "full"
    )

    member = _pm_context(policy, actions=frozenset())
    denied = await skill.execute(
        {"action": "set_access", "resource": "notes", "role": "member", "level": "none"},
        member,
    )
    assert not denied.ok
    assert "permission" in (denied.error or "").lower()

    # Access management is PM-only, not public room or DM.
    public = SkillContext(
        jid=f"{ROOM}/Alice", room_jid=ROOM, room_actions=frozenset({RoomAction.MANAGE_NEXTCLOUD})
    )
    assert not (await skill.execute({"action": "list_access"}, public)).ok
    dm = SkillContext(jid="alice@example.com")
    assert not (await skill.execute({"action": "list_access"}, dm)).ok

    reset = await skill.execute(
        {"action": "reset_access", "resource": "notes", "hat": "Редактор"},
        owner,
    )
    assert reset.ok
    assert (
        policy.resolve_levels(ROOM, affiliation="member", hats=[(EDITOR, "Редактор")])["notes"]
        == "read"
    )

    bad_subject = await skill.execute(
        {"action": "set_access", "resource": "notes", "level": "full"}, owner
    )
    assert not bad_subject.ok
    both = await skill.execute(
        {
            "action": "set_access",
            "resource": "notes",
            "role": "member",
            "hat": "Редактор",
            "level": "full",
        },
        owner,
    )
    assert not both.ok
    invalid = await skill.execute(
        {"action": "set_access", "resource": "notes", "hat": "x", "level": "bad"},
        owner,
    )
    assert not invalid.ok


async def test_data_actions_enforce_levels_and_admin_actions_stay_separate(
    tmp_path: Path,
) -> None:
    service = FakeAccessService()
    skill = NextcloudSkill(service)
    levels = {"contacts": "read", "calendar": "read", "tasks": "none", "notes": "read"}
    read_ctx = _pm_context(None, levels=levels, actions=frozenset())
    assert (await skill.execute({"action": "list_notes"}, read_ctx)).ok
    write_denied = await skill.execute(
        {"action": "create_note", "title": "x", "content": "y"}, read_ctx
    )
    assert not write_denied.ok
    assert "requires full" in (write_denied.error or "").lower()
    assert service.calls == ["list_notes"]

    full_ctx = _pm_context(
        None,
        levels={**levels, "notes": "full"},
        actions=frozenset(),
    )
    created = await skill.execute({"action": "create_note", "title": "x", "content": "y"}, full_ctx)
    assert created.ok
    assert service.calls[-1] == "create_note"

    none_ctx = _pm_context(
        None,
        levels={"contacts": "none", "calendar": "none", "tasks": "none", "notes": "none"},
        actions=frozenset(),
    )
    assert not (await skill.execute({"action": "list_notes"}, none_ctx)).ok
    # Account administration still requires manage_nextcloud even if notes=full.
    configure = await skill.execute(
        {"action": "configure", "base_url": "https://cloud.example", "username": "alice"},
        full_ctx,
    )
    assert not configure.ok
    assert "permission" in (configure.error or "").lower()


async def test_public_access_flag_action_and_legacy_store(tmp_path: Path) -> None:
    policy, _ = _policy(tmp_path)
    assert not policy.public_enabled(ROOM)

    legacy = tmp_path / "legacy_access.json"
    legacy.write_text('{"rooms": {}}\n', encoding="utf-8")
    legacy_policy = NextcloudAccessPolicy(NextcloudAccessStore(legacy).load())
    assert not legacy_policy.public_enabled(ROOM)

    skill = NextcloudSkill(FakeAccessService())
    owner = _pm_context(policy)
    enabled = await skill.execute({"action": "set_public_access", "enabled": True}, owner)
    assert enabled.ok
    assert policy.public_enabled(ROOM)
    assert policy.list_access(ROOM)["public_enabled"] is True

    reloaded = NextcloudAccessPolicy(
        NextcloudAccessStore(tmp_path / "nextcloud_access.json").load()
    )
    assert reloaded.public_enabled(ROOM)
    policy.set_role(ROOM, "notes", "member", "none")
    assert policy.reset_all(ROOM)
    assert policy.public_enabled(ROOM)

    member = _pm_context(policy, actions=frozenset())
    denied = await skill.execute({"action": "set_public_access", "enabled": False}, member)
    assert not denied.ok
    public = _public_context(policy, levels=reloaded.full_levels())
    assert not (await skill.execute({"action": "set_public_access", "enabled": False}, public)).ok
    dm = SkillContext(jid="alice@example.com")
    assert not (await skill.execute({"action": "set_public_access", "enabled": False}, dm)).ok
    invalid = await skill.execute({"action": "set_public_access", "enabled": "yes"}, owner)
    assert not invalid.ok
    assert policy.public_enabled(ROOM)

    disabled = await skill.execute({"action": "set_public_access", "enabled": False}, owner)
    assert disabled.ok
    assert not policy.public_enabled(ROOM)


async def test_public_room_data_uses_levels_hats_and_shared_scope(tmp_path: Path) -> None:
    policy, _ = _policy(tmp_path)
    policy.set_public_access(ROOM, True)
    service = FakeAccessService()
    skill = NextcloudSkill(service)

    member_levels = policy.resolve_levels(ROOM, affiliation="member")
    member = _public_context(policy, levels=member_levels)
    for action in ("list_contacts", "list_events", "list_tasks", "list_notes"):
        assert (await skill.execute({"action": action}, member)).ok
    assert service.last_scope == f"room:{ROOM}"
    calls_before = len(service.calls)
    writes = (
        ({"action": "add_contact", "name": "Bob"}, "add_contact"),
        ({"action": "add_event", "summary": "Meeting", "start": "2026-12-10T10:00"}, "add_event"),
        ({"action": "add_task", "summary": "Pay", "due": "2026-12-10"}, "add_task"),
        ({"action": "create_note", "title": "x", "content": "y"}, "create_note"),
    )
    for payload, _call in writes:
        assert not (await skill.execute(payload, member)).ok
    assert len(service.calls) == calls_before

    owner = _public_context(policy, levels=policy.resolve_levels(ROOM, affiliation="owner"))
    for payload, call in writes:
        assert (await skill.execute(payload, owner)).ok
        assert service.calls[-1] == call
        assert service.last_scope == f"room:{ROOM}"

    guest = _public_context(policy, levels=policy.resolve_levels(ROOM, affiliation="none"))
    assert not (await skill.execute({"action": "list_notes"}, guest)).ok

    policy.set_hat(ROOM, "notes", "Редактор", "full", ((EDITOR, "Редактор"),))
    hat_levels = policy.resolve_levels(ROOM, affiliation="member", hats=((EDITOR, "Редактор"),))
    hat_member = _public_context(policy, levels=hat_levels)
    assert (
        await skill.execute({"action": "create_note", "title": "x", "content": "y"}, hat_member)
    ).ok
    assert not (
        await skill.execute({"action": "add_task", "summary": "x", "due": "2026-12-10"}, hat_member)
    ).ok


async def test_public_room_requires_opt_in_and_blocks_pm_actions(tmp_path: Path) -> None:
    policy, _ = _policy(tmp_path)
    service = FakeAccessService()
    skill = NextcloudSkill(service)
    full = _public_context(policy, levels=policy.full_levels())
    assert not (await skill.execute({"action": "list_notes"}, full)).ok
    assert service.calls == []

    policy.set_public_access(ROOM, True)
    for payload in (
        {"action": "status"},
        {"action": "configure", "base_url": "https://cloud.example", "username": "room"},
        {"action": "update", "base_url": "https://cloud.example", "username": "room"},
        {"action": "remove"},
    ):
        result = await skill.execute(payload, full)
        assert not result.ok
    assert service.calls == []


async def test_public_reminders_deliver_room_only_and_birthday_permission(tmp_path: Path) -> None:
    policy, _ = _policy(tmp_path)
    policy.set_public_access(ROOM, True)
    service = FakeAccessService()
    skill = NextcloudSkill(service)
    levels = policy.resolve_levels(ROOM, affiliation="owner")
    ctx = _public_context(policy, levels=levels)
    event = await skill.execute(
        {
            "action": "add_event",
            "summary": "Meeting",
            "start": "2026-12-10T10:00",
            "remind_before_minutes": 10,
        },
        ctx,
    )
    assert event.ok
    target = service.last_kwargs["target"]
    assert target["deliver"] == "room"
    assert target["room_jid"] == ROOM
    assert target["target_nick"] == ""
    task = await skill.execute(
        {
            "action": "add_task",
            "summary": "Pay",
            "due": "2026-12-10T09:00",
            "remind_before_minutes": 30,
        },
        ctx,
    )
    assert task.ok
    assert service.last_kwargs["target"]["deliver"] == "room"

    calls_before = len(service.calls)
    pm_delivery = await skill.execute(
        {
            "action": "add_event",
            "summary": "Meeting",
            "start": "2026-12-10T10:00",
            "remind_before_minutes": 10,
            "deliver": "pm",
        },
        ctx,
    )
    assert not pm_delivery.ok
    assert len(service.calls) == calls_before

    class FakeScheduling:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def create(self, **kwargs: Any) -> tuple[Any, str]:
            self.kwargs = kwargs
            task_obj = type("Task", (), {"id": "dyn_1"})()
            return type("Stored", (), {"task": task_obj})(), ""

    scheduling = FakeScheduling()
    ctx.scheduling = scheduling
    denied = await skill.execute(
        {"action": "remind_birthday", "contact": "Bob", "time": "09:30"}, ctx
    )
    assert not denied.ok
    assert scheduling.kwargs == {}
    assert "get_contact" not in service.calls

    ctx.room_actions = frozenset({RoomAction.MANAGE_PUBLIC_TASKS})
    ctx.actor_key = "jid:owner@example.com"
    allowed = await skill.execute(
        {"action": "remind_birthday", "contact": "Bob", "time": "09:30"}, ctx
    )
    assert allowed.ok
    assert scheduling.kwargs["schedule"] == "30 9 20 12 *"
    assert scheduling.kwargs["visibility"] == "room"
    assert scheduling.kwargs["actor_key"] == "jid:owner@example.com"
    assert scheduling.kwargs["pm_identity"] == ""
    assert scheduling.kwargs["pm_nick"] == ""
