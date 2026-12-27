"""Email access levels, public opt-in, confirmations and scheduled context."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.runtime.runtime import AgentRuntime
from agent.security.capabilities import CapabilityGrant
from agent.security.credentials import Redactor
from agent.security.email_access import (
    EmailAccessError,
    EmailAccessPolicy,
    EmailAccessStore,
    level_allows,
    resolve_hat_selector,
)
from agent.security.room_permissions import RoomAction
from agent.skills.base import SkillContext
from agent.skills.email import EmailSkill
from agent.skills.registry import SkillRegistry
from tests.conftest import FakeLLMClient, make_config
from tests.test_email import FakeMailBackend, _account, _raw_mail, _service
from tests.test_runtime import FakeRouter

ROOM = "room@conference.example.com"
EDITOR = "https://example.org/hats#editor"


def _policy(tmp_path: Path) -> tuple[EmailAccessPolicy, EmailAccessStore]:
    store = EmailAccessStore(tmp_path / "email_access.json").load()
    return EmailAccessPolicy(store), store


def _ctx(
    policy: EmailAccessPolicy | None,
    *,
    levels: dict[str, str] | None = None,
    actions: frozenset[RoomAction] = frozenset(),
    public: bool = False,
    confirmed: bool = False,
    unattended: bool = False,
    jid: str = "alice@example.com",
) -> SkillContext:
    if public:
        return SkillContext(
            jid=f"{ROOM}/Alice",
            room_jid=ROOM,
            actor_key="occ:alice",
            room_actions=actions,
            email_levels=levels,
            email_access=policy,
            known_room_hats=((EDITOR, "Редактор"),),
            grants=[CapabilityGrant.parse("network"), CapabilityGrant.parse("state")],
            confirmed=confirmed,
            unattended=unattended,
        )
    return SkillContext(
        jid=jid,
        email_levels=levels,
        email_access=policy,
        room_actions=actions,
        grants=[CapabilityGrant.parse("network"), CapabilityGrant.parse("state")],
        confirmed=confirmed,
        unattended=unattended,
    )


def test_email_access_defaults_hats_public_flag_and_reset(tmp_path: Path) -> None:
    policy, _ = _policy(tmp_path)
    assert policy.resolve_levels(ROOM, affiliation="owner") == {
        "inbox": "full",
        "send": "full",
    }
    assert policy.resolve_levels(ROOM, affiliation="member") == {
        "inbox": "read",
        "send": "read",
    }
    assert policy.resolve_levels(ROOM, affiliation="none") == {
        "inbox": "none",
        "send": "none",
    }
    assert not policy.public_enabled(ROOM)
    policy.set_public_access(ROOM, True)
    policy.set_role(ROOM, "send", "member", "full")
    policy.set_hat(ROOM, "inbox", "Редактор", "full", ((EDITOR, "Редактор"),))
    assert policy.resolve_levels(ROOM, affiliation="member")["send"] == "full"
    assert (
        policy.resolve_levels(ROOM, affiliation="none", hats=((EDITOR, "Редактор"),))["inbox"]
        == "full"
    )
    assert policy.list_access(ROOM)["public_enabled"] is True
    reloaded = EmailAccessPolicy(EmailAccessStore(tmp_path / "email_access.json").load())
    assert reloaded.public_enabled(ROOM)
    assert reloaded.resolve_levels(ROOM, affiliation="member")["send"] == "full"
    assert reloaded.reset_all(ROOM)
    assert reloaded.public_enabled(ROOM)
    assert not reloaded.reset_all(ROOM)
    with pytest.raises(EmailAccessError) as exc:
        policy.set_role(ROOM, "mail", "member", "read")
    assert exc.value.code == "invalid_resource"
    with pytest.raises(EmailAccessError) as exc:
        policy.set_role(ROOM, "inbox", "member", "admin")
    assert exc.value.code == "invalid_level"
    with pytest.raises(EmailAccessError) as exc:
        resolve_hat_selector("Editor", [("u1", "Editor"), ("u2", "editor")])
    assert exc.value.code == "hat_ambiguous"
    assert level_allows("full", "full") and not level_allows("read", "full")


async def test_public_email_data_and_setup_restrictions(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    service, _, accounts, _ = _service(tmp_path, backend)
    scope = f"room:{ROOM}"
    accounts.set(_account(scope))
    backend.add_raw(scope, "INBOX", _raw_mail(subject="Room note", msgid="<r1@example.com>"))
    policy, _ = _policy(tmp_path)
    skill = EmailSkill(service)
    owner_pm = _ctx(
        policy,
        levels=policy.resolve_levels(ROOM, affiliation="owner"),
        actions=frozenset({RoomAction.MANAGE_EMAIL}),
    )
    owner_pm.jid = f"{ROOM}/Owner"
    owner_pm.room_jid = ROOM
    owner_pm.pm_identity = "occ_owner"
    owner_pm.pm_nick = "Owner"
    enabled = await skill.execute({"action": "set_public_access", "enabled": True}, owner_pm)
    assert enabled.ok and policy.public_enabled(ROOM)

    member = _ctx(
        policy,
        levels=policy.resolve_levels(ROOM, affiliation="member"),
        public=True,
    )
    listed = await skill.execute({"action": "list_messages"}, member)
    assert listed.ok and "Room note" in listed.content
    denied_flag = await skill.execute({"action": "mark_read", "uid": "1"}, member)
    assert not denied_flag.ok
    denied_send = await skill.execute(
        {"action": "send", "to": "bob@example.com", "subject": "x", "body": "y"}, member
    )
    assert not denied_send.ok
    for action_args in (
        {"action": "status"},
        {"action": "configure", "email": "a@example.com"},
        {"action": "update"},
        {"action": "remove"},
        {"action": "list_access"},
    ):
        assert not (await skill.execute(action_args, member)).ok
    assert backend.sent == []

    owner = _ctx(
        policy,
        levels=policy.resolve_levels(ROOM, affiliation="owner"),
        actions=frozenset({RoomAction.MANAGE_EMAIL}),
        public=True,
        confirmed=True,
    )
    assert (await skill.execute({"action": "mark_read", "uid": "1"}, owner)).ok
    sent = await skill.execute(
        {
            "action": "send",
            "to": "bob@example.com",
            "subject": "Room mail",
            "body": "Hello",
        },
        owner,
    )
    assert sent.ok and len(backend.sent) == 1

    policy.set_hat(ROOM, "send", "Редактор", "full", ((EDITOR, "Редактор"),))
    hat_levels = policy.resolve_levels(ROOM, affiliation="member", hats=((EDITOR, "Редактор"),))
    hat_member = _ctx(policy, levels=hat_levels, public=True, confirmed=True)
    assert (
        await skill.execute(
            {
                "action": "send",
                "to": "bob@example.com",
                "subject": "Hat mail",
                "body": "Hello",
            },
            hat_member,
        )
    ).ok
    assert len(backend.sent) == 2


async def test_email_confirmation_and_unattended_send(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    service, _, accounts, _ = _service(tmp_path, backend, config={"confirm_send": True})
    dm_scope = "user:alice@example.com"
    accounts.set(_account(dm_scope, allow_unattended=False))
    policy, _ = _policy(tmp_path)
    registry = SkillRegistry()
    registry.register(
        EmailSkill(service),
        grants=[
            CapabilityGrant.parse("network"),
            CapabilityGrant.parse("state"),
        ],
    )
    send_args = {
        "action": "send",
        "to": "bob@example.com",
        "subject": "News digest",
        "body": "See attachment",
        "attachments": [{"filename": "news.txt", "content": "item 1"}],
    }

    interactive = _ctx(policy)
    confirm = await registry.execute("email", send_args, interactive)
    assert confirm.confirmation_required
    assert "News digest" in confirm.confirmation_prompt
    assert backend.sent == []
    confirmed = await registry.execute(
        "email", send_args, _ctx(policy), confirmations_required={"email"}
    )
    assert confirmed.ok and len(backend.sent) == 1

    unattended_ctx = _ctx(policy, unattended=True)
    blocked = await registry.execute("email", send_args, unattended_ctx)
    assert not blocked.ok and "unattended" in (blocked.error or "").lower()
    assert len(backend.sent) == 1
    accounts.set(_account(dm_scope, allow_unattended=True))
    allowed = await registry.execute("email", send_args, _ctx(policy, unattended=True))
    assert allowed.ok and len(backend.sent) == 2


async def test_scheduled_dm_email_uses_unattended_flag(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    service, _, accounts, _ = _service(tmp_path, backend, config={"confirm_send": True})
    dm_scope = "user:alice@example.com"
    accounts.set(_account(dm_scope, allow_unattended=False))
    config = make_config()
    client = FakeLLMClient()
    layout = DataLayout(tmp_path / "data")
    registry = SkillRegistry()
    registry.register(
        EmailSkill(service),
        grants=[
            CapabilityGrant.parse("network"),
            CapabilityGrant.parse("state"),
        ],
    )
    runtime = AgentRuntime(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        registry,
        FilesystemSessionStore(layout.memory_dir),
        layout,
        redactor=Redactor(),
    )
    runtime.email_service = service
    policy, _ = _policy(tmp_path)
    runtime.email_access = policy
    args = {
        "action": "send",
        "to": "bob@example.com",
        "subject": "Scheduled",
        "body": "Hello",
    }
    client.queue_tool("email", args)
    client.queue_text("done")
    await runtime.handle_scheduled(
        jid="alice@example.com", room=None, prompt="send", task_id="sched-1"
    )
    assert backend.sent == []
    accounts.set(_account(dm_scope, allow_unattended=True))
    client.queue_tool("email", args)
    client.queue_text("done")
    reply = await runtime.handle_scheduled(
        jid="alice@example.com", room=None, prompt="send", task_id="sched-2"
    )
    assert reply == "done"
    assert len(backend.sent) == 1


async def test_watch_and_birthday_like_room_manage_permissions(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    service, _, accounts, _ = _service(tmp_path, backend)
    scope = f"room:{ROOM}"
    accounts.set(_account(scope))
    policy, _ = _policy(tmp_path)
    policy.set_public_access(ROOM, True)
    skill = EmailSkill(service)
    member = _ctx(
        policy,
        levels=policy.resolve_levels(ROOM, affiliation="member"),
        public=True,
    )
    assert not (await skill.execute({"action": "watch_create", "interval_seconds": 60}, member)).ok
    owner = _ctx(
        policy,
        levels=policy.resolve_levels(ROOM, affiliation="owner"),
        actions=frozenset({RoomAction.MANAGE_EMAIL}),
        public=True,
    )
    created = await skill.execute(
        {"action": "watch_create", "interval_seconds": 60, "deliver": "pm"}, owner
    )
    assert not created.ok
    created = await skill.execute({"action": "watch_create", "interval_seconds": 60}, owner)
    assert created.ok
    watches = service.list_watches(scope)
    assert len(watches) == 1 and watches[0].deliver == "room"


async def test_runtime_confirmation_roundtrip_for_email(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    service, _, accounts, _ = _service(tmp_path, backend, config={"confirm_send": True})
    accounts.set(_account("user:alice@example.com"))
    config = make_config()
    client = FakeLLMClient()
    layout = DataLayout(tmp_path / "data")
    registry = SkillRegistry()
    registry.register(
        EmailSkill(service),
        grants=[CapabilityGrant.parse("network"), CapabilityGrant.parse("state")],
    )
    runtime = AgentRuntime(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        registry,
        FilesystemSessionStore(layout.memory_dir),
        layout,
        redactor=Redactor(),
    )
    runtime.email_service = service
    policy, _ = _policy(tmp_path)
    runtime.email_access = policy
    client.queue_tool(
        "email",
        {
            "action": "send",
            "to": "bob@example.com",
            "subject": "Confirm me",
            "body": "Hello",
        },
    )
    prompt = await runtime.handle_dm("alice@example.com", "send the email")
    assert prompt is not None and "Send this email?" in prompt
    assert backend.sent == []
    reply = await runtime.handle_dm("alice@example.com", "yes")
    assert reply is not None and "Email sent" in reply
    assert len(backend.sent) == 1


def test_app_wires_email_service_skill_and_access(tmp_path: Path) -> None:
    from agent.app import AgentApplication

    config = make_config()
    config.skills.email = {"enabled": True}
    app = AgentApplication(config, data_dir=str(tmp_path))
    assert app.email is not None
    assert app.runtime.email_service is app.email
    assert app.runtime.email_access is app.email_access
    assert app.skills.get("email") is not None
    assert app.email_access is not None
