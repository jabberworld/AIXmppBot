"""Durable notifications for reminders that fired while the recipient was away."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.security.authorization import bare_jid

log = logging.getLogger(__name__)

MAX_PER_RECIPIENT = 20
MAX_TEXT_CHARS = 2000
TTL = timedelta(days=30)


@dataclass(frozen=True)
class MissedReminder:
    id: str
    task_id: str
    channel: str
    recipient_jid: str
    room_jid: str
    nick: str
    prompt: str
    result: str
    created_at: str
    delivered_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "channel": self.channel,
            "recipient_jid": self.recipient_jid,
            "room_jid": self.room_jid,
            "nick": self.nick,
            "prompt": self.prompt,
            "result": self.result,
            "created_at": self.created_at,
            "delivered_at": self.delivered_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> MissedReminder:
        return cls(
            id=str(data["id"]),
            task_id=str(data.get("task_id", "")),
            channel=str(data.get("channel", "dm")),
            recipient_jid=str(data.get("recipient_jid", "")),
            room_jid=str(data.get("room_jid", "")),
            nick=str(data.get("nick", "")),
            prompt=str(data.get("prompt", "")),
            result=str(data.get("result", "")),
            created_at=str(data.get("created_at", "")),
            delivered_at=str(data["delivered_at"]) if data.get("delivered_at") else None,
        )

    @property
    def text(self) -> str:
        return (self.result or self.prompt).strip()


@dataclass
class MissedReminderStore:
    path: Path
    items: list[MissedReminder] = field(default_factory=list)

    def load(self) -> MissedReminderStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt missed reminder state at %s", self.path)
            return self
        entries: list[MissedReminder] = []
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict):
                continue
            try:
                entries.append(MissedReminder.from_dict(entry))
            except Exception:  # noqa: BLE001 - skip corrupt entry
                continue
        self.items = entries
        self.prune()
        return self

    def add(
        self,
        *,
        task_id: str,
        channel: str,
        recipient_jid: str,
        room_jid: str = "",
        nick: str = "",
        prompt: str = "",
        result: str = "",
        now: datetime | None = None,
    ) -> MissedReminder | None:
        timestamp = now or datetime.now(UTC)
        recipient = recipient_jid.strip()
        if not recipient:
            return None
        if any(
            item.delivered_at is None
            and item.task_id == task_id
            and item.channel == channel
            and item.recipient_jid.lower() == recipient.lower()
            and item.room_jid.lower() == room_jid.lower()
            for item in self.items
        ):
            return None
        item = MissedReminder(
            id=uuid.uuid4().hex,
            task_id=task_id,
            channel=channel,
            recipient_jid=recipient,
            room_jid=room_jid.strip(),
            nick=nick.strip(),
            prompt=prompt.strip()[:MAX_TEXT_CHARS],
            result=result.strip()[:MAX_TEXT_CHARS],
            created_at=timestamp.isoformat(),
        )
        self.items.append(item)
        self.prune(now=timestamp)
        self._flush()
        return item

    def pending_dm(self, jid: str) -> list[MissedReminder]:
        target = bare_jid(jid)
        return [
            item
            for item in self.items
            if item.delivered_at is None
            and item.channel == "dm"
            and bare_jid(item.recipient_jid) == target
        ]

    def pending_room(self, room_jid: str, *, jid: str = "", nick: str = "") -> list[MissedReminder]:
        room = room_jid.strip().lower()
        raw_jid = jid.strip().lower()
        target = "" if raw_jid.startswith(room + "/") else bare_jid(jid)
        wanted_nick = nick.strip().lower()
        pending: list[MissedReminder] = []
        for item in self.items:
            if item.delivered_at is not None or item.channel != "room":
                continue
            if item.room_jid.strip().lower() != room:
                continue
            if target and bare_jid(item.recipient_jid) == target:
                pending.append(item)
                continue
            if wanted_nick and item.nick.strip().lower() == wanted_nick:
                pending.append(item)
        return pending

    def pending_room_pm(self, room_jid: str, *, nick: str) -> list[MissedReminder]:
        room = room_jid.strip().lower()
        wanted_nick = nick.strip().lower()
        if not wanted_nick:
            return []
        return [
            item
            for item in self.items
            if item.delivered_at is None
            and item.channel == "room_pm"
            and item.room_jid.strip().lower() == room
            and item.nick.strip().lower() == wanted_nick
        ]

    def mark_delivered(self, ids: list[str], now: datetime | None = None) -> None:
        if not ids:
            return
        stamp = (now or datetime.now(UTC)).isoformat()
        wanted = set(ids)
        self.items = [
            MissedReminder(
                id=item.id,
                task_id=item.task_id,
                channel=item.channel,
                recipient_jid=item.recipient_jid,
                room_jid=item.room_jid,
                nick=item.nick,
                prompt=item.prompt,
                result=item.result,
                created_at=item.created_at,
                delivered_at=stamp if item.id in wanted else item.delivered_at,
            )
            for item in self.items
        ]
        self._flush()

    def prune(self, now: datetime | None = None) -> None:
        current = now or datetime.now(UTC)
        cutoff = current - TTL
        kept: list[MissedReminder] = []
        for item in self.items:
            try:
                created = datetime.fromisoformat(item.created_at)
            except ValueError:
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if created >= cutoff:
                kept.append(item)
        groups: dict[tuple[str, str, str], list[MissedReminder]] = {}
        for item in kept:
            key = (item.channel, item.recipient_jid.lower(), item.room_jid.lower())
            groups.setdefault(key, []).append(item)
        limited: list[MissedReminder] = []
        for group in groups.values():
            limited.extend(group[-MAX_PER_RECIPIENT:])
        self.items = limited

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps([item.to_dict() for item in self.items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)
