"""Runtime-mutable per-room settings and their persisted overrides.

Only explicitly whitelisted fields may be changed from chat. The full
``RoomConfig`` is never persisted here: overrides live in a small JSON file so
sensitive fields (for example the room password) do not leak into runtime state.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from agent.config.models import RoomConfig
from agent.security.room_permissions import RoomAction

log = logging.getLogger(__name__)

ACTIVATION_MODES = ("ignore", "address", "mention", "all")
AFFILIATIONS = ("none", "member", "admin", "owner")


@dataclass(frozen=True)
class RoomSettingSpec:
    key: str
    action: RoomAction
    choices: tuple[str, ...]

    def parse(self, value: str) -> str | None:
        normalized = value.strip().lower()
        return normalized if normalized in self.choices else None

    def current(self, room: RoomConfig) -> str:
        return str(getattr(room, self.key))


ROOM_SETTINGS: dict[str, RoomSettingSpec] = {
    "activation": RoomSettingSpec("activation", RoomAction.CHANGE_MODE, ACTIVATION_MODES),
    "min_affiliation": RoomSettingSpec("min_affiliation", RoomAction.CHANGE_ACCESS, AFFILIATIONS),
}


def parse_room_setting(key: str, value: str) -> str | None:
    spec = ROOM_SETTINGS.get(key.strip().lower())
    if spec is None:
        return None
    return spec.parse(value)


def apply_room_settings(room: RoomConfig, updates: dict[str, str]) -> RoomConfig:
    """Return a validated copy with whitelisted *updates* applied."""
    unknown = set(updates) - set(ROOM_SETTINGS)
    if unknown:
        raise ValueError(f"unknown room setting(s): {', '.join(sorted(unknown))}")
    data = room.model_dump()
    data.update(updates)
    return RoomConfig.model_validate(data)


class RoomSettingsStore:
    """Persist only runtime-mutated room settings as ``{jid: {key: value}}``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._settings: dict[str, dict[str, str]] = {}

    def load(self) -> dict[str, dict[str, str]]:
        self._settings = {}
        if not self.path.is_file():
            return self._settings
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt room settings store at %s", self.path)
            return self._settings
        if not isinstance(raw, dict):
            return self._settings
        for room_jid, values in raw.items():
            if not isinstance(values, dict):
                continue
            cleaned = {
                str(key): str(value)
                for key, value in values.items()
                if key in ROOM_SETTINGS and value is not None
            }
            if cleaned:
                self._settings[str(room_jid).lower()] = cleaned
        return self._settings

    def overrides_for(self, room_jid: str) -> dict[str, str]:
        return dict(self._settings.get(room_jid.lower(), {}))

    def update(self, room_jid: str, updates: dict[str, str]) -> None:
        unknown = set(updates) - set(ROOM_SETTINGS)
        if unknown:
            raise ValueError(f"unknown room setting(s): {', '.join(sorted(unknown))}")
        normalized = room_jid.lower()
        current = self._settings.setdefault(normalized, {})
        current.update({key: str(value) for key, value in updates.items()})
        self._flush()

    def all(self) -> dict[str, dict[str, str]]:
        return {room_jid: dict(values) for room_jid, values in self._settings.items()}

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._settings, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self.path)
