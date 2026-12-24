"""Application wiring: chat states, transport callbacks and startup report."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from agent.app import AgentApplication, startup_report
from agent.config.models import RoomConfig, RoomPresenceTriggerConfig, TaskConfig
from agent.errors import LLMConnectionError
from agent.xmpp.events import (
    MessageEvent,
    MUCMessageEvent,
    MUCPrivateMessageEvent,
    PresenceEvent,
)
from tests.conftest import make_config


class FakeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []  # (kind, to, body)
        self.chat_states: list[tuple[str, str]] = []
        self.muc: list[tuple[str, str]] = []
        self.pm: list[tuple[str, str, str]] = []
        self.oob: list[dict[str, str]] = []
        self.rooms: dict[str, RoomConfig] = {}

    def register_room(self, room: RoomConfig) -> None:
        self.rooms[room.jid.lower()] = room

    def room_for(self, room_jid: str) -> RoomConfig | None:
        return self.rooms.get(room_jid.lower())

    async def send_message(self, to_jid: str, body: str, **kwargs) -> None:
        self.sent.append(("dm", to_jid, body))
        if kwargs.get("oob_url"):
            self.oob.append(dict(kwargs))

    async def send_chat_state(self, to_jid: str, state: str) -> None:
        self.chat_states.append((to_jid, state))

    async def send_muc_message(self, room_jid: str, body: str, **kwargs) -> None:
        self.muc.append((room_jid, body))
        if kwargs.get("oob_url"):
            self.oob.append(dict(kwargs))

    async def send_muc_private_message(self, room_jid: str, nick: str, body: str, **kwargs) -> None:
        self.pm.append((room_jid, nick, body))
        if kwargs.get("oob_url"):
            self.oob.append(dict(kwargs))

    async def send_presence(self, **kwargs) -> None:
        pass


def _app(tmp_path, **overrides) -> AgentApplication:
    config = make_config(**overrides)
    return AgentApplication(config, data_dir=str(tmp_path))


def test_room_settings_override_applied_on_startup(tmp_path) -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    state = tmp_path / "state"
    state.mkdir()
    (state / "room_settings.json").write_text(
        json.dumps(
            {
                "room@conference.example.com": {
                    "activation": "all",
                    "min_affiliation": "admin",
                }
            }
        ),
        encoding="utf-8",
    )

    app = AgentApplication(config, data_dir=str(tmp_path))
    room = app.transport.room_for("room@conference.example.com")
    assert room is not None
    assert room.activation == "all"
    assert room.min_affiliation == "admin"


def test_update_room_settings_validates_and_persists(tmp_path) -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    app = AgentApplication(config, data_dir=str(tmp_path))

    assert app.update_room_settings("room@conference.example.com", {"activation": "mention"})
    room = app.transport.room_for("room@conference.example.com")
    assert room is not None and room.activation == "mention"

    assert not app.update_room_settings("room@conference.example.com", {"activation": "nope"})
    assert not app.update_room_settings("room@conference.example.com", {"password": "x"})

    reloaded = AgentApplication(config, data_dir=str(tmp_path))
    room = reloaded.transport.room_for("room@conference.example.com")
    assert room is not None and room.activation == "mention"


def test_room_permission_overrides_persist_and_reset(tmp_path) -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    app = AgentApplication(config, data_dir=str(tmp_path))

    assert app.update_room_permissions(
        "room@conference.example.com", "manage_triggers", ["owner", "member"]
    )
    assert app.list_room_permissions("room@conference.example.com")["manage_triggers"] == [
        "member",
        "owner",
    ]

    reloaded = AgentApplication(config, data_dir=str(tmp_path))
    assert reloaded.list_room_permissions("room@conference.example.com")["manage_triggers"] == [
        "member",
        "owner",
    ]

    assert not app.update_room_permissions(
        "room@conference.example.com", "change_permissions", ["owner"]
    )
    assert app.update_room_permissions("room@conference.example.com", "manage_triggers", None)
    assert app.list_room_permissions("room@conference.example.com")["manage_triggers"] == [
        "admin",
        "owner",
    ]


async def test_dm_sends_composing_then_active(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake

    async def fake_handle_dm(jid, text, *, message_id=None, attachment_urls=None):
        return "the answer"

    monkeypatch.setattr(app.runtime, "handle_dm", fake_handle_dm)

    await app._handle_dm(MessageEvent(sender_jid="alice@example.com", text="hi"))

    assert fake.chat_states[0] == ("alice@example.com", "composing")
    assert fake.chat_states[-1] == ("alice@example.com", "active")
    assert fake.sent[-1] == ("dm", "alice@example.com", "the answer")


async def test_command_does_not_send_composing(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake

    async def fake_handle_dm(jid, text, *, message_id=None, attachment_urls=None):
        return "pong"

    monkeypatch.setattr(app.runtime, "handle_dm", fake_handle_dm)

    await app._handle_dm(MessageEvent(sender_jid="alice@example.com", text="/ping"))

    # Slash commands must not emit a composing state (SPEC §5).
    assert all(state[1] != "composing" for state in fake.chat_states)


async def test_muc_pm_reply_uses_room_nick_path(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    fake.register_room(room)

    async def fake_handle_pm(room_arg, jid, text, **kwargs):
        return "private answer"

    monkeypatch.setattr(app.runtime, "handle_muc_pm", fake_handle_pm)
    event = MUCPrivateMessageEvent(
        room_jid=room.jid,
        sender_jid=f"{room.jid}/Alice",
        nick="Alice",
        text="hello",
        real_jid="alice@example.com",
        affiliation="member",
    )
    await app._handle_muc_pm(room, event)
    assert fake.pm == [(room.jid, "Alice", "private answer")]
    assert fake.chat_states == [
        (f"{room.jid}/Alice", "composing"),
        (f"{room.jid}/Alice", "active"),
    ]


async def test_scheduled_pm_missed_stays_private(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    fake.register_room(room)
    app.room_presence.update(room.jid, nick="Alice", available=False)

    async def fake_handle_scheduled(*, jid, room, prompt, task_id, **kwargs):
        return "missed private result"

    monkeypatch.setattr(app.runtime, "handle_scheduled", fake_handle_scheduled)
    task = TaskConfig(
        id="pm-missed",
        prompt="private remind",
        room_jid=room.jid,
        pm_nick="Alice",
        pm_occupant_id="occ-1",
        notify_if_away=True,
    )
    await app._run_scheduled_task(task)
    assert fake.pm == []
    assert app.missed.pending_room_pm(room.jid, nick="Alice")

    await app._handle_presence(
        PresenceEvent(
            jid="alice@example.com",
            available=True,
            room_jid=room.jid,
            nick="Alice",
        )
    )
    assert len(fake.pm) == 1
    assert "missed private result" in fake.pm[0][2]
    assert app.missed.pending_room_pm(room.jid, nick="Alice") == []


async def test_muc_pm_none_reply_sets_paused(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    fake.register_room(room)

    async def fake_handle_pm(room_arg, jid, text, **kwargs):
        return None

    monkeypatch.setattr(app.runtime, "handle_muc_pm", fake_handle_pm)
    event = MUCPrivateMessageEvent(
        room_jid=room.jid,
        sender_jid=f"{room.jid}/Alice",
        nick="Alice",
        text="hello",
        real_jid="alice@example.com",
        affiliation="member",
    )
    await app._handle_muc_pm(room, event)
    assert fake.chat_states[-1] == (f"{room.jid}/Alice", "paused")


async def test_scheduled_pm_task_uses_private_channel(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    fake.register_room(room)

    async def fake_handle_scheduled(*, jid, room, prompt, task_id, **kwargs):
        assert kwargs.get("pm_nick") == "Alice"
        return "private result"

    monkeypatch.setattr(app.runtime, "handle_scheduled", fake_handle_scheduled)
    task = TaskConfig(
        id="pm-task",
        prompt="private remind",
        room_jid=room.jid,
        pm_nick="Alice",
        pm_occupant_id="occ-1",
    )
    await app._run_scheduled_task(task)
    assert fake.muc == []
    assert fake.pm == [(room.jid, "Alice", "private result")]


async def test_scheduled_dm_offline_queues_missed(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake

    async def fake_handle_scheduled(*, jid, room, prompt, task_id, **kwargs):
        return "reminder result"

    monkeypatch.setattr(app.runtime, "handle_scheduled", fake_handle_scheduled)
    task = TaskConfig(
        id="dm-reminder",
        prompt="remind me",
        jid="alice@example.com",
        notify_if_away=True,
    )
    app.presence.state.available["alice@example.com"] = False

    await app._run_scheduled_task(task)
    assert fake.sent == []
    assert len(app.missed.pending_dm("alice@example.com")) == 1

    await app._handle_presence(PresenceEvent(jid="alice@example.com", available=True))
    assert len(fake.sent) == 1
    assert "reminder result" in fake.sent[0][2]
    assert app.missed.pending_dm("alice@example.com") == []


async def test_room_presence_trigger_fires_on_join(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    fake.register_room(room)
    now = datetime.now(UTC)
    trigger = RoomPresenceTriggerConfig(
        id="birthday",
        room_jid=room.jid,
        nick="Alice",
        recurrence="once",
        start_at=(now - timedelta(hours=1)).isoformat(),
        end_at=(now + timedelta(hours=1)).isoformat(),
        prompt="Congratulate {nick}",
    )
    stored, error = app.room_trigger_service.create(
        owner_jid="alice@example.com",
        owner_nick="Alice",
        room_jid=room.jid,
        trigger=trigger,
    )
    assert error == "" and stored is not None

    async def fake_handle_scheduled(*, jid, room, prompt, task_id, extra_instructions=""):
        assert "Alice" in prompt
        return "Happy birthday!"

    monkeypatch.setattr(app.runtime, "handle_scheduled", fake_handle_scheduled)
    app.room_presence.update(room.jid, jid="alice@example.com", nick="Alice", available=False)
    await app._handle_presence(
        PresenceEvent(
            jid="alice@example.com",
            available=True,
            room_jid=room.jid,
            nick="Alice",
            affiliation="member",
        )
    )
    assert fake.muc == [(room.jid, "Happy birthday!")]


async def test_scheduled_dm_online_delivers_immediately(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake

    async def fake_handle_scheduled(*, jid, room, prompt, task_id, **kwargs):
        return "online result"

    monkeypatch.setattr(app.runtime, "handle_scheduled", fake_handle_scheduled)
    task = TaskConfig(
        id="dm-online",
        prompt="remind me",
        jid="alice@example.com",
        notify_if_away=True,
    )
    app.presence.state.available["alice@example.com"] = True

    await app._run_scheduled_task(task)
    assert fake.sent == [("dm", "alice@example.com", "online result")]
    assert app.missed.pending_dm("alice@example.com") == []


async def test_scheduled_room_missed_stays_in_room(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    fake.register_room(room)

    async def fake_handle_scheduled(*, jid, room, prompt, task_id, **kwargs):
        return "room reminder result"

    monkeypatch.setattr(app.runtime, "handle_scheduled", fake_handle_scheduled)
    task = TaskConfig(
        id="room-reminder",
        prompt="room remind",
        room_jid=room.jid,
        notify_if_away=True,
        notify_jid="alice@example.com",
        notify_nick="Alice",
    )

    await app._run_scheduled_task(task)
    assert fake.sent == []
    assert fake.muc == [(room.jid, "room reminder result")]
    assert len(app.missed.pending_room(room.jid, jid="alice@example.com")) == 1

    await app._handle_presence(
        PresenceEvent(
            jid="alice@example.com",
            available=True,
            room_jid=room.jid,
            nick="Alice",
        )
    )
    assert fake.sent == []
    assert len(fake.muc) == 2
    assert fake.muc[1][0] == room.jid
    assert "Alice:" in fake.muc[1][1]
    assert "room reminder result" in fake.muc[1][1]
    assert app.missed.pending_room(room.jid, jid="alice@example.com") == []


async def test_scheduled_room_present_creator_not_queued(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    fake.register_room(room)
    app.room_presence.update(room.jid, jid="alice@example.com", nick="Alice", available=True)

    async def fake_handle_scheduled(*, jid, room, prompt, task_id, **kwargs):
        return "visible result"

    monkeypatch.setattr(app.runtime, "handle_scheduled", fake_handle_scheduled)
    task = TaskConfig(
        id="room-present",
        prompt="room remind",
        room_jid=room.jid,
        notify_if_away=True,
        notify_jid="alice@example.com",
        notify_nick="Alice",
    )
    await app._run_scheduled_task(task)
    assert fake.muc == [(room.jid, "visible result")]
    assert app.missed.pending_room(room.jid, jid="alice@example.com") == []


async def test_unknown_slash_does_not_send_chat_state(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    called = False

    async def fake_handle_dm(jid, text, *, message_id=None, attachment_urls=None):
        nonlocal called
        called = True
        return "should not happen"

    monkeypatch.setattr(app.runtime, "handle_dm", fake_handle_dm)

    await app._handle_dm(MessageEvent(sender_jid="alice@example.com", text="/me waves"))

    assert not called
    assert fake.sent == []
    assert fake.chat_states == []


async def test_pending_secret_allows_cancel_slash_in_dm(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    calls: list[tuple[str, str]] = []

    async def fake_handle_dm(jid, text, *, message_id=None, attachment_urls=None):
        calls.append((jid, text))
        return "Nextcloud setup cancelled."

    monkeypatch.setattr(app.runtime, "handle_dm", fake_handle_dm)
    monkeypatch.setattr(
        app.runtime,
        "has_pending_secret",
        lambda jid, *, room_jid=None: True,
    )
    await app._handle_dm(MessageEvent(sender_jid="alice@example.com", text="/cancel"))
    assert calls == [("alice@example.com", "/cancel")]
    assert fake.sent[-1] == ("dm", "alice@example.com", "Nextcloud setup cancelled.")


async def test_pending_secret_allows_cancel_slash_in_muc_pm(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    fake.register_room(room)
    calls: list[str] = []

    async def fake_handle_pm(room_arg, jid, text, **kwargs):
        calls.append(text)
        return "Nextcloud setup cancelled."

    monkeypatch.setattr(app.runtime, "handle_muc_pm", fake_handle_pm)
    monkeypatch.setattr(
        app.runtime,
        "has_pending_secret",
        lambda jid, *, room_jid=None: True,
    )
    event = MUCPrivateMessageEvent(
        room_jid=room.jid,
        sender_jid=f"{room.jid}/Alice",
        nick="Alice",
        text="/cancel",
        real_jid="alice@example.com",
        affiliation="member",
    )
    await app._handle_muc_pm(room, event)
    assert calls == ["/cancel"]
    assert fake.pm[-1] == (room.jid, "Alice", "Nextcloud setup cancelled.")


def test_url_fetch_skill_registration_from_config(tmp_path) -> None:
    config = make_config()
    config.skills.url_fetch = {"enabled": False}
    disabled = AgentApplication(config, data_dir=str(tmp_path / "disabled"))
    assert disabled.skills.get("url_fetch") is None

    config.skills.url_fetch = {"enabled": True, "max_chars": 777}
    enabled = AgentApplication(config, data_dir=str(tmp_path / "enabled"))
    registration = enabled.skills.get("url_fetch")
    assert registration is not None
    assert registration.skill.schema["properties"]["max_chars"]["maximum"] == 777


async def test_unauthorized_dm_never_reaches_runtime(tmp_path) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake

    await app._handle_dm(MessageEvent(sender_jid="mallory@evil.com", text="hi"))

    assert fake.sent == []
    assert fake.chat_states == []


async def test_muc_reply_sent_to_room(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")

    async def fake_handle_muc(
        room_arg,
        jid,
        text,
        *,
        mentioned,
        addressed=False,
        message_id=None,
        attachment_urls=None,
        anonymous=False,
        affiliation="",
        nick="",
        occupant_id="",
    ):
        return "room answer"

    monkeypatch.setattr(app.runtime, "handle_muc", fake_handle_muc)

    event = MUCMessageEvent(
        room_jid=room.jid,
        sender_jid="alice@example.com",
        nick="Alice",
        text="@Agent hi",
        mentioned=True,
    )
    await app._handle_muc(room, event)

    assert fake.muc == [("room@conference.example.com", "room answer")]


async def test_muc_invite_notifies_bot_admin(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    sent: list[tuple[str, str]] = []

    async def fake_deliver(jid, body):
        sent.append((jid, body))

    monkeypatch.setattr(app, "_deliver_proactive_dm", fake_deliver)
    from agent.xmpp.events import MUCInviteEvent

    await app._handle_muc_invite(
        MUCInviteEvent(
            room_jid="room@conference.example.com",
            inviter_jid="alice@example.com",
            reason="join us",
        )
    )
    assert sent
    assert sent[0][0] == "admin@example.com"
    assert "room@conference.example.com" in sent[0][1]
    assert "/join" in sent[0][1]


async def test_llm_error_is_presented_safely(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake

    async def fail(*args, **kwargs):
        raise LLMConnectionError(
            "Ollama request to http://microllama:11434/api/chat failed",
            provider="ollama",
            endpoint="http://microllama:11434/api/chat",
        )

    monkeypatch.setattr(app.runtime, "handle_dm", fail)
    await app._handle_dm(MessageEvent(sender_jid="alice@example.com", text="hi"))

    body = fake.sent[-1][2]
    assert body == (
        "The LLM provider is unreachable. Check the network and the configured base URL."
    )
    assert "microllama" not in body


async def test_room_presence_does_not_trigger_dm_proactivity(tmp_path) -> None:
    app = _app(tmp_path)

    class FakePresence:
        def __init__(self) -> None:
            self.calls: list[tuple[str, bool]] = []

        async def handle(self, jid: str, available: bool) -> list[str]:
            self.calls.append((jid, available))
            return []

    fake = FakePresence()
    app.presence = fake  # type: ignore[assignment]
    await app._handle_presence(
        PresenceEvent(
            jid="alice@example.com",
            available=True,
            room_jid="room@conference.example.com",
        )
    )
    assert fake.calls == []

    await app._handle_presence(PresenceEvent(jid="alice@example.com", available=True))
    assert fake.calls == [("alice@example.com", True)]


async def test_failed_proactive_dm_is_deferred(tmp_path) -> None:
    app = _app(tmp_path)

    class FailingTransport:
        async def send_message(self, *args, **kwargs):
            raise RuntimeError("offline")

    app.transport = FailingTransport()  # type: ignore[assignment]
    await app._deliver_proactive_dm("alice@example.com", "hello")
    tasks = list(app.deferred_queue.load().tasks.values())
    assert len(tasks) == 1
    assert tasks[0].target_jid == "alice@example.com"
    assert tasks[0].payload == "hello"


def test_startup_report_hides_secrets(tmp_path) -> None:
    config = make_config()
    config.llm.api_key = "super-secret-key"
    report = startup_report(config)
    assert "super-secret-key" not in report
    assert "c2s" in report


async def test_dm_reply_is_redacted(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake

    async def fake_handle_dm(jid, text, *, message_id=None, attachment_urls=None):
        return "the password is secret"

    monkeypatch.setattr(app.runtime, "handle_dm", fake_handle_dm)
    await app._handle_dm(MessageEvent(sender_jid="alice@example.com", text="hi"))
    assert fake.sent[-1] == ("dm", "alice@example.com", "the password is ***")


def test_subscription_policy_mapping(tmp_path) -> None:
    app = _app(tmp_path)
    assert app._subscription_decision("alice@example.com") is True
    assert app._subscription_decision("mallory@evil.com") is False

    app.config.security = app.config.security.model_copy(update={"subscription_policy": "ignore"})
    assert app._subscription_decision("alice@example.com") is None

    app.config.security = app.config.security.model_copy(
        update={"subscription_policy": "reject_all"}
    )
    assert app._subscription_decision("alice@example.com") is False


def test_wildcard_security_warning(tmp_path, caplog) -> None:
    from agent.config.models import SecurityConfig

    app = _app(tmp_path)
    app.config.security = SecurityConfig(
        allowed_jids=["alice@example.com"],
        allowed_domains=["*"],
        allow_wildcard=True,
        subscription_policy="approve_allowed",
        request_presence_subscription=True,
    )
    with caplog.at_level("WARNING"):
        app._warn_security_config()
    assert "Wildcard allowlist" in caplog.text
    assert "approve_allowed" in caplog.text
    assert "request_presence_subscription" in caplog.text


def test_http_upload_skill_registration_from_config(tmp_path) -> None:
    config = make_config()
    app = AgentApplication(config, data_dir=str(tmp_path / "enabled"))
    registration = app.skills.get("upload_text_file")
    assert registration is not None
    assert registration.enabled
    assert app.upload_service is not None

    config.skills.http_upload = {"enabled": False}
    disabled = AgentApplication(config, data_dir=str(tmp_path / "disabled"))
    assert disabled.skills.get("upload_text_file") is None


async def test_deliver_uploaded_file_uses_oob_and_respects_public_rooms(tmp_path) -> None:
    app = _app(tmp_path)
    fake = FakeTransport()
    app.transport = fake
    assert await app._deliver_uploaded_file(
        "alice@example.com", None, "", "https://files.example/a.txt", "a.txt"
    )
    assert fake.sent[-1][0] == "dm"
    assert fake.oob[-1]["oob_url"] == "https://files.example/a.txt"
    assert fake.oob[-1]["oob_desc"] == "a.txt"

    public = "room@conference.example.com"
    assert not await app._deliver_uploaded_file(
        "room@conference.example.com/Alice", public, "", "https://files.example/a.txt", "a.txt"
    )
    app.config.skills.http_upload = {"allow_public_rooms": True}
    assert await app._deliver_uploaded_file(
        "room@conference.example.com/Alice", public, "", "https://files.example/a.txt", "a.txt"
    )
    assert fake.muc[-1][0] == public
    assert fake.oob[-1]["oob_url"] == "https://files.example/a.txt"

    assert await app._deliver_uploaded_file(
        "room@conference.example.com/Alice",
        public,
        "Alice",
        "https://files.example/a.txt",
        "a.txt",
    )
    assert fake.pm[-1] == (public, "Alice", fake.pm[-1][2])
    assert fake.oob[-1]["oob_url"] == "https://files.example/a.txt"
