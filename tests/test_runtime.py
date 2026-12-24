"""End-to-end runtime flows: authorization, DM handling, commands, MUC."""

from __future__ import annotations

from agent.config.models import RoomConfig
from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.runtime.runtime import AgentRuntime
from agent.security.credentials import Redactor
from agent.skills.registry import SkillRegistry
from tests.conftest import FakeLLMClient, make_config


class FakeRouter:
    def __init__(self, client: FakeLLMClient) -> None:
        self.client = client

    async def chat(self, messages, **kwargs):
        return await self.client.chat(
            messages,
            tools=kwargs.get("tools"),
            model=kwargs.get("model"),
            max_tokens=kwargs.get("max_tokens"),
            temperature=kwargs.get("temperature"),
        )

    async def aclose(self) -> None:
        await self.client.aclose()


def _runtime(tmp_path, responses=None, **config_overrides):
    config = make_config(**config_overrides)
    client = FakeLLMClient(responses)
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    registry = SkillRegistry()
    runtime = AgentRuntime(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        registry,
        store,
        layout,
        redactor=Redactor(),
    )
    return runtime, client, layout, store


async def test_unauthorized_dm_ignored(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    reply = await runtime.handle_dm("mallory@evil.com", "hello")
    assert reply is None
    assert client.calls == []


async def test_authorized_dm_answered(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    client.queue_text("Hello Alice!")
    reply = await runtime.handle_dm("alice@example.com", "hi")
    assert reply == "Hello Alice!"
    # System prompt + user message were sent.
    assert client.calls[0][0].role == "system"
    assert client.calls[0][-1].content == "hi"


async def test_dm_history_persisted(tmp_path) -> None:
    runtime, client, layout, store = _runtime(tmp_path)
    client.queue_text("first reply")
    await runtime.handle_dm("alice@example.com", "first message")

    reloaded, skipped = store.load_lenient(layout.scope_for_user("alice@example.com"))
    assert skipped == 0
    assert [e.content for e in reloaded] == ["first message", "first reply"]


async def test_persona_max_tokens_caps_runtime_call(tmp_path) -> None:
    from agent.config.models import PersonaConfig
    from agent.personas.manager import PersonaManager

    runtime, client, layout, _ = _runtime(tmp_path)
    manager = PersonaManager(layout, PersonaConfig(default_persona="general"), global_dirs=[])
    manager.create_user_persona("alice@example.com", "capped", max_tokens_per_message=2048)
    manager.set_active_persona("alice@example.com", "capped")
    runtime.personas = manager

    client.queue_text("response")
    assert await runtime.handle_dm("alice@example.com", "hi") == "response"
    assert client.max_tokens_calls[-1] == 2048

    runtime.config.llm.max_tokens = 1000
    client.queue_text("second")
    await runtime.handle_dm("alice@example.com", "hi again")
    assert client.max_tokens_calls[-1] == 1000


async def test_raw_command_redacts_and_never_reaches_llm(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    runtime.config.security.allow_raw_xml = True
    runtime.redactor.register("super-secret")
    seen: list[tuple[str, str | None, str]] = []

    def provider(jid: str, room_jid: str | None, pm_nick: str) -> str:
        seen.append((jid, room_jid, pm_nick))
        return f"<message><body>{jid} super-secret</body></message>"

    runtime.raw_snapshot_provider = provider
    reply = await runtime.handle_dm("admin@example.com", "/raw")
    assert reply is not None
    assert "admin@example.com" in reply
    assert "super-secret" not in reply
    assert "***" in reply
    assert seen == [("admin@example.com", None, "")]
    assert client.calls == []
    assert runtime._session(runtime.dm_scope("admin@example.com"), budget=1000).events == []  # noqa: SLF001


async def test_command_bypasses_llm(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    reply = await runtime.handle_dm("alice@example.com", "/ping")
    assert reply == "pong"
    assert client.calls == []  # command never reached the model


async def test_unknown_slash_dm_is_ignored(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    assert await runtime.handle_dm("alice@example.com", "/me waves") is None
    assert await runtime.handle_dm("alice@example.com", "/nope") is None
    assert client.calls == []


async def test_forget_clears_memory(tmp_path) -> None:
    runtime, client, layout, _ = _runtime(tmp_path)
    # Store something, then forget it.
    await runtime.handle_dm("alice@example.com", "/help")
    key = f"users/{layout.user_dir('alice@example.com').name}/memory.md"
    runtime.memory.write(key, "- remembered fact")
    assert runtime.memory.read(key) == "- remembered fact"

    client.queue_text("x")
    reply = await runtime.handle_dm("alice@example.com", "/forget")
    assert reply is not None
    assert runtime.memory.read(key) == ""


async def test_me_slash_in_muc_is_ignored(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(jid="room@conference.example.com", nick="Agent", activation="all")
    reply = await runtime.handle_muc(
        room, "alice@example.com", "/me waves", mentioned=True, affiliation="member"
    )
    assert reply is None
    assert client.calls == []


async def test_muc_mention_mode_ignores_unmentioned(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(jid="room@conference.example.com", nick="Agent", activation="mention")
    reply = await runtime.handle_muc(room, "alice@example.com", "just chatting", mentioned=False)
    assert reply is None
    assert client.calls == []


async def test_muc_address_mode_requires_leading_address(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(jid="room@conference.example.com", nick="Agent", activation="address")

    # A bare mention inside the sentence is not enough in address mode.
    reply = await runtime.handle_muc(
        room,
        "alice@example.com",
        "hello Agent",
        mentioned=True,
        addressed=False,
        affiliation="member",
    )
    assert reply is None
    assert client.calls == []
    session = runtime._session(runtime.room_scope(room.jid), budget=1000)  # noqa: SLF001
    assert session.build_context()[-1].content == "[alice@example.com] hello Agent"

    # @nick is a mention, not an address.
    assert (
        await runtime.handle_muc(
            room,
            "alice@example.com",
            "@Agent hi",
            mentioned=True,
            addressed=False,
            affiliation="member",
        )
        is None
    )

    client.queue_text("addressed reply")
    reply = await runtime.handle_muc(
        room,
        "alice@example.com",
        "Agent: hi",
        mentioned=True,
        addressed=True,
        affiliation="member",
    )
    assert reply == "addressed reply"


async def test_muc_ignore_mode_records_context_but_does_not_reply(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(jid="room@conference.example.com", nick="Agent", activation="ignore")

    reply = await runtime.handle_muc(
        room,
        "alice@example.com",
        "hello room",
        mentioned=True,
        addressed=True,
        affiliation="member",
    )
    assert reply is None
    assert client.calls == []
    session = runtime._session(runtime.room_scope(room.jid), budget=1000)  # noqa: SLF001
    assert session.build_context()[-1].content == "[alice@example.com] hello room"

    # Slash commands still work in ignore mode, so the mode can be changed.
    reply = await runtime.handle_muc(
        room,
        "alice@example.com",
        "/ping",
        mentioned=False,
        affiliation="member",
    )
    assert reply == "pong"
    assert client.calls == []


async def test_muc_mention_mode_answers_when_mentioned(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    client.queue_text("Sure, here is the info.")
    room = RoomConfig(jid="room@conference.example.com", nick="Agent", activation="mention")
    reply = await runtime.handle_muc(
        room, "alice@example.com", "@Agent help", mentioned=True, affiliation="member"
    )
    assert reply == "Sure, here is the info."


async def test_muc_all_mode_answers_everything(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    client.queue_text("ack")
    room = RoomConfig(jid="room@conference.example.com", nick="Agent", activation="all")
    reply = await runtime.handle_muc(
        room, "alice@example.com", "random message", mentioned=False, affiliation="member"
    )
    assert reply == "ack"


async def test_muc_restricted_room_ignores_outsider(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(
        jid="room@conference.example.com",
        nick="Agent",
        activation="all",
        restrict_to_allowed_jids=True,
    )
    reply = await runtime.handle_muc(room, "mallory@evil.com", "do something", mentioned=True)
    assert reply is None
    assert client.calls == []


async def test_muc_public_room_answers_anonymous_occupant(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    client.queue_text("hello room")
    room = RoomConfig(jid="room@conference.example.com", nick="Agent", activation="all")
    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Bob",
        "hi everyone",
        mentioned=False,
        anonymous=True,
        affiliation="member",
    )
    assert reply == "hello room"


async def test_muc_guest_denied_by_default(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(jid="room@conference.example.com", nick="Agent", activation="all")

    reply = await runtime.handle_muc(
        room, "alice@example.com", "hi", mentioned=True, affiliation="none"
    )
    assert reply is None
    assert client.calls == []

    client.queue_text("member reply")
    reply = await runtime.handle_muc(
        room, "alice@example.com", "hi", mentioned=True, affiliation="member"
    )
    assert reply == "member reply"


async def test_muc_room_allowlist_enforced(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(
        jid="room@conference.example.com",
        nick="Agent",
        activation="all",
        allowed_jids=["bob@example.com"],
    )
    # Alice is globally authorized but excluded from this room.
    assert await runtime.handle_muc(room, "alice@example.com", "hi", mentioned=True) is None
    client.queue_text("bob reply")
    assert await runtime.handle_muc(room, "bob@example.com", "hi", mentioned=True) == "bob reply"


async def test_llm_error_does_not_crash(tmp_path) -> None:
    from agent.errors import LLMError

    runtime, client, _, _ = _runtime(tmp_path)

    async def boom(*args, **kwargs):
        raise LLMError("provider down")

    client.chat = boom  # type: ignore[assignment]
    reply = await runtime.handle_dm("alice@example.com", "hi")
    assert reply is not None
    assert "error" in reply.lower()


async def test_join_command_uses_room_controller(tmp_path) -> None:
    from agent.config.models import RoomConfig as _RoomConfig

    class Controller:
        def __init__(self) -> None:
            self.joined: list[_RoomConfig] = []
            self.left: list[str] = []

        async def join_room(self, room: _RoomConfig) -> None:
            self.joined.append(room)

        async def leave_room(self, room_jid: str) -> None:
            self.left.append(room_jid)

        def list_rooms(self) -> list[_RoomConfig]:
            return list(self.joined)

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    controller = Controller()
    runtime = AgentRuntime(
        config,
        FakeRouter(FakeLLMClient()),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        redactor=Redactor(),
        rooms=controller,  # type: ignore[arg-type]
    )
    # admin@example.com is a dev_command_jid in make_config().
    reply = await runtime.handle_dm("admin@example.com", "/join room@conference.example.com")
    assert reply is not None
    assert len(controller.joined) == 1
    assert controller.joined[0].jid == "room@conference.example.com"

    reply = await runtime.handle_dm("admin@example.com", "/leave room@conference.example.com")
    assert reply is not None
    assert controller.left == ["room@conference.example.com"]


async def test_join_command_denied_for_non_admin(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    reply = await runtime.handle_dm("alice@example.com", "/join room@conference.example.com")
    assert reply is not None
    assert "administrators only" in reply


async def test_room_owner_can_change_mode(tmp_path) -> None:
    class Controller:
        def __init__(self) -> None:
            self.modes: list[tuple[str, str]] = []

        async def join_room(self, room):  # pragma: no cover
            pass

        async def leave_room(self, room_jid):  # pragma: no cover
            pass

        def update_room_settings(self, room_jid: str, updates: dict[str, str]) -> bool:
            mode = updates.get("activation")
            if mode is not None:
                self.modes.append((room_jid, mode))
            return True

        def list_rooms(self):
            return []

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    controller = Controller()
    runtime = AgentRuntime(
        config,
        FakeRouter(FakeLLMClient()),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        redactor=Redactor(),
        rooms=controller,  # type: ignore[arg-type]
    )
    room = RoomConfig(jid="room@conference.example.com", nick="Bot", activation="mention")
    # Owner: command runs even without a mention.
    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Alice",
        "/mode all",
        mentioned=False,
        anonymous=True,
        affiliation="owner",
    )
    assert reply is not None and controller.modes == [("room@conference.example.com", "all")]

    # Member: denied, no mode change.
    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Bob",
        "/mode all",
        mentioned=False,
        anonymous=True,
        affiliation="member",
    )
    assert reply is None or "permission" in reply.lower()
    assert len(controller.modes) == 1


async def test_persona_command_works_in_room(tmp_path) -> None:

    from agent.config.models import PersonaConfig
    from agent.personas.manager import PersonaManager

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    personas_dir = tmp_path / "personas"
    for name in ("general-assistant", "coder"):
        d = personas_dir / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "persona.toml").write_text(
            f'[persona]\nid = "{name}"\nname = "{name}"\n', encoding="utf-8"
        )
    manager = PersonaManager(
        layout,
        PersonaConfig(default_persona="general-assistant"),
        global_dirs=[personas_dir],
    )
    runtime = AgentRuntime(
        config,
        FakeRouter(FakeLLMClient()),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        redactor=Redactor(),
        personas=manager,
    )
    room = RoomConfig(jid="room@conference.example.com", nick="Bot", activation="mention")

    # An ordinary occupant (member) can use /persona from the room.
    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Bob",
        "/persona list",
        mentioned=False,
        anonymous=True,
        affiliation="member",
    )
    assert reply is not None
    assert "general-assistant" in reply

    # Switching the shared room persona is owner-only by default.
    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Bob",
        "/persona coder",
        mentioned=False,
        anonymous=True,
        affiliation="member",
    )
    assert reply is not None and "permission" in reply.lower()
    assert manager.active_room_persona(room.jid) == "general-assistant"

    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Alice",
        "/persona coder",
        mentioned=False,
        anonymous=True,
        affiliation="owner",
    )
    assert reply is not None
    assert manager.active_room_persona(room.jid) == "coder"
    # The user's own (DM) persona is unaffected.
    assert manager.active_persona("bob@example.com") == "general-assistant"


async def test_scheduled_dm_runs_the_loop(tmp_path) -> None:
    runtime, client, layout, store = _runtime(tmp_path)
    client.queue_text("Morning news")

    reply = await runtime.handle_scheduled(
        jid="alice@example.com",
        room=None,
        prompt="Summarise the news",
        task_id="morning",
    )
    assert reply == "Morning news"

    events, _ = store.load_lenient(layout.scope_for_user("alice@example.com"))
    assert events[0].sender == "scheduler"
    assert events[0].content == "Summarise the news"
    assert events[-1].content == "Morning news"


async def test_scheduled_room_runs_the_loop(tmp_path) -> None:
    runtime, client, layout, store = _runtime(tmp_path)
    room = RoomConfig(jid="room@conference.example.com", nick="Bot", activation="mention")
    client.queue_text("Room report")

    reply = await runtime.handle_scheduled(
        jid=None,
        room=room,
        prompt="Report status",
        task_id="room-report",
    )
    assert reply == "Room report"

    events, _ = store.load_lenient(layout.scope_for_room(room.jid))
    assert events[0].sender == "scheduler"
    assert events[-1].content == "Room report"


async def test_tool_transcript_is_persisted(tmp_path) -> None:
    runtime, client, layout, store = _runtime(tmp_path)
    client.queue_tool("missing_skill", {"x": 1})
    client.queue_text("done")

    await runtime.handle_dm("alice@example.com", "use a tool")

    events, skipped = store.load_lenient(layout.scope_for_user("alice@example.com"))
    assert skipped == 0
    types = [event.type for event in events]
    assert "assistant_tool_calls" in types
    assert "tool_result" in types
    call = next(event for event in events if event.type == "assistant_tool_calls")
    result = next(event for event in events if event.type == "tool_result")
    assert call.tool_calls == [{"id": "call_1", "name": "missing_skill", "arguments": {"x": 1}}]
    assert result.tool_call_id == "call_1"
    assert events[-1].content == "done"


async def test_room_context_keeps_the_sender(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(jid="room@conference.example.com", nick="Bot", activation="mention")
    await runtime.handle_muc(
        room, "alice@example.com", "just chatting", mentioned=False, affiliation="member"
    )

    session = runtime._session(  # noqa: SLF001 - test introspection
        runtime.room_scope(room.jid), budget=1000
    )
    assert session.build_context()[-1].content == "[alice@example.com] just chatting"


async def test_room_subject_and_invite_dispatch_to_controller(tmp_path) -> None:
    class Controller:
        def __init__(self) -> None:
            self.subjects: list[tuple[str, str]] = []
            self.invites: list[tuple[str, str, str]] = []

        async def join_room(self, room):  # pragma: no cover
            pass

        async def leave_room(self, room_jid):  # pragma: no cover
            pass

        async def set_room_subject(self, room_jid: str, subject: str) -> None:
            self.subjects.append((room_jid, subject))

        async def invite_to_room(self, room_jid: str, jid: str, reason: str = "") -> None:
            self.invites.append((room_jid, jid, reason))

        def update_room_settings(self, room_jid, updates):  # pragma: no cover
            return True

        def list_rooms(self):
            return []

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    controller = Controller()
    runtime = AgentRuntime(
        config,
        FakeRouter(FakeLLMClient()),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        redactor=Redactor(),
        rooms=controller,  # type: ignore[arg-type]
    )
    room = RoomConfig(jid="room@conference.example.com", nick="Bot", activation="mention")
    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Alice",
        "/subject New topic",
        mentioned=False,
        anonymous=True,
        affiliation="owner",
    )
    assert reply is not None
    assert controller.subjects == [(room.jid, "New topic")]

    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Alice",
        "/invite bob@example.com welcome",
        mentioned=False,
        anonymous=True,
        affiliation="owner",
    )
    assert reply is not None
    assert controller.invites == [(room.jid, "bob@example.com", "welcome")]


async def test_denied_muc_command_never_reaches_the_llm(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    room = RoomConfig(jid="room@conference.example.com", nick="Bot", activation="all")

    reply = await runtime.handle_muc(
        room,
        "alice@example.com",
        "/debug",
        mentioned=True,
        affiliation="member",
    )
    assert reply is not None and "administrators" in reply.lower()
    assert client.calls == []


def test_persona_create_always_allowed_skill() -> None:
    from agent.runtime.runtime import AgentRuntime

    # An empty persona skill list must not hide persona_create.
    assert "persona_create" in AgentRuntime._ALWAYS_ALLOWED_SKILLS


async def test_persona_create_offered_even_with_restricted_persona(tmp_path) -> None:
    from agent.personas.manager import PersonaManager

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    personas_dir = tmp_path / "personas"
    d = personas_dir / "picky"
    d.mkdir(parents=True, exist_ok=True)
    (d / "persona.toml").write_text(
        '[persona]\nid = "picky"\nname = "picky"\n'
        '[persona.defaults]\ntier = "standard"\nskills = ["web_search"]\n',
        encoding="utf-8",
    )
    manager = PersonaManager(
        layout,
        __import__("agent.config.models", fromlist=["PersonaConfig"]).PersonaConfig(
            default_persona="picky"
        ),
        global_dirs=[personas_dir],
    )
    runtime = AgentRuntime(
        config,
        FakeRouter(FakeLLMClient()),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        redactor=Redactor(),
        personas=manager,
    )
    allowed = runtime._allowed_skills(None, {"web_search"})  # noqa: SLF001
    assert allowed is not None and "persona_create" in allowed


async def test_room_owner_ignores_nick_via_command(tmp_path) -> None:
    from agent.security.ignore_store import IgnoreStore

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    ignore = IgnoreStore(tmp_path / "ignored.json")
    runtime = AgentRuntime(
        config,
        FakeRouter(FakeLLMClient()),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        redactor=Redactor(),
        ignore_store=ignore,
    )
    room = RoomConfig(jid="room@conference.example.com", nick="Bot", activation="all")

    # Owner bans a nick in this room.
    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Owner",
        "/ignore nick:Flooder",
        mentioned=False,
        affiliation="owner",
        nick="Owner",
    )
    assert reply is not None and ignore.room_nicks(room.jid) == ["flooder"]

    # The banned nick is now silent in this room.
    assert (
        await runtime.handle_muc(
            room,
            "room@conference.example.com/Flooder",
            "hello",
            mentioned=True,
            affiliation="member",
            nick="Flooder",
        )
        is None
    )

    # A different nick still gets a reply.
    client = FakeLLMClient()
    client.queue_text("hi there")
    runtime.router = FakeRouter(client)  # type: ignore[assignment]
    reply = await runtime.handle_muc(
        room,
        "room@conference.example.com/Alice",
        "hello",
        mentioned=True,
        affiliation="member",
        nick="Alice",
    )
    assert reply == "hi there"


def test_schedule_task_hidden_without_room_permission(tmp_path) -> None:
    from agent.security.room_permissions import RoomAction

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    runtime = AgentRuntime(
        config,
        FakeRouter(FakeLLMClient()),  # type: ignore[arg-type]
        SkillRegistry(),
        FilesystemSessionStore(layout.memory_dir),
        layout,
        redactor=Redactor(),
    )
    room = RoomConfig(jid="room@conference.example.com")
    assert "schedule_task" not in runtime._allowed_skills(  # noqa: SLF001
        room, {"schedule_task"}
    )
    allowed = runtime._allowed_skills(  # noqa: SLF001
        room,
        {"schedule_task"},
        room_actions=frozenset({RoomAction.SCHEDULE_TASKS}),
    )
    assert allowed == {"schedule_task"}


async def test_dm_pending_ttrss_secret_bypasses_llm_and_history(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)

    class TtrssStub:
        def user_scope(self, jid: str) -> str:
            return f"user:{jid}"

        async def handle_secret(self, scope: str, text: str) -> str | None:
            return "TTRSS connected." if text == "secret" else None

    runtime.ttrss_service = TtrssStub()
    reply = await runtime.handle_dm("alice@example.com", "secret")
    assert reply == "TTRSS connected."
    assert client.calls == []
    session = runtime._session(runtime.dm_scope("alice@example.com"), budget=1000)  # noqa: SLF001
    assert session.events == []


async def test_runtime_actor_keys_and_pm_dev_detection(tmp_path) -> None:
    runtime, client, _, _ = _runtime(tmp_path)
    assert runtime._actor_key(jid="alice@example.com") == "jid:alice@example.com"  # noqa: SLF001
    assert (
        runtime._actor_key(  # noqa: SLF001
            jid="room@conference.example.com/Alice",
            room_jid="room@conference.example.com",
            real_jid="alice@example.com",
        )
        == "jid:alice@example.com"
    )
    assert (
        runtime._actor_key(  # noqa: SLF001
            jid="room@conference.example.com/Alice",
            room_jid="room@conference.example.com",
            anonymous=True,
            occupant_id="occ-1",
        )
        == "occ:occ-1"
    )
    assert (
        runtime._actor_key(  # noqa: SLF001
            jid="room@conference.example.com/Alice",
            room_jid="room@conference.example.com",
            anonymous=True,
        )
        == ""
    )
    assert (
        runtime._actor_key(  # noqa: SLF001
            jid="room@conference.example.com/Alice",
            room_jid="room@conference.example.com",
            anonymous=True,
        )
        == ""
    )  # nick-only fallback is intentionally unstable

    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    reply = await runtime.handle_muc_pm(
        room,
        f"{room.jid}/Admin",
        "/debug",
        real_jid="admin@example.com",
        nick="Admin",
        affiliation="member",
    )
    assert reply is not None and "Test Agent" in reply
    assert client.calls == []


async def test_skill_context_upload_delivery_callback(tmp_path) -> None:
    runtime, _, _, _ = _runtime(tmp_path)
    calls: list[tuple[str, str | None, str, str, str]] = []

    async def provider(jid: str, room_jid: str | None, nick: str, url: str, filename: str) -> bool:
        calls.append((jid, room_jid, nick, url, filename))
        return True

    runtime.file_delivery_provider = provider
    context = runtime._skill_context(  # noqa: SLF001
        "room@conference.example.com/Alice",
        "rooms/room@conference.example.com/pm/occ_1",
        room_jid="room@conference.example.com",
        pm_identity="occ_1",
        pm_nick="Alice",
    )
    assert context.deliver_file is not None
    assert await context.deliver_file("https://files.example/a.txt", "a.txt")
    assert calls == [
        (
            "room@conference.example.com/Alice",
            "room@conference.example.com",
            "Alice",
            "https://files.example/a.txt",
            "a.txt",
        )
    ]
