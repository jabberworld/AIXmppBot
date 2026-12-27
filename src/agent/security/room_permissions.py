"""Configurable room-scoped permissions (SPEC §52).

Room-wide actions (resetting the shared session, clearing room memory, changing
the persona or activation mode, ignoring nicks) are guarded by a small policy.
By default only the room ``owner`` may perform them, and bot administrators
(``security.dev_command_jids``) are always allowed. A room can grant an action
to additional MUC roles (``admin`` or ``member``) via ``[rooms.permissions]``.

The policy is intentionally independent from skill capabilities: it decides
*who* may act inside a room, not *what* a skill may touch.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from agent.config.models import RoomConfig
from agent.errors import ConfigError


class RoomAction(StrEnum):
    """Actions whose permission can be configured per room."""

    RESET_SESSION = "reset_session"
    CLEAR_MEMORY = "clear_memory"
    MANAGE_PERSONA = "manage_persona"
    CHANGE_MODE = "change_mode"
    IGNORE_NICKS = "ignore_nicks"
    SET_SUBJECT = "set_subject"
    INVITE = "invite"
    SCHEDULE_TASKS = "schedule_tasks"
    CHANGE_ACCESS = "change_access"
    MANAGE_TRIGGERS = "manage_triggers"
    MANAGE_PUBLIC_TASKS = "manage_public_tasks"
    MANAGE_TTRSS = "manage_ttrss"
    MANAGE_NEXTCLOUD = "manage_nextcloud"
    MANAGE_EMAIL = "manage_email"
    CHANGE_PERMISSIONS = "change_permissions"


ROOM_ROLES = frozenset({"owner", "admin", "member", "none"})
_DEFAULT_ROLE = "owner"
_DEFAULT_ROOM_ROLES: dict[RoomAction, frozenset[str]] = {
    action: frozenset({_DEFAULT_ROLE}) for action in RoomAction
}
# Room tasks/triggers are shared state: room admins are trusted by default,
# members are not. Changing permissions stays owner-only.
_DEFAULT_ROOM_ROLES[RoomAction.SCHEDULE_TASKS] = frozenset({"owner", "admin"})
_DEFAULT_ROOM_ROLES[RoomAction.MANAGE_TRIGGERS] = frozenset({"owner", "admin"})
_DEFAULT_ROOM_ROLES[RoomAction.MANAGE_PUBLIC_TASKS] = frozenset({"owner", "admin"})
_DEFAULT_ROOM_ROLES[RoomAction.MANAGE_TTRSS] = frozenset({"owner", "admin"})
_DEFAULT_ROOM_ROLES[RoomAction.MANAGE_NEXTCLOUD] = frozenset({"owner", "admin"})
_DEFAULT_ROOM_ROLES[RoomAction.MANAGE_EMAIL] = frozenset({"owner", "admin"})


@dataclass(frozen=True)
class RoomPermissionPolicy:
    """Per-action role sets; bot administrators bypass the policy."""

    roles: dict[RoomAction, frozenset[str]] = field(default_factory=dict)

    @classmethod
    def defaults(cls) -> RoomPermissionPolicy:
        return cls(roles=dict(_DEFAULT_ROOM_ROLES))

    @classmethod
    def from_room(cls, room: RoomConfig | None) -> RoomPermissionPolicy:
        """Build a policy from a room's optional overrides.

        Unknown action names or roles raise :class:`ConfigError` so a typo in
        the TOML fails at startup instead of silently granting nothing.
        """
        if room is None:
            return cls.defaults()
        roles: dict[RoomAction, frozenset[str]] = dict(_DEFAULT_ROOM_ROLES)
        for raw_action, raw_roles in room.permissions.items():
            try:
                action = RoomAction(str(raw_action).strip().lower())
            except ValueError as exc:
                raise ConfigError(f"Unknown room permission action: {raw_action!r}") from exc
            normalized = frozenset(
                str(role).strip().lower() for role in raw_roles if str(role).strip()
            )
            unknown = normalized - ROOM_ROLES
            if unknown:
                raise ConfigError(
                    f"Unknown room role(s) for {action.value}: {', '.join(sorted(unknown))}"
                )
            roles[action] = normalized
        return cls(roles=roles)

    def allows(self, action: RoomAction, *, affiliation: str, is_dev: bool = False) -> bool:
        if is_dev:
            return True
        role = (affiliation or "").strip().lower()
        return role in self.roles.get(action, _DEFAULT_ROOM_ROLES[action])

    def allowed_actions(self, *, affiliation: str, is_dev: bool = False) -> frozenset[RoomAction]:
        return frozenset(
            action
            for action in RoomAction
            if self.allows(action, affiliation=affiliation, is_dev=is_dev)
        )
