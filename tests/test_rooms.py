"""Admin-only room management: /join, /leave, /rooms and persistence."""

from __future__ import annotations

from pathlib import Path

from agent.config.models import RoomConfig
from agent.i18n import Translator
from agent.llm.tokenizer import TokenEstimator
from agent.memory.store import DataLayout, FilesystemSessionStore
from agent.runtime.commands import CommandContext, CommandHandler
from agent.runtime.rooms import RoomStore
from agent.runtime.sessions import Session
from tests.conftest import make_config


class FakeRoomController:
    def __init__(self) -> None:
        self._rooms: dict[str, RoomConfig] = {}
        self.joined: list[RoomConfig] = []
        self.left: list[str] = []
        self.modes: list[tuple[str, str]] = []
        self.settings: list[tuple[str, dict[str, str]]] = []
        self.subjects: list[tuple[str, str]] = []
        self.invites: list[tuple[str, str, str]] = []

    async def join_room(self, room: RoomConfig) -> None:
        self.joined.append(room)
        self._rooms[room.jid.lower()] = room

    async def leave_room(self, room_jid: str) -> None:
        self.left.append(room_jid)
        self._rooms.pop(room_jid.lower(), None)

    async def set_room_subject(self, room_jid: str, subject: str) -> None:
        self.subjects.append((room_jid, subject))

    async def invite_to_room(self, room_jid: str, jid: str, reason: str = "") -> None:
        self.invites.append((room_jid, jid, reason))

    def update_room_settings(self, room_jid: str, updates: dict[str, str]) -> bool:
        room = self._rooms.get(room_jid.lower())
        if room is None:
            return False
        self.settings.append((room_jid, dict(updates)))
        if "activation" in updates:
            self.modes.append((room_jid, updates["activation"]))
        self._rooms[room_jid.lower()] = room.model_copy(update=updates)
        return True

    def list_rooms(self) -> list[RoomConfig]:
        return list(self._rooms.values())


def _setup(tmp_path: Path, *, is_dev: bool):
    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    session = Session.load(
        layout.scope_for_user("alice@example.com"),
        store,
        TokenEstimator("test"),
        budget=1000,
    )
    controller = FakeRoomController()
    context = CommandContext(
        session=session,
        config=config,
        jid="admin@example.com",
        is_dev=is_dev,
        translator=Translator("en"),
        rooms=controller,
    )
    return CommandHandler(config, translator=Translator("en")), context, controller


def test_join_is_admin_only(tmp_path: Path) -> None:
    handler, context, _ = _setup(tmp_path, is_dev=False)
    result = handler.dispatch("/join room@conference.example.com", context)
    assert result is not None
    assert "administrators only" in result.reply
    assert result.join_room is None


def test_join_parses_room_and_nick(tmp_path: Path) -> None:
    handler, context, _ = _setup(tmp_path, is_dev=True)
    result = handler.dispatch("/join room@conference.example.com MyBot", context)
    assert result is not None
    assert result.join_room is not None
    assert result.join_room.jid == "room@conference.example.com"
    assert result.join_room.nick == "MyBot"
    assert result.join_room.activation == "address"


def test_join_activation_argument(tmp_path: Path) -> None:
    handler, context, _ = _setup(tmp_path, is_dev=True)
    result = handler.dispatch("/join room@conference.example.com MyBot all", context)
    assert result is not None
    assert result.join_room is not None
    assert result.join_room.activation == "all"


def test_join_rejects_unknown_activation(tmp_path: Path) -> None:
    handler, context, _ = _setup(tmp_path, is_dev=True)
    result = handler.dispatch("/join room@conference.example.com MyBot sometimes", context)
    assert result is not None
    assert result.join_room is None
    assert "Unknown mode" in result.reply


def test_join_requires_argument(tmp_path: Path) -> None:
    handler, context, _ = _setup(tmp_path, is_dev=True)
    result = handler.dispatch("/join", context)
    assert result is not None
    assert "Usage" in result.reply


def test_join_rejects_non_jid(tmp_path: Path) -> None:
    handler, context, _ = _setup(tmp_path, is_dev=True)
    result = handler.dispatch("/join not-a-jid", context)
    assert result is not None
    assert result.join_room is None


def test_leave_requires_argument_or_current_room(tmp_path: Path) -> None:
    handler, context, _ = _setup(tmp_path, is_dev=True)
    result = handler.dispatch("/leave", context)
    assert result is not None
    assert "Usage" in result.reply


def test_rooms_lists_active(tmp_path: Path) -> None:
    handler, context, controller = _setup(tmp_path, is_dev=True)
    controller._rooms["room@conference.example.com"] = RoomConfig(  # noqa: SLF001
        jid="room@conference.example.com", nick="Bot"
    )
    result = handler.dispatch("/rooms", context)
    assert result is not None
    assert "room@conference.example.com" in result.reply


def test_rooms_admin_only(tmp_path: Path) -> None:
    handler, context, _ = _setup(tmp_path, is_dev=False)
    result = handler.dispatch("/rooms", context)
    assert result is not None
    assert "administrators only" in result.reply


# -- /mode (room owner only) -------------------------------------------------


class RecordingPersonas:
    """Minimal room-aware persona backend for command permission tests."""

    def __init__(self) -> None:
        self.created: list[tuple[str, str]] = []
        self.selected: list[str] = []
        self.deleted: list[str] = []
        self.listed = 0

    def list(self, jid: str) -> list[str]:
        self.listed += 1
        return ["default"]

    def describe(self, jid: str, name: str) -> tuple[str, str]:
        return name, ""

    def active(self, jid: str) -> str:
        return "default"

    def select(self, jid: str, name: str) -> None:
        self.selected.append(name)

    def reset(self, jid: str) -> None:
        self.selected.append("reset")

    def create(self, jid: str, name: str, description: str = "") -> None:
        self.created.append((jid, name))

    def delete(self, jid: str, name: str) -> None:
        self.deleted.append(name)


def _room_context(
    tmp_path: Path,
    *,
    affiliation: str,
    activation: str = "address",
    is_dev: bool = False,
    permissions: dict[str, list[str]] | None = None,
    personas: RecordingPersonas | None = None,
):
    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    session = Session.load(
        layout.scope_for_user("alice@example.com"),
        store,
        TokenEstimator("test"),
        budget=1000,
    )
    controller = FakeRoomController()
    room = RoomConfig(
        jid="room@conference.example.com",
        nick="Bot",
        activation=activation,
        permissions=permissions or {},
    )
    controller._rooms[room.jid.lower()] = room  # noqa: SLF001
    context = CommandContext(
        session=session,
        config=config,
        jid="room@conference.example.com/Alice",
        is_dev=is_dev,
        translator=Translator("en"),
        rooms=controller,
        current_room=room,
        affiliation=affiliation,
        personas=personas,
    )
    return CommandHandler(config, translator=Translator("en")), context, controller


def test_mode_owner_can_set(tmp_path: Path) -> None:
    handler, context, controller = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/mode all", context)
    assert result is not None
    assert result.set_room_settings == (
        "room@conference.example.com",
        {"activation": "all"},
    )
    assert "set to 'all'" in result.reply


def test_mode_non_owner_denied(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="member")
    result = handler.dispatch("/mode all", context)
    assert result is not None
    assert result.set_room_settings is None
    assert "permission" in result.reply.lower()


def test_mode_anonymous_owner_denied_without_affiliation(tmp_path: Path) -> None:
    # Anonymous senders still expose affiliation; empty means we cannot verify.
    handler, context, _ = _room_context(tmp_path, affiliation="")
    result = handler.dispatch("/mode all", context)
    assert result is not None
    assert result.set_room_settings is None


def test_mode_reports_current_without_args(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner", activation="all")
    result = handler.dispatch("/mode", context)
    assert result is not None
    assert "all" in result.reply


def test_mode_invalid_value(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/mode sometimes", context)
    assert result is not None
    assert result.set_room_settings is None
    assert "Unknown mode" in result.reply


def test_mode_requires_room_context(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    context.current_room = None
    result = handler.dispatch("/mode all", context)
    assert result is not None
    assert "inside a room" in result.reply


def test_settings_owner_lists_mutable_values(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/settings", context)
    assert result is not None
    assert "activation = address" in result.reply
    assert "min_affiliation = member" in result.reply


def test_settings_member_has_none(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="member")
    result = handler.dispatch("/settings", context)
    assert result is not None
    assert "no mutable settings" in result.reply.lower()


def test_set_min_affiliation_owner(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/set min_affiliation admin", context)
    assert result is not None
    assert result.set_room_settings == (
        "room@conference.example.com",
        {"min_affiliation": "admin"},
    )


def test_set_min_affiliation_requires_owner(tmp_path: Path) -> None:
    handler, context, controller = _room_context(tmp_path, affiliation="member")
    result = handler.dispatch("/set min_affiliation none", context)
    assert result is not None
    assert result.set_room_settings is None
    assert "permission" in result.reply.lower()
    assert controller.settings == []


def test_set_unknown_and_invalid_value(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    unknown = handler.dispatch("/set password secret", context)
    assert unknown is not None and unknown.set_room_settings is None
    assert "Unknown setting" in unknown.reply

    invalid = handler.dispatch("/set activation sometimes", context)
    assert invalid is not None and invalid.set_room_settings is None
    assert "Invalid value" in invalid.reply


def test_permission_command_owner_and_reset(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/permission set manage_triggers owner,member", context)
    assert result is not None
    assert result.set_room_permission == (
        "room@conference.example.com",
        "manage_triggers",
        ["owner", "member"],
    )

    result = handler.dispatch("/permission reset manage_triggers", context)
    assert result is not None
    assert result.set_room_permission == (
        "room@conference.example.com",
        "manage_triggers",
        None,
    )

    denied = handler.dispatch(
        "/permission reset manage_triggers", _room_context(tmp_path, affiliation="member")[1]
    )
    assert denied is not None and "permission" in denied.reply.lower()


def test_permissions_command_lists_actions(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/permissions", context)
    assert result is not None
    assert "manage_triggers" in result.reply
    assert "change_permissions" in result.reply


def test_permission_cannot_change_itself(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/permission set change_permissions owner", context)
    assert result is not None
    assert result.set_room_permission is None
    assert "cannot be changed" in result.reply


# -- room-wide permissions ---------------------------------------------------


def test_room_reset_requires_owner_by_default(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="member")
    result = handler.dispatch("/new", context)
    assert result is not None
    assert not result.new_session
    assert "permission" in result.reply.lower()


def test_room_admin_can_reset_when_granted(tmp_path: Path) -> None:
    handler, context, _ = _room_context(
        tmp_path,
        affiliation="admin",
        permissions={"reset_session": ["owner", "admin"]},
    )
    result = handler.dispatch("/new", context)
    assert result is not None
    assert result.new_session


def test_bot_admin_can_reset_in_room(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="member", is_dev=True)
    result = handler.dispatch("/new", context)
    assert result is not None
    assert result.new_session


def test_room_forget_requires_owner_by_default(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="admin")
    result = handler.dispatch("/forget", context)
    assert result is not None
    assert not result.forget_memory
    assert "permission" in result.reply.lower()


def test_room_admin_can_forget_when_granted(tmp_path: Path) -> None:
    handler, context, _ = _room_context(
        tmp_path,
        affiliation="admin",
        permissions={"clear_memory": ["owner", "admin"]},
    )
    result = handler.dispatch("/forget", context)
    assert result is not None
    assert result.forget_memory
    assert result.new_session


def test_room_persona_create_requires_owner(tmp_path: Path) -> None:
    personas = RecordingPersonas()
    handler, context, _ = _room_context(tmp_path, affiliation="member", personas=personas)
    result = handler.dispatch("/persona create room-buddy", context)
    assert result is not None
    assert personas.created == []
    assert "permission" in result.reply.lower()


def test_room_persona_create_allowed_for_owner(tmp_path: Path) -> None:
    personas = RecordingPersonas()
    handler, context, _ = _room_context(tmp_path, affiliation="owner", personas=personas)
    result = handler.dispatch("/persona create room-buddy", context)
    assert result is not None
    assert personas.created == [("room@conference.example.com/Alice", "room-buddy")]


def test_room_persona_list_is_public(tmp_path: Path) -> None:
    personas = RecordingPersonas()
    handler, context, _ = _room_context(tmp_path, affiliation="member", personas=personas)
    result = handler.dispatch("/persona list", context)
    assert result is not None
    assert personas.listed == 1
    assert "default" in result.reply


# -- subject / invite --------------------------------------------------------


def test_subject_requires_owner_by_default(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="member")
    result = handler.dispatch("/subject New topic", context)
    assert result is not None
    assert result.set_room_subject is None
    assert "permission" in result.reply.lower()


def test_subject_owner_can_set(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/subject New topic", context)
    assert result is not None
    assert result.set_room_subject == ("room@conference.example.com", "New topic")


def test_subject_requires_text(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/subject", context)
    assert result is not None
    assert result.set_room_subject is None
    assert "Usage" in result.reply


def test_invite_owner_can_send(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="owner")
    result = handler.dispatch("/invite bob@example.com Welcome", context)
    assert result is not None
    assert result.invite_room == (
        "room@conference.example.com",
        "bob@example.com",
        "Welcome",
    )


def test_invite_requires_owner(tmp_path: Path) -> None:
    handler, context, _ = _room_context(tmp_path, affiliation="member")
    result = handler.dispatch("/invite bob@example.com", context)
    assert result is not None
    assert result.invite_room is None
    assert "permission" in result.reply.lower()


# -- persistence -------------------------------------------------------------


def test_room_store_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "state" / "rooms.json"
    store = RoomStore(path)
    store.add(RoomConfig(jid="room@conference.example.com", nick="Bot", activation="all"))
    assert path.is_file()

    reloaded = RoomStore(path).load()
    assert len(reloaded) == 1
    assert reloaded[0].jid == "room@conference.example.com"
    assert reloaded[0].activation == "all"


def test_room_store_remove(tmp_path: Path) -> None:
    path = tmp_path / "rooms.json"
    store = RoomStore(path)
    store.add(RoomConfig(jid="r@conference.example.com", nick="Bot"))
    store.remove("r@conference.example.com")
    assert RoomStore(path).load() == []


def test_room_store_ignores_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "rooms.json"
    path.write_text("not json", encoding="utf-8")
    assert RoomStore(path).load() == []
