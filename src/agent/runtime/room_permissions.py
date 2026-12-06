"""Runtime overrides for per-room permission actions."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from agent.config.models import RoomConfig
from agent.errors import ConfigError
from agent.security.room_permissions import ROOM_ROLES, RoomAction

log = logging.getLogger(__name__)


@dataclass
class RoomPermissionStore:
    """Persist only runtime permission overrides as ``{room: {action: roles}}``."""

    path: Path
    data: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def load(self) -> RoomPermissionStore:
        self.data = {}
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt room permission state at %s", self.path)
            return self
        if not isinstance(raw, dict):
            return self
        for room_jid, permissions in raw.items():
            if not isinstance(permissions, dict):
                continue
            cleaned: dict[str, list[str]] = {}
            for action, roles in permissions.items():
                if isinstance(roles, list):
                    cleaned[str(action)] = [str(role) for role in roles]
            if cleaned:
                self.data[str(room_jid).lower()] = cleaned
        return self

    def overrides_for(self, room_jid: str) -> dict[str, list[str]]:
        return {
            action: list(roles)
            for action, roles in self.data.get(room_jid.strip().lower(), {}).items()
        }

    def set(self, room_jid: str, action: str, roles: list[str]) -> None:
        self.data.setdefault(room_jid.strip().lower(), {})[action] = list(roles)
        self._flush()

    def reset(self, room_jid: str, action: str) -> bool:
        room = room_jid.strip().lower()
        current = self.data.get(room, {})
        if action not in current:
            return False
        current.pop(action, None)
        if not current:
            self.data.pop(room, None)
        self._flush()
        return True

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self.path)


def validate_permission_override(action: str, roles: list[str]) -> tuple[str, list[str]]:
    try:
        parsed = RoomAction(action.strip().lower())
    except ValueError as exc:
        raise ConfigError(f"Unknown room action: {action!r}") from exc
    if parsed is RoomAction.CHANGE_PERMISSIONS:
        raise ConfigError("change_permissions cannot be changed at runtime")
    normalized = [role.strip().lower() for role in roles if role.strip()]
    if not normalized:
        raise ConfigError("At least one role is required")
    unknown = sorted(set(normalized) - ROOM_ROLES)
    if unknown:
        raise ConfigError(f"Unknown room role(s): {', '.join(unknown)}")
    return parsed.value, normalized


def apply_permission_overrides(room: RoomConfig, overrides: dict[str, list[str]]) -> RoomConfig:
    merged = {action: list(roles) for action, roles in room.permissions.items()}
    for action, roles in overrides.items():
        merged[action] = list(roles)
    return room.model_copy(update={"permissions": merged})
