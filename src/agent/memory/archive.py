"""Local raw conversation archive with per-scope isolation."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from agent.errors import StorageError


def _now() -> str:
    return datetime.now(UTC).isoformat()


def normalize_timestamp(value: str) -> str:
    """Normalise ISO-8601 timestamps to UTC for reliable sorting/filtering."""
    raw = str(value or "").strip()
    if not raw:
        return _now()
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def timestamp_key(value: str) -> float:
    raw = str(value or "").strip()
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def archive_dedupe_key(
    *,
    message_id: str = "",
    stanza_id: str = "",
    archive_id: str = "",
    timestamp: str = "",
    sender: str = "",
    role: str = "",
    body: str = "",
) -> str:
    for prefix, value in (
        ("mid", message_id),
        ("sid", stanza_id),
        ("aid", archive_id),
    ):
        cleaned = str(value or "").strip().strip("<>").lower()
        if cleaned:
            return f"{prefix}:{cleaned}"
    stamp = str(timestamp or "").strip()[:16]
    digest = hashlib.sha256(
        f"{stamp}|{sender}|{role}|{body}".encode("utf-8", errors="replace")
    ).hexdigest()
    return f"hash:{digest}"


@dataclass(frozen=True)
class ArchiveMessage:
    scope: str
    timestamp: str
    sender: str = ""
    role: str = ""
    body: str = ""
    source: str = "live"
    message_id: str = ""
    stanza_id: str = ""
    archive_id: str = ""
    dedupe_key: str = ""
    created_at: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "scope": self.scope,
            "timestamp": self.timestamp,
            "sender": self.sender,
            "role": self.role,
            "body": self.body,
            "source": self.source,
            "message_id": self.message_id,
            "stanza_id": self.stanza_id,
            "archive_id": self.archive_id,
            "dedupe_key": self.dedupe_key,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArchiveMessage:
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex),
            scope=str(data["scope"]),
            timestamp=str(data["timestamp"]),
            sender=str(data.get("sender", "")),
            role=str(data.get("role", "")),
            body=str(data.get("body", "")),
            source=str(data.get("source", "live")),
            message_id=str(data.get("message_id", "")),
            stanza_id=str(data.get("stanza_id", "")),
            archive_id=str(data.get("archive_id", "")),
            dedupe_key=str(data.get("dedupe_key", "")),
            created_at=str(data.get("created_at", "")),
        )


class ArchiveStore(Protocol):
    def add(self, message: ArchiveMessage) -> bool: ...

    def add_many(self, messages: list[ArchiveMessage]) -> int: ...

    def search(
        self,
        scope: str,
        query: str = "",
        *,
        since: str = "",
        until: str = "",
        sender: str = "",
        limit: int = 50,
        order: str = "asc",
    ) -> list[ArchiveMessage]: ...

    def recent(self, scope: str, limit: int = 50) -> list[ArchiveMessage]: ...

    def clear(self, scope: str) -> None: ...

    def count(self, scope: str) -> int: ...

    def bounds(self, scope: str) -> tuple[str, str] | None: ...


class FilesystemArchiveStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, scope: str) -> Path:
        candidate = (self.root / scope / "archive.jsonl").resolve()
        if not candidate.is_relative_to(self.root):
            raise StorageError(f"Archive scope escapes the data directory: {scope!r}")
        return candidate

    def _load(self, scope: str) -> list[ArchiveMessage]:
        path = self._path(scope)
        if not path.is_file():
            return []
        result: list[ArchiveMessage] = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    try:
                        result.append(ArchiveMessage.from_dict(data))
                    except Exception:  # noqa: BLE001 - skip corrupt archive row
                        continue
        except OSError:
            return []
        return result

    def _write(self, scope: str, messages: list[ArchiveMessage]) -> None:
        path = self._path(scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        body = "\n".join(json.dumps(item.to_dict(), ensure_ascii=False) for item in messages)
        if body:
            body += "\n"
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(path)

    def add(self, message: ArchiveMessage) -> bool:
        return self.add_many([message]) > 0

    def add_many(self, messages: list[ArchiveMessage]) -> int:
        by_scope: dict[str, list[ArchiveMessage]] = {}
        for message in messages:
            by_scope.setdefault(message.scope, []).append(message)
        added = 0
        for scope, incoming in by_scope.items():
            existing = self._load(scope)
            seen = {item.dedupe_key for item in existing if item.dedupe_key}
            changed = False
            for message in incoming:
                key = message.dedupe_key or archive_dedupe_key(
                    message_id=message.message_id,
                    stanza_id=message.stanza_id,
                    archive_id=message.archive_id,
                    timestamp=message.timestamp,
                    sender=message.sender,
                    role=message.role,
                    body=message.body,
                )
                if key in seen:
                    continue
                normalized = ArchiveMessage(
                    **{
                        **message.to_dict(),
                        "dedupe_key": key,
                        "created_at": message.created_at or _now(),
                    }
                )
                existing.append(normalized)
                seen.add(key)
                added += 1
                changed = True
            if changed:
                existing.sort(key=lambda item: timestamp_key(item.timestamp))
                self._write(scope, existing)
        return added

    def search(
        self,
        scope: str,
        query: str = "",
        *,
        since: str = "",
        until: str = "",
        sender: str = "",
        limit: int = 50,
        order: str = "asc",
    ) -> list[ArchiveMessage]:
        needle = query.strip().casefold()
        sender_needle = sender.strip().casefold()
        items: list[ArchiveMessage] = []
        for item in self._load(scope):
            if since and timestamp_key(item.timestamp) < timestamp_key(since):
                continue
            if until and timestamp_key(item.timestamp) > timestamp_key(until):
                continue
            if sender_needle and sender_needle not in item.sender.casefold():
                continue
            if needle and needle not in f"{item.sender}\n{item.body}".casefold():
                continue
            items.append(item)
        descending = str(order).lower() == "desc"
        items.sort(key=lambda item: timestamp_key(item.timestamp), reverse=descending)
        count = max(1, limit)
        if descending:
            return items[:count]
        return items[-count:]

    def recent(self, scope: str, limit: int = 50) -> list[ArchiveMessage]:
        return self.search(scope, limit=limit)

    def bounds(self, scope: str) -> tuple[str, str] | None:
        items = self._load(scope)
        if not items:
            return None
        ordered = sorted(items, key=lambda item: timestamp_key(item.timestamp))
        return ordered[0].timestamp, ordered[-1].timestamp

    def clear(self, scope: str) -> None:
        self._write(scope, [])

    def count(self, scope: str) -> int:
        return len(self._load(scope))
