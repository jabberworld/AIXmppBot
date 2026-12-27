"""Configurable room permissions (SPEC §52)."""

from __future__ import annotations

import pytest

from agent.config.models import RoomConfig
from agent.errors import ConfigError
from agent.security.room_permissions import RoomAction, RoomPermissionPolicy


def test_defaults_are_owner_only_with_bot_admin_bypass() -> None:
    room = RoomConfig(jid="room@conference.example.com")
    policy = RoomPermissionPolicy.from_room(room)

    assert policy.allows(RoomAction.RESET_SESSION, affiliation="owner")
    assert not policy.allows(RoomAction.RESET_SESSION, affiliation="admin")
    assert not policy.allows(RoomAction.RESET_SESSION, affiliation="member")
    assert not policy.allows(RoomAction.RESET_SESSION, affiliation="")
    # Bot administrators always bypass the room policy.
    assert policy.allows(RoomAction.MANAGE_PERSONA, affiliation="member", is_dev=True)
    assert policy.allowed_actions(affiliation="owner") == frozenset(RoomAction)
    assert policy.allowed_actions(affiliation="admin") == frozenset(
        {
            RoomAction.SCHEDULE_TASKS,
            RoomAction.MANAGE_TRIGGERS,
            RoomAction.MANAGE_PUBLIC_TASKS,
            RoomAction.MANAGE_TTRSS,
            RoomAction.MANAGE_NEXTCLOUD,
            RoomAction.MANAGE_EMAIL,
        }
    )


def test_room_overrides_grant_specific_actions() -> None:
    room = RoomConfig(
        jid="room@conference.example.com",
        permissions={
            "reset_session": ["owner", "admin"],
            "manage_persona": ["owner", "member"],
        },
    )
    policy = RoomPermissionPolicy.from_room(room)

    assert policy.allows(RoomAction.RESET_SESSION, affiliation="admin")
    assert policy.allows(RoomAction.MANAGE_PERSONA, affiliation="member")
    # Unlisted actions keep the owner-only default.
    assert not policy.allows(RoomAction.CHANGE_MODE, affiliation="admin")
    assert not policy.allows(RoomAction.IGNORE_NICKS, affiliation="member")


def test_empty_role_list_denies_everyone_but_bot_admins() -> None:
    room = RoomConfig(
        jid="room@conference.example.com",
        permissions={"reset_session": []},
    )
    policy = RoomPermissionPolicy.from_room(room)

    assert not policy.allows(RoomAction.RESET_SESSION, affiliation="owner")
    assert policy.allows(RoomAction.RESET_SESSION, affiliation="owner", is_dev=True)


def test_unknown_action_is_rejected() -> None:
    room = RoomConfig(
        jid="room@conference.example.com",
        permissions={"delete_everything": ["owner"]},
    )
    with pytest.raises(ConfigError):
        RoomPermissionPolicy.from_room(room)


def test_unknown_role_is_rejected() -> None:
    room = RoomConfig(
        jid="room@conference.example.com",
        permissions={"reset_session": ["superuser"]},
    )
    with pytest.raises(ConfigError):
        RoomPermissionPolicy.from_room(room)


def test_schedule_tasks_allows_room_admin() -> None:
    policy = RoomPermissionPolicy.from_room(RoomConfig(jid="room@conference.example.com"))
    assert policy.allows(RoomAction.SCHEDULE_TASKS, affiliation="owner")
    assert policy.allows(RoomAction.SCHEDULE_TASKS, affiliation="admin")
    assert not policy.allows(RoomAction.SCHEDULE_TASKS, affiliation="member")
    assert policy.allows(RoomAction.SCHEDULE_TASKS, affiliation="member", is_dev=True)


def test_manage_triggers_allows_room_admin() -> None:
    policy = RoomPermissionPolicy.from_room(RoomConfig(jid="room@conference.example.com"))
    assert policy.allows(RoomAction.MANAGE_TRIGGERS, affiliation="owner")
    assert policy.allows(RoomAction.MANAGE_TRIGGERS, affiliation="admin")
    assert not policy.allows(RoomAction.MANAGE_TRIGGERS, affiliation="member")
    assert policy.allows(RoomAction.MANAGE_PUBLIC_TASKS, affiliation="admin")
    assert not policy.allows(RoomAction.MANAGE_PUBLIC_TASKS, affiliation="member")
    assert policy.allows(RoomAction.MANAGE_TTRSS, affiliation="admin")
    assert not policy.allows(RoomAction.MANAGE_TTRSS, affiliation="member")
    assert policy.allows(RoomAction.CHANGE_PERMISSIONS, affiliation="owner")
    assert not policy.allows(RoomAction.CHANGE_PERMISSIONS, affiliation="admin")


def test_change_access_is_owner_only_by_default() -> None:
    policy = RoomPermissionPolicy.from_room(RoomConfig(jid="room@conference.example.com"))
    assert policy.allows(RoomAction.CHANGE_ACCESS, affiliation="owner")
    assert not policy.allows(RoomAction.CHANGE_ACCESS, affiliation="admin")
    assert not policy.allows(RoomAction.CHANGE_ACCESS, affiliation="member")
    assert policy.allows(RoomAction.CHANGE_ACCESS, affiliation="member", is_dev=True)
