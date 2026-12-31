"""Local raw conversation archive with per-scope isolation."""

from __future__ import annotations

import hashlib
import json
import re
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
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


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


def dedupe_sender(scope: str, sender: str) -> str:
    value = str(sender or "").strip().lower()
    if scope.startswith("users/"):
        return value.split("/", 1)[0]
    if "/" in value:
        return value.rsplit("/", 1)[-1]
    return value


def normalize_dedupe_body(value: str) -> str:
    """Normalize Markdown/plain bodies for live-MAM duplicate matching."""
    from agent.xmpp.markup import markdown_to_markup

    plain = markdown_to_markup(str(value or "")).body
    return " ".join(plain.split()).casefold()


def same_archive_message(
    a: ArchiveMessage,
    b: ArchiveMessage,
    *,
    window_seconds: float = 5.0,
) -> bool:
    if a.scope != b.scope or a.role != b.role:
        return False
    if normalize_dedupe_body(a.body) != normalize_dedupe_body(b.body):
        return False
    if dedupe_sender(a.scope, a.sender) != dedupe_sender(b.scope, b.sender):
        return False
    return abs(timestamp_key(a.timestamp) - timestamp_key(b.timestamp)) <= window_seconds


def merge_live_mam(live: ArchiveMessage, mam: ArchiveMessage) -> ArchiveMessage:
    """Keep the richer live Markdown body/timestamp while adopting MAM IDs."""
    return ArchiveMessage(
        id=live.id,
        scope=live.scope,
        timestamp=normalize_timestamp(live.timestamp),
        sender=live.sender,
        role=live.role,
        body=live.body,
        source="mam",
        message_id=mam.message_id or live.message_id,
        stanza_id=mam.stanza_id or live.stanza_id,
        archive_id=mam.archive_id or live.archive_id,
        dedupe_key=mam.dedupe_key
        or live.dedupe_key
        or archive_dedupe_key(
            message_id=mam.message_id or live.message_id,
            stanza_id=mam.stanza_id or live.stanza_id,
            archive_id=mam.archive_id or live.archive_id,
            timestamp=live.timestamp,
            sender=live.sender,
            role=live.role,
            body=live.body,
        ),
        created_at=live.created_at or mam.created_at,
    )


@dataclass
class ArchiveWriteReport:
    added_ids: list[str] = field(default_factory=list)
    merged_ids: list[str] = field(default_factory=list)
    duplicate_ids: list[str] = field(default_factory=list)

    @property
    def added(self) -> int:
        return len(self.added_ids)


_TAG_RE = re.compile(r"[\s\-]+")


def query_tokens(query: str) -> tuple[str, ...]:
    return tuple(token for token in _TAG_RE.split(str(query or "").casefold()) if token)


def message_has_all_tokens(message: ArchiveMessage, query: str) -> bool:
    tokens = query_tokens(query)
    if not tokens:
        return True
    haystack = f"{message.sender}\n{message.body}".casefold()
    return all(token in haystack for token in tokens)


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
            timestamp=normalize_timestamp(str(data["timestamp"])),
            sender=str(data.get("sender", "")),
            role=str(data.get("role", "")),
            body=str(data.get("body", "")),
            source=str(data.get("source", "") or "live"),
            message_id=str(data.get("message_id", "")),
            stanza_id=str(data.get("stanza_id", "")),
            archive_id=str(data.get("archive_id", "")),
            dedupe_key=str(data.get("dedupe_key", "")),
            created_at=str(data.get("created_at", "")),
        )


def dedupe_archive_messages(
    messages: list[ArchiveMessage],
) -> tuple[list[ArchiveMessage], int]:
    """Merge duplicate live/MAM rows, preferring MAM copies."""
    normalized: list[ArchiveMessage] = []
    for item in messages:
        key = item.dedupe_key or archive_dedupe_key(
            message_id=item.message_id,
            stanza_id=item.stanza_id,
            archive_id=item.archive_id,
            timestamp=item.timestamp,
            sender=item.sender,
            role=item.role,
            body=item.body,
        )
        normalized.append(
            ArchiveMessage(
                **{
                    **item.to_dict(),
                    "timestamp": normalize_timestamp(item.timestamp),
                    "source": item.source or "live",
                    "dedupe_key": key,
                }
            )
        )
    merged: list[ArchiveMessage] = []
    for item in normalized:
        duplicate = False
        replacement_index: int | None = None
        for index, existing in enumerate(merged):
            if item.dedupe_key and item.dedupe_key == existing.dedupe_key:
                duplicate = True
                break
            if same_archive_message(existing, item):
                if {existing.source, item.source} == {"live", "mam"}:
                    if item.source == "mam":
                        replacement_index = index
                    else:
                        duplicate = True
                    break
        if duplicate:
            continue
        if replacement_index is not None:
            merged[replacement_index] = merge_live_mam(merged[replacement_index], item)
        else:
            merged.append(item)
    merged.sort(key=lambda item: timestamp_key(item.timestamp))
    return merged, len(normalized) - len(merged)


class ArchiveStore(Protocol):
    def add(self, message: ArchiveMessage) -> bool: ...

    def add_many(self, messages: list[ArchiveMessage], *, merge_live: bool = False) -> int: ...

    def add_many_report(
        self, messages: list[ArchiveMessage], *, merge_live: bool = False
    ) -> ArchiveWriteReport: ...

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

    def delete_ids(self, scope: str, ids: list[str]) -> int: ...

    def dedupe_all(self, *, dry_run: bool = False) -> int: ...

    def duplicate_plan(self) -> list[str]: ...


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

    @staticmethod
    def _normalize_message(message: ArchiveMessage, key: str) -> ArchiveMessage:
        return ArchiveMessage(
            **{
                **message.to_dict(),
                "timestamp": normalize_timestamp(message.timestamp),
                "source": message.source or "live",
                "dedupe_key": key,
                "created_at": message.created_at or _now(),
            }
        )

    def add_many(self, messages: list[ArchiveMessage], *, merge_live: bool = False) -> int:
        return self.add_many_report(messages, merge_live=merge_live).added

    def add_many_report(
        self, messages: list[ArchiveMessage], *, merge_live: bool = False
    ) -> ArchiveWriteReport:
        report = ArchiveWriteReport()
        by_scope: dict[str, list[ArchiveMessage]] = {}
        for message in messages:
            by_scope.setdefault(message.scope, []).append(message)
        for scope, incoming in by_scope.items():
            existing = self._load(scope)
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
                normalized = self._normalize_message(message, key)
                duplicate = False
                merged_index: int | None = None
                for index, item in enumerate(existing):
                    if normalized.dedupe_key and normalized.dedupe_key == item.dedupe_key:
                        duplicate = True
                        report.duplicate_ids.append(normalized.id)
                        break
                    if same_archive_message(item, normalized):
                        if normalized.source == "mam" and item.source == "live" and merge_live:
                            merged_index = index
                            break
                        if normalized.source == "live" and item.source == "mam":
                            duplicate = True
                            report.duplicate_ids.append(normalized.id)
                            break
                if duplicate:
                    continue
                if merged_index is not None:
                    old_live = existing[merged_index]
                    combined = merge_live_mam(old_live, normalized)
                    existing[merged_index] = combined
                    report.merged_ids.append(combined.id)
                    changed = True
                    continue
                existing.append(normalized)
                report.added_ids.append(normalized.id)
                changed = True
            if changed:
                existing.sort(key=lambda item: timestamp_key(item.timestamp))
                self._write(scope, existing)
        return report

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
        return items[: max(1, limit)]

    def recent(self, scope: str, limit: int = 50) -> list[ArchiveMessage]:
        return list(reversed(self.search(scope, limit=limit, order="desc")))

    def bounds(self, scope: str) -> tuple[str, str] | None:
        items = self._load(scope)
        if not items:
            return None
        ordered = sorted(items, key=lambda item: timestamp_key(item.timestamp))
        return ordered[0].timestamp, ordered[-1].timestamp

    def delete_ids(self, scope: str, ids: list[str]) -> int:
        wanted = {str(item) for item in ids if str(item)}
        if not wanted:
            return 0
        existing = self._load(scope)
        remaining = [item for item in existing if item.id not in wanted]
        if len(remaining) == len(existing):
            return 0
        self._write(scope, remaining)
        return len(existing) - len(remaining)

    def duplicate_plan(self) -> list[str]:
        lines: list[str] = []
        scopes = {
            str(path.parent.relative_to(self.root))
            for path in self.root.rglob("archive.jsonl")
            if path.is_file()
        }
        for scope in sorted(scopes):
            items = self._load(scope)
            seen: list[ArchiveMessage] = []
            for item in items:
                duplicate = any(
                    (item.dedupe_key and item.dedupe_key == other.dedupe_key)
                    or (
                        {item.source, other.source} == {"live", "mam"}
                        and same_archive_message(other, item)
                    )
                    for other in seen
                )
                if duplicate:
                    lines.append(f"{scope}: {item.timestamp} {item.sender} {item.body[:60]!r}")
                else:
                    seen.append(item)
        return lines

    def dedupe_all(self, *, dry_run: bool = False) -> int:
        if dry_run:
            return len(self.duplicate_plan())
        removed = 0
        scopes = {
            str(path.parent.relative_to(self.root))
            for path in self.root.rglob("archive.jsonl")
            if path.is_file()
        }
        for scope in sorted(scopes):
            existing = self._load(scope)
            if not existing:
                continue
            merged, dropped = dedupe_archive_messages(existing)
            if dropped:
                removed += dropped
                self._write(scope, merged)
        return removed

    def clear(self, scope: str) -> None:
        self._write(scope, [])

    def count(self, scope: str) -> int:
        return len(self._load(scope))
