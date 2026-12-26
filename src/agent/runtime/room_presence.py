"""Persistent MUC occupancy used by missed reminders and future triggers."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

from agent.security.authorization import bare_jid

log = logging.getLogger(__name__)


@dataclass
class RoomOccupant:
    available: bool
    last_seen: str
    jid: str = ""
    nick: str = ""
    first_seen: str = ""
    last_join_at: str = ""
    last_leave_at: str = ""
    last_present_at: str = ""
    occupant_id: str = ""
    hats: list[dict[str, str]] = field(default_factory=list)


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
                    available = bool(value.get("available", False))
                    last_seen = str(value.get("last_seen", ""))
                    cleaned[str(key)] = RoomOccupant(
                        available=available,
                        last_seen=last_seen,
                        jid=str(value.get("jid", "")),
                        nick=str(value.get("nick", "")),
                        first_seen=str(value.get("first_seen", last_seen)),
                        last_join_at=str(value.get("last_join_at", last_seen if available else "")),
                        last_leave_at=str(
                            value.get("last_leave_at", "" if available else last_seen)
                        ),
                        last_present_at=str(
                            value.get("last_present_at", last_seen if available else "")
                        ),
                        occupant_id=str(value.get("occupant_id", "")),
                        hats=[
                            {"uri": str(item.get("uri", "")), "title": str(item.get("title", ""))}
                            for item in value.get("hats", [])
                            if isinstance(item, dict) and item.get("uri")
                        ][:32],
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
        occupant_id: str = "",
        hats: list[dict[str, str]] | tuple[tuple[str, str], ...] | None = None,
        now: datetime | None = None,
    ) -> None:
        room = room_jid.strip().lower()
        key = self._key(room, jid=jid, nick=nick)
        if not key:
            return
        stamp = (now or datetime.now(UTC)).isoformat()
        previous = self.rooms.setdefault(room, {}).get(key)
        first_seen = stamp
        last_join_at = stamp if available else ""
        last_leave_at = "" if available else stamp
        last_present_at = stamp if available else ""
        if previous is not None:
            first_seen = previous.first_seen or previous.last_seen or stamp
            last_join_at = previous.last_join_at
            last_leave_at = previous.last_leave_at
            last_present_at = previous.last_present_at
            if available and not previous.available:
                last_join_at = stamp
            if available:
                last_present_at = stamp
            else:
                last_leave_at = stamp
        if not available:
            stored_hats: list[dict[str, str]] = []
        elif hats is None:
            stored_hats = list(previous.hats) if previous is not None else []
        else:
            normalized_hats: list[dict[str, str]] = []
            for item in hats:
                if isinstance(item, dict):
                    uri = str(item.get("uri", "")).strip()
                    title = str(item.get("title", "")).strip()
                else:
                    try:
                        uri, title = (str(part).strip() for part in item)
                    except Exception:  # noqa: BLE001 - malformed hat tuple
                        continue
                if uri:
                    normalized_hats.append({"uri": uri[:512], "title": title[:256]})
                if len(normalized_hats) >= 32:
                    break
            stored_hats = normalized_hats
        self.rooms[room][key] = RoomOccupant(
            available=available,
            last_seen=stamp,
            jid=jid.strip(),
            nick=nick.strip(),
            first_seen=first_seen,
            last_join_at=last_join_at,
            last_leave_at=last_leave_at,
            last_present_at=last_present_at,
            occupant_id=occupant_id.strip() or (previous.occupant_id if previous else ""),
            hats=stored_hats,
        )
        self._flush()

    def available_for(self, room_jid: str, *, jid: str = "", nick: str = "") -> bool | None:
        room = self.rooms.get(room_jid.strip().lower(), {})
        for key in self._candidate_keys(room_jid, jid=jid, nick=nick):
            occupant = room.get(key)
            if occupant is not None:
                return occupant.available
        return None

    def find(self, room_jid: str, *, jid: str = "", nick: str = "") -> RoomOccupant | None:
        room = self.rooms.get(room_jid.strip().lower(), {})
        for key in self._candidate_keys(room_jid, jid=jid, nick=nick):
            occupant = room.get(key)
            if occupant is not None:
                return occupant
        if nick.strip():
            wanted = nick.strip().lower()
            for occupant in room.values():
                if occupant.nick.lower() == wanted:
                    return occupant
        return None

    def hats_for(
        self,
        room_jid: str,
        *,
        jid: str = "",
        nick: str = "",
        occupant_id: str = "",
    ) -> tuple[tuple[str, str], ...]:
        """Return current hats for an available occupant, matching stable ID first."""
        room = self.rooms.get(room_jid.strip().lower(), {})
        wanted_id = occupant_id.strip()
        candidates: list[RoomOccupant] = []
        if wanted_id:
            candidates.extend(
                occupant for occupant in room.values() if occupant.occupant_id == wanted_id
            )
        found = self.find(room_jid, jid=jid, nick=nick)
        if found is not None:
            candidates.append(found)
        for occupant in candidates:
            if occupant.available:
                return tuple(
                    (item.get("uri", ""), item.get("title", ""))
                    for item in occupant.hats
                    if item.get("uri")
                )
        return ()

    def known_hats(self, room_jid: str) -> tuple[tuple[str, str], ...]:
        """Return unique currently-known hats in the room as (uri, title)."""
        room = self.rooms.get(room_jid.strip().lower(), {})
        seen: dict[str, str] = {}
        for occupant in room.values():
            if not occupant.available:
                continue
            for item in occupant.hats:
                uri = str(item.get("uri", "")).strip()
                if not uri:
                    continue
                title = str(item.get("title", "")).strip()
                if uri not in seen or (title and not seen[uri]):
                    seen[uri] = title
        return tuple(sorted(seen.items()))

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

    def occupant_id_for(self, room_jid: str, *, jid: str = "", nick: str = "") -> str:
        occupant = self.find(room_jid, jid=jid, nick=nick)
        return occupant.occupant_id if occupant is not None else ""

    def nick_for_occupant_id(self, room_jid: str, occupant_id: str) -> str:
        wanted = occupant_id.strip()
        if not wanted:
            return ""
        room = self.rooms.get(room_jid.strip().lower(), {})
        matches = [
            occupant
            for occupant in room.values()
            if occupant.occupant_id == wanted and occupant.nick
        ]
        if not matches:
            return ""
        return max(matches, key=lambda item: item.last_seen).nick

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
                    "first_seen": item.first_seen,
                    "last_join_at": item.last_join_at,
                    "last_leave_at": item.last_leave_at,
                    "last_present_at": item.last_present_at,
                    "occupant_id": item.occupant_id,
                    "hats": item.hats,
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


@dataclass(frozen=True)
class RoomPresenceLookup:
    store: RoomPresenceStore
    timezone: tzinfo

    def lookup(self, room_jid: str, *, jid: str = "", nick: str = "") -> RoomOccupant | None:
        return self.store.find(room_jid, jid=jid, nick=nick)

    def format_time(self, value: str) -> str:
        if not value:
            return ""
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(self.timezone).strftime("%Y-%m-%d %H:%M")

    def describe(self, occupant: RoomOccupant, target: str, tr: Any) -> str:
        name = occupant.nick or target
        if occupant.available:
            since = self.format_time(
                occupant.last_join_at or occupant.last_present_at or occupant.last_seen
            )
            return str(tr.t("presence.lastseen.current", nick=name, time=since))
        present = self.format_time(occupant.last_present_at or occupant.last_seen)
        left = self.format_time(occupant.last_leave_at or occupant.last_seen)
        if present and left and present != left:
            return str(
                tr.t(
                    "presence.lastseen.last_both",
                    nick=name,
                    present=present,
                    leave=left,
                )
            )
        last = left or present
        if not last:
            return str(tr.t("presence.lastseen.none", target=target))
        return str(tr.t("presence.lastseen.last", nick=name, time=last))
