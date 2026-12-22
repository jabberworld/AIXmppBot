"""Room-presence triggers for MUC occupants."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, tzinfo
from pathlib import Path

from agent.config.models import RoomPresenceTriggerConfig
from agent.errors import ConfigError
from agent.security.authorization import bare_jid
from agent.timeutil import resolve_timezone

log = logging.getLogger(__name__)

MAX_TRIGGERS_PER_ROOM = 20
MAX_PROMPT_CHARS = 1000
_AFFILIATION_RANK = {"outcast": -1, "none": 0, "member": 1, "admin": 2, "owner": 3}
_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


@dataclass(frozen=True)
class RoomPresenceEvent:
    room_jid: str
    jid: str
    nick: str
    affiliation: str
    available: bool
    previous_available: bool | None
    initial: bool
    at: datetime


@dataclass(frozen=True)
class StoredRoomTrigger:
    trigger: RoomPresenceTriggerConfig
    owner_jid: str
    owner_nick: str
    created_at: str
    owner_key: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "trigger": self.trigger.model_dump(),
            "owner_jid": self.owner_jid,
            "owner_nick": self.owner_nick,
            "created_at": self.created_at,
            "owner_key": self.owner_key,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> StoredRoomTrigger:
        return cls(
            trigger=RoomPresenceTriggerConfig.model_validate(data["trigger"]),
            owner_jid=str(data.get("owner_jid", "")),
            owner_nick=str(data.get("owner_nick", "")),
            created_at=str(data.get("created_at", "")),
            owner_key=str(data.get("owner_key", "") or ""),
        )


@dataclass(frozen=True)
class TriggerView:
    trigger: RoomPresenceTriggerConfig
    source: str
    owner_jid: str = ""


class RoomPresenceTriggerStore:
    """Persist dynamic room triggers as a JSON list."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.items: list[StoredRoomTrigger] = []

    def load(self) -> RoomPresenceTriggerStore:
        self.items = []
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt room trigger state at %s", self.path)
            return self
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict):
                continue
            try:
                self.items.append(StoredRoomTrigger.from_dict(entry))
            except Exception:  # noqa: BLE001 - skip corrupt trigger
                continue
        return self

    def add(self, stored: StoredRoomTrigger) -> None:
        self.items = [item for item in self.items if item.trigger.id != stored.trigger.id]
        self.items.append(stored)
        self._flush()

    def remove(self, trigger_id: str) -> bool:
        before = len(self.items)
        self.items = [item for item in self.items if item.trigger.id != trigger_id]
        if len(self.items) == before:
            return False
        self._flush()
        return True

    def for_room(self, room_jid: str) -> list[StoredRoomTrigger]:
        room = room_jid.strip().lower()
        return [item for item in self.items if item.trigger.room_jid.lower() == room]

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps([item.to_dict() for item in self.items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)


@dataclass
class RoomTriggerStateStore:
    path: Path
    keys: dict[str, str] = field(default_factory=dict)

    def load(self) -> RoomTriggerStateStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt room trigger run state at %s", self.path)
            return self
        if isinstance(raw, dict):
            self.keys = {str(key): str(value) for key, value in raw.items()}
        return self

    def last_key(self, trigger_id: str) -> str:
        return self.keys.get(trigger_id, "")

    def mark(self, trigger_id: str, key: str) -> None:
        self.keys[trigger_id] = key
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.keys, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self.path)


class RoomPresenceTriggerService:
    def __init__(
        self,
        config_triggers: list[RoomPresenceTriggerConfig],
        store: RoomPresenceTriggerStore,
        default_timezone: tzinfo,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config_triggers = list(config_triggers)
        self.store = store
        self.default_timezone = default_timezone
        self.clock = clock or (lambda: datetime.now(UTC))

    def list(self, room_jid: str) -> list[TriggerView]:
        room = room_jid.strip().lower()
        views = [
            TriggerView(trigger=trigger, source="config")
            for trigger in self.config_triggers
            if trigger.room_jid.lower() == room
        ]
        views.extend(
            TriggerView(trigger=item.trigger, source="dynamic", owner_jid=item.owner_jid)
            for item in self.store.for_room(room)
        )
        return views

    def create(
        self,
        *,
        owner_jid: str,
        owner_nick: str,
        room_jid: str,
        trigger: RoomPresenceTriggerConfig,
        actor_key: str = "",
    ) -> tuple[StoredRoomTrigger | None, str]:
        if trigger.room_jid.lower() != room_jid.strip().lower():
            return None, "Trigger room does not match the current room."
        try:
            validate_room_trigger(trigger, self.default_timezone)
        except ConfigError as exc:
            return None, str(exc)
        if len(self.store.for_room(room_jid)) >= MAX_TRIGGERS_PER_ROOM:
            return None, f"Room trigger limit reached ({MAX_TRIGGERS_PER_ROOM})."
        stored = StoredRoomTrigger(
            trigger=trigger,
            owner_jid=owner_jid.strip(),
            owner_nick=owner_nick.strip(),
            created_at=self.clock().isoformat(),
            owner_key=actor_key.strip() or _legacy_owner_key(owner_jid, room_jid),
        )
        self.store.add(stored)
        return stored, ""

    def delete(
        self,
        *,
        owner_jid: str = "",
        room_jid: str,
        trigger_id: str,
        actor_key: str = "",
        is_moderator: bool = False,
    ) -> tuple[bool, str]:
        room = room_jid.strip().lower()
        stored = next(
            (item for item in self.store.for_room(room) if item.trigger.id == trigger_id),
            None,
        )
        if stored is None:
            return False, "Only dynamic triggers can be deleted."
        if not is_moderator:
            stored_key = stored.owner_key or _legacy_owner_key(stored.owner_jid, room)
            actor = actor_key.strip() or _legacy_owner_key(owner_jid, room)
            if not stored_key or not actor or stored_key != actor:
                return False, "Only the creator or a room moderator can delete this trigger."
        self.store.remove(trigger_id)
        return True, ""


Runner = Callable[[RoomPresenceTriggerConfig, RoomPresenceEvent], Awaitable[bool]]


@dataclass
class RoomPresenceTriggerManager:
    config_triggers: list[RoomPresenceTriggerConfig]
    store: RoomPresenceTriggerStore
    state: RoomTriggerStateStore
    runner: Runner
    default_timezone: tzinfo
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    async def handle(self, event: RoomPresenceEvent) -> list[str]:
        if not event.available or event.previous_available is not False or event.initial:
            return []
        now = event.at
        fired: list[str] = []
        dynamic = {item.trigger.id for item in self.store.for_room(event.room_jid)}
        triggers = [
            trigger
            for trigger in self.config_triggers
            if trigger.room_jid.lower() == event.room_jid.lower()
        ]
        triggers.extend(item.trigger for item in self.store.for_room(event.room_jid))
        for trigger in triggers:
            if not trigger.enabled:
                continue
            try:
                key = _occurrence_key(trigger, now, self.default_timezone)
            except (ConfigError, ValueError):
                log.warning("Skipping invalid room trigger %s", trigger.id, exc_info=True)
                continue
            if key is None:
                continue
            if self.state.last_key(trigger.id) == key:
                continue
            if not _target_matches(trigger, event):
                continue
            if not _affiliation_matches(trigger, event.affiliation):
                continue
            try:
                ok = await self.runner(trigger, event)
            except Exception:  # noqa: BLE001 - one bad trigger must not stop the rest
                log.exception("Room trigger %s failed", trigger.id)
                continue
            if not ok:
                continue
            self.state.mark(trigger.id, key)
            if trigger.id in dynamic and trigger.recurrence == "once":
                self.store.remove(trigger.id)
            fired.append(trigger.id)
        return fired


def validate_room_trigger(
    trigger: RoomPresenceTriggerConfig,
    default_timezone: tzinfo | str,
) -> None:
    if not trigger.jid.strip() and not trigger.nick.strip():
        raise ConfigError(f"Room trigger {trigger.id!r} needs jid or nick.")
    if len(trigger.prompt) > MAX_PROMPT_CHARS:
        raise ConfigError(f"Room trigger {trigger.id!r} prompt is too long.")
    tz = _timezone(trigger, default_timezone)
    if trigger.recurrence == "once":
        if not trigger.start_at or not trigger.end_at:
            raise ConfigError(f"Room trigger {trigger.id!r} needs start_at and end_at.")
        start = _parse_instant(trigger.start_at, tz)
        end = _parse_instant(trigger.end_at, tz)
        if start >= end:
            raise ConfigError(f"Room trigger {trigger.id!r} has an empty window.")
    else:
        if not trigger.window_start or not trigger.window_end:
            raise ConfigError(f"Room trigger {trigger.id!r} needs window_start and window_end.")
        start_time = _parse_clock(trigger.window_start)
        end_time = _parse_clock(trigger.window_end)
        if start_time >= end_time:
            raise ConfigError(f"Room trigger {trigger.id!r} window must not cross midnight.")
        if trigger.recurrence == "weekly" and not trigger.weekdays:
            raise ConfigError(f"Weekly room trigger {trigger.id!r} needs weekdays.")
        if trigger.valid_from:
            _parse_date(trigger.valid_from)
        if trigger.valid_until:
            _parse_date(trigger.valid_until)
        if trigger.valid_from and trigger.valid_until:
            if _parse_date(trigger.valid_from) > _parse_date(trigger.valid_until):
                raise ConfigError(f"Room trigger {trigger.id!r} has invalid valid_from/until.")


def _occurrence_key(
    trigger: RoomPresenceTriggerConfig,
    now: datetime,
    default_timezone: tzinfo,
) -> str | None:
    tz = _timezone(trigger, default_timezone)
    local = now.astimezone(tz)
    if trigger.recurrence == "once":
        start = _parse_instant(trigger.start_at, tz)
        end = _parse_instant(trigger.end_at, tz)
        return "once" if start <= local < end else None
    today: date = local.date()
    if trigger.valid_from and today < _parse_date(trigger.valid_from):
        return None
    if trigger.valid_until and today > _parse_date(trigger.valid_until):
        return None
    if trigger.recurrence == "weekly" and today.weekday() not in {
        _WEEKDAYS[value] for value in trigger.weekdays
    }:
        return None
    start_time = _parse_clock(trigger.window_start)
    end_time = _parse_clock(trigger.window_end)
    if not (start_time <= local.time() < end_time):
        return None
    return today.isoformat()


def _target_matches(trigger: RoomPresenceTriggerConfig, event: RoomPresenceEvent) -> bool:
    if trigger.jid:
        if not event.jid or bare_jid(trigger.jid) != bare_jid(event.jid):
            return False
    if trigger.nick:
        if trigger.nick.strip().lower() != event.nick.strip().lower():
            return False
    return True


def _affiliation_matches(trigger: RoomPresenceTriggerConfig, affiliation: str) -> bool:
    minimum = _AFFILIATION_RANK.get(trigger.min_affiliation, 0)
    rank = _AFFILIATION_RANK.get((affiliation or "").strip().lower(), 0)
    return rank >= minimum


def _timezone(trigger: RoomPresenceTriggerConfig, default_timezone: tzinfo | str) -> tzinfo:
    value = trigger.timezone.strip()
    if value:
        return resolve_timezone(value)
    if isinstance(default_timezone, str):
        return resolve_timezone(default_timezone)
    return default_timezone


def _parse_instant(value: str, tz: tzinfo) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ConfigError(f"Invalid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def _parse_clock(value: str) -> time:
    try:
        return time.fromisoformat(value.strip())
    except ValueError as exc:
        raise ConfigError(f"Invalid time: {value!r}") from exc


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ConfigError(f"Invalid date: {value!r}") from exc


def _legacy_owner_key(owner_jid: str, room_jid: str | None) -> str:
    """Derive a stable key from legacy data; synthetic room/nick is unknown."""
    text = owner_jid.strip().lower()
    if not text:
        return ""
    if room_jid and text.startswith(room_jid.strip().lower() + "/"):
        return ""
    if "@" in text and not text.startswith("occ:"):
        return f"jid:{bare_jid(text)}"
    return ""


def new_trigger_id() -> str:
    return f"rpt_{uuid.uuid4().hex}"
