"""Persistent MUC occupancy used by missed reminders and future triggers."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from agent.security.authorization import bare_jid

log = logging.getLogger(__name__)


@dataclass
class RoomOccupant:
    available: bool
    last_seen: str
    jid: str = ""
    nick: str = ""


@dataclass
class RoomPresenceStore:
    path: Path
    rooms: dict[str, dict[str, RoomOccupant]] = field(default_factory=dict)

    def load(self) -> RoomPresenceStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt room presence state at %s", self.path)
            return self
        if not isinstance(raw, dict):
            return self
        for room_jid, occupants in raw.items():
            if not isinstance(occupants, dict):
                continue
            cleaned: dict[str, RoomOccupant] = {}
            for key, value in occupants.items():
                if not isinstance(value, dict):
                    continue
                try:
                    cleaned[str(key)] = RoomOccupant(
                        available=bool(value.get("available", False)),
                        last_seen=str(value.get("last_seen", "")),
                        jid=str(value.get("jid", "")),
                        nick=str(value.get("nick", "")),
                    )
                except Exception:  # noqa: BLE001 - skip corrupt occupant
                    continue
            self.rooms[str(room_jid).lower()] = cleaned
        return self

    def update(
        self,
        room_jid: str,
        *,
        jid: str = "",
        nick: str = "",
        available: bool,
        now: datetime | None = None,
    ) -> None:
        room = room_jid.strip().lower()
        key = self._key(room, jid=jid, nick=nick)
        if not key:
            return
        self.rooms.setdefault(room, {})[key] = RoomOccupant(
            available=available,
            last_seen=(now or datetime.now(UTC)).isoformat(),
            jid=jid.strip(),
            nick=nick.strip(),
        )
        self._flush()

    def available_for(self, room_jid: str, *, jid: str = "", nick: str = "") -> bool | None:
        room = self.rooms.get(room_jid.strip().lower(), {})
        for key in self._candidate_keys(room_jid, jid=jid, nick=nick):
            occupant = room.get(key)
            if occupant is not None:
                return occupant.available
        return None

    def is_present(self, room_jid: str, *, jid: str = "", nick: str = "") -> bool:
        room = self.rooms.get(room_jid.strip().lower(), {})
        for key in self._candidate_keys(room_jid, jid=jid, nick=nick):
            occupant = room.get(key)
            if occupant is not None:
                return occupant.available
        return False

    def nick_for(self, room_jid: str, jid: str) -> str:
        room = self.rooms.get(room_jid.strip().lower(), {})
        bare = bare_jid(jid)
        for occupant in room.values():
            if occupant.nick and bare and bare_jid(occupant.jid) == bare:
                return occupant.nick
        return ""

    def jid_for(self, room_jid: str, nick: str) -> str:
        room = self.rooms.get(room_jid.strip().lower(), {})
        occupant = room.get(self._key(room_jid, nick=nick))
        if occupant is not None:
            return occupant.jid
        for item in room.values():
            if item.nick.lower() == nick.strip().lower():
                return item.jid
        return ""

    @staticmethod
    def _key(room_jid: str, *, jid: str = "", nick: str = "") -> str:
        room = room_jid.strip().lower()
        raw_jid = jid.strip().lower()
        if raw_jid and not raw_jid.startswith(room + "/"):
            return "jid:" + bare_jid(raw_jid)
        if nick.strip():
            return "nick:" + nick.strip().lower()
        if raw_jid.startswith(room + "/"):
            return "nick:" + raw_jid[len(room) + 1 :]
        return ""

    def _candidate_keys(self, room_jid: str, *, jid: str = "", nick: str = "") -> list[str]:
        keys: list[str] = []
        if jid.strip() and not jid.strip().lower().startswith(room_jid.strip().lower() + "/"):
            keys.append("jid:" + bare_jid(jid))
        if nick.strip():
            keys.append("nick:" + nick.strip().lower())
        raw_jid = jid.strip().lower()
        if raw_jid.startswith(room_jid.strip().lower() + "/"):
            keys.append("nick:" + raw_jid[len(room_jid.strip()) + 1 :])
        return keys

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            room: {
                key: {
                    "available": item.available,
                    "last_seen": item.last_seen,
                    "jid": item.jid,
                    "nick": item.nick,
                }
                for key, item in occupants.items()
            }
            for room, occupants in self.rooms.items()
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self.path)
