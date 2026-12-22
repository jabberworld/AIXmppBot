"""Slash commands are intercepted before the LLM (SPEC §17)."""

from __future__ import annotations

from agent.llm.tokenizer import TokenEstimator
from agent.runtime.commands import (
    KNOWN_COMMANDS,
    CommandContext,
    CommandHandler,
    is_known_command,
    is_unknown_slash_command,
    parse_command,
)
from agent.runtime.sessions import Session


def _context(config, session, *, is_dev=False, raw_snapshot=None) -> CommandContext:
    return CommandContext(
        session=session,
        config=config,
        jid="admin@example.com" if is_dev else "alice@example.com",
        is_dev=is_dev,
        raw_snapshot=raw_snapshot,
    )


def _session(layout, store) -> Session:
    return Session.load(
        layout.scope_for_user("alice@example.com"),
        store,
        TokenEstimator("test"),
        budget=1000,
    )


def test_parse_command_extracts_name_and_args() -> None:
    assert parse_command("/new") == ("new", [])
    assert parse_command("/history 50") == ("history", ["50"])
    assert parse_command("hello /new") is None
    assert parse_command("/") is None


def test_known_and_unknown_slash_commands() -> None:
    assert "ping" in KNOWN_COMMANDS
    assert is_known_command("PING")
    assert is_unknown_slash_command("/me waves")
    assert is_unknown_slash_command("/nope")
    assert is_unknown_slash_command("/")
    assert not is_unknown_slash_command("/ping")
    assert not is_unknown_slash_command("hello /ping")


def test_unknown_command_is_not_handled(config, layout, session_store) -> None:
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    assert handler.dispatch("/me waves", _context(config, session)) is None
    assert handler.dispatch("/nope", _context(config, session)) is None


def test_user_commands(config, layout, session_store) -> None:
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    for name in ("ping", "help", "status"):
        result = handler.dispatch(f"/{name}", _context(config, session))
        assert result is not None and result.handled


def test_new_session_flag(config, layout, session_store) -> None:
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    result = handler.dispatch("/new", _context(config, session))
    assert result is not None and result.new_session


def test_forget_sets_memory_flag(config, layout, session_store) -> None:
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    result = handler.dispatch("/forget", _context(config, session))
    assert result is not None and result.forget_memory and result.new_session


def test_dev_commands_denied_for_normal_user(config, layout, session_store) -> None:
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    result = handler.dispatch("/debug", _context(config, session, is_dev=False))
    assert result is not None
    assert "administrators only" in result.reply


def test_dev_commands_allowed_for_dev(config, layout, session_store) -> None:
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    result = handler.dispatch("/debug", _context(config, session, is_dev=True))
    assert result is not None
    assert "test-key" not in result.reply  # secrets redacted
    assert "***" in result.reply


def test_raw_requires_flag(config, layout, session_store) -> None:
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    result = handler.dispatch("/raw", _context(config, session, is_dev=True))
    assert result is not None
    assert "allow_raw_xml" in result.reply


def test_non_command_returns_none(config, layout, session_store) -> None:
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    assert handler.dispatch("just a message", _context(config, session)) is None


def test_raw_returns_captured_stanza_for_dev_with_flag(config, layout, session_store) -> None:
    config.security.allow_raw_xml = True
    handler = CommandHandler(config)
    session = _session(layout, session_store)
    stanza = '<message from="alice@example.com"><body>hello</body></message>'
    result = handler.dispatch(
        "/raw",
        _context(config, session, is_dev=True, raw_snapshot=lambda: stanza),
    )
    assert result is not None and result.handled
    assert "Last inbound stanza" in result.reply
    assert stanza in result.reply

    empty = handler.dispatch(
        "/raw", _context(config, session, is_dev=True, raw_snapshot=lambda: None)
    )
    assert empty is not None and "No inbound stanza" in empty.reply

    missing = handler.dispatch("/raw", _context(config, session, is_dev=True))
    assert missing is not None and "unavailable" in missing.reply.lower()


def test_delete_commands_pass_actor_and_moderator_flags(config, layout, session_store) -> None:
    from agent.config.models import RoomConfig
    from agent.security.room_permissions import RoomPermissionPolicy

    calls: list[dict[str, object]] = []

    class Scheduler:
        def delete(self, **kwargs: object) -> bool:
            calls.append(("task", kwargs))
            return True

    class Triggers:
        def delete(self, **kwargs: object) -> tuple[bool, str]:
            calls.append(("trigger", kwargs))
            return True, ""

    room = RoomConfig(
        jid="room@conference.example.com",
        permissions={
            "schedule_tasks": ["owner", "admin", "member"],
            "manage_triggers": ["owner", "admin", "member"],
        },
    )
    session = _session(layout, session_store)
    base = _context(config, session)
    base.current_room = room
    base.room_permissions = RoomPermissionPolicy.from_room(room)
    base.actor_key = "jid:alice@example.com"
    base.is_dev = False
    base.affiliation = "member"
    base.scheduling = Scheduler()
    base.room_triggers = Triggers()
    handler = CommandHandler(config)
    assert handler.dispatch("/task delete t1", base) is not None
    assert handler.dispatch("/trigger delete tr1", base) is not None
    assert calls[0][0] == "task"
    assert calls[0][1]["actor_key"] == "jid:alice@example.com"
    assert calls[0][1]["is_moderator"] is False
    assert calls[1][0] == "trigger"
    assert calls[1][1]["actor_key"] == "jid:alice@example.com"
    assert calls[1][1]["is_moderator"] is False

    owner = _context(config, session)
    owner.current_room = room
    owner.room_permissions = RoomPermissionPolicy.from_room(room)
    owner.actor_key = "jid:owner@example.com"
    owner.affiliation = "admin"
    owner.scheduling = Scheduler()
    owner.room_triggers = Triggers()
    assert handler.dispatch("/task delete t2", owner) is not None
    assert calls[2][1]["is_moderator"] is True
    assert handler.dispatch("/trigger delete tr2", owner) is not None
    assert calls[3][1]["is_moderator"] is True
