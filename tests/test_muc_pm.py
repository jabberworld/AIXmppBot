"""Private MUC conversations: isolation, context and identity."""

from __future__ import annotations

from pathlib import Path

from agent.config.models import RoomConfig
from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.runtime.room_presence import RoomPresenceStore
from agent.runtime.runtime import AgentRuntime
from agent.security.credentials import Redactor
from agent.skills.base import SkillContext
from agent.skills.memory import MemoryRecallSkill, MemoryStoreSkill
from agent.skills.registry import SkillRegistry
from tests.conftest import FakeLLMClient, make_config

ROOM = "room@conference.example.com"


class FakeRouter:
    def __init__(self, client: FakeLLMClient) -> None:
        self.client = client

    async def chat(self, messages, **kwargs):
        return await self.client.chat(messages, tools=kwargs.get("tools"))

    async def aclose(self) -> None:
        await self.client.aclose()


def _runtime(tmp_path: Path):
    config = make_config()
    client = FakeLLMClient()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    runtime = AgentRuntime(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        redactor=Redactor(),
    )
    runtime.room_presence_store = RoomPresenceStore(tmp_path / "room_presence.json")
    return runtime, client, layout


async def test_pm_dialogue_isolated_from_public_session(tmp_path: Path) -> None:
    runtime, client, _ = _runtime(tmp_path)
    room = RoomConfig(jid=ROOM, nick="Agent", activation="all")
    client.queue_text("public answer")
    await runtime.handle_muc(
        room, "alice@example.com", "public hello", mentioned=True, affiliation="member"
    )
    client.queue_text("pm answer")
    reply = await runtime.handle_muc_pm(
        room,
        f"{ROOM}/Alice",
        "private secret",
        real_jid="alice@example.com",
        nick="Alice",
        affiliation="member",
    )
    assert reply == "pm answer"

    public = runtime._session(runtime.room_scope(ROOM), budget=1000)  # noqa: SLF001
    pm = runtime._session(  # noqa: SLF001
        runtime.layout.scope_for_room_pm(ROOM, "jid_alice@example.com"), budget=1000
    )
    public_text = "\n".join(event.content or "" for event in public.events)
    pm_text = "\n".join(event.content or "" for event in pm.events)
    assert "public hello" in public_text
    assert "private secret" not in public_text
    assert "private secret" in pm_text
    assert "public hello" not in pm_text


async def test_pm_sees_public_history_and_memory_not_vice_versa(tmp_path: Path) -> None:
    runtime, _, _ = _runtime(tmp_path)
    room = RoomConfig(jid=ROOM, nick="Agent", activation="all")
    runtime.memory.add_entry(f"rooms/{runtime.layout.room_dir(ROOM).name}/memory.md", "public fact")
    runtime.memory.add_entry(
        f"rooms/{runtime.layout.room_dir(ROOM).name}/pm/jid_alice@example.com/memory.md",
        "private fact",
    )
    assert "public fact" in runtime._long_term_memory(  # noqa: SLF001
        "alice@example.com", room, "jid_alice@example.com"
    )
    assert "private fact" not in runtime._long_term_memory(  # noqa: SLF001
        "alice@example.com", room
    )


async def test_pm_occupant_id_survives_nick_change(tmp_path: Path) -> None:
    runtime, client, _ = _runtime(tmp_path)
    room = RoomConfig(jid=ROOM, nick="Agent", activation="all")
    client.queue_text("first")
    await runtime.handle_muc_pm(
        room,
        f"{ROOM}/Alice",
        "hello",
        nick="Alice",
        occupant_id="stable-id",
        affiliation="member",
    )
    client.queue_text("second")
    await runtime.handle_muc_pm(
        room,
        f"{ROOM}/Alice2",
        "hello again",
        nick="Alice2",
        occupant_id="stable-id",
        affiliation="member",
    )
    events = runtime._session(  # noqa: SLF001
        runtime.layout.scope_for_room_pm(ROOM, "occ_stable-id"), budget=1000
    ).events
    assert len([event for event in events if event.role == "user"]) == 2


async def test_pm_guest_denied(tmp_path: Path) -> None:
    runtime, client, _ = _runtime(tmp_path)
    room = RoomConfig(jid=ROOM, nick="Agent", activation="all")
    reply = await runtime.handle_muc_pm(
        room,
        f"{ROOM}/Guest",
        "hi",
        nick="Guest",
        affiliation="none",
        anonymous=True,
    )
    assert reply is None
    assert client.calls == []


async def test_pm_memory_store_and_recall_are_private(tmp_path: Path) -> None:
    runtime, _, _ = _runtime(tmp_path)
    runtime.memory.add_entry(f"rooms/{runtime.layout.room_dir(ROOM).name}/memory.md", "public fact")
    context = SkillContext(
        jid=f"{ROOM}/Alice",
        room_jid=ROOM,
        pm_identity="occ_alice",
    )
    stored = await MemoryStoreSkill(runtime.memory).execute({"content": "private fact"}, context)
    assert stored.ok

    pm_key = f"rooms/{runtime.layout.room_dir(ROOM).name}/pm/occ_alice/memory.md"
    public_key = f"rooms/{runtime.layout.room_dir(ROOM).name}/memory.md"
    assert "private fact" in runtime.memory.export_markdown(pm_key)
    assert "private fact" not in runtime.memory.export_markdown(public_key)

    recalled = await MemoryRecallSkill(runtime.memory).execute({}, context)
    assert "private fact" in recalled.content
    assert "public fact" in recalled.content
