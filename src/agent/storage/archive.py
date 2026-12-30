"""SQLite-backed raw conversation archive."""

from __future__ import annotations

from datetime import UTC, datetime

from agent.memory.archive import (
    ArchiveMessage,
    archive_dedupe_key,
    dedupe_archive_messages,
    normalize_timestamp,
    same_archive_message,
)
from agent.storage.db import Database


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SQLiteArchiveStore:
    def __init__(self, database: Database) -> None:
        self.db = database
        self.db.initialize()

    def add(self, message: ArchiveMessage) -> bool:
        return self.add_many([message]) > 0

    def add_many(self, messages: list[ArchiveMessage], *, merge_live: bool = False) -> int:
        added = 0
        now = datetime.now(UTC).isoformat()
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for message in messages:
                existing_rows = connection.execute(
                    "SELECT id, scope, timestamp, sender, role, body, source, message_id, "
                    "stanza_id, archive_id, dedupe_key, created_at FROM archive_messages "
                    "WHERE scope = ?",
                    (message.scope,),
                ).fetchall()
                existing = [
                    ArchiveMessage(
                        id=str(row[0]),
                        scope=str(row[1]),
                        timestamp=str(row[2]),
                        sender=str(row[3]),
                        role=str(row[4]),
                        body=str(row[5]),
                        source=str(row[6]),
                        message_id=str(row[7]),
                        stanza_id=str(row[8]),
                        archive_id=str(row[9]),
                        dedupe_key=str(row[10]),
                        created_at=str(row[11]),
                    )
                    for row in existing_rows
                ]
                key = message.dedupe_key or archive_dedupe_key(
                    message_id=message.message_id,
                    stanza_id=message.stanza_id,
                    archive_id=message.archive_id,
                    timestamp=message.timestamp,
                    sender=message.sender,
                    role=message.role,
                    body=message.body,
                )
                normalized = ArchiveMessage(
                    **{
                        **message.to_dict(),
                        "timestamp": normalize_timestamp(message.timestamp),
                        "source": message.source or "live",
                        "dedupe_key": key,
                        "created_at": message.created_at or now,
                    }
                )
                replaced_index = -1
                skip = False
                for index, item in enumerate(existing):
                    if normalized.dedupe_key and normalized.dedupe_key == item.dedupe_key:
                        skip = True
                        break
                    if same_archive_message(item, normalized):
                        if normalized.source == "mam" and item.source == "live" and merge_live:
                            replaced_index = index
                            break
                        if normalized.source == "live" and item.source == "mam":
                            skip = True
                            break
                        if merge_live and item.source == normalized.source == "live":
                            skip = True
                            break
                if skip:
                    continue
                if replaced_index >= 0:
                    old = existing[replaced_index]
                    connection.execute(
                        "UPDATE archive_messages SET id=?, timestamp=?, sender=?, role=?, "
                        "body=?, source=?, message_id=?, stanza_id=?, archive_id=?, "
                        "dedupe_key=?, created_at=? WHERE id = ?",
                        (
                            normalized.id,
                            normalized.timestamp,
                            normalized.sender,
                            normalized.role,
                            normalized.body,
                            normalized.source,
                            normalized.message_id,
                            normalized.stanza_id,
                            normalized.archive_id,
                            normalized.dedupe_key,
                            normalized.created_at,
                            old.id,
                        ),
                    )
                    continue
                try:
                    cursor = connection.execute(
                        "INSERT OR IGNORE INTO archive_messages "
                        "(id, scope, timestamp, sender, role, body, source, message_id, "
                        "stanza_id, archive_id, dedupe_key, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            normalized.id,
                            normalized.scope,
                            normalized.timestamp,
                            normalized.sender,
                            normalized.role,
                            normalized.body,
                            normalized.source,
                            normalized.message_id,
                            normalized.stanza_id,
                            normalized.archive_id,
                            normalized.dedupe_key,
                            normalized.created_at,
                        ),
                    )
                    added += max(0, int(cursor.rowcount or 0))
                except Exception:  # noqa: BLE001 - unique constraint race
                    continue
            connection.commit()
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
        clauses = ["scope = ?"]
        params: list[object] = [scope]
        if since:
            clauses.append("timestamp >= ?")
            params.append(since)
        if until:
            clauses.append("timestamp <= ?")
            params.append(until)
        if sender.strip():
            clauses.append("sender LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(sender.strip())}%")
        if query.strip():
            pattern = f"%{_escape_like(query.strip())}%"
            clauses.append("(body LIKE ? ESCAPE '\\' OR sender LIKE ? ESCAPE '\\')")
            params.extend([pattern, pattern])
        params.append(max(1, limit))
        direction = "DESC" if str(order).lower() == "desc" else "ASC"
        sql = (
            "SELECT id, scope, timestamp, sender, role, body, source, message_id, "
            "stanza_id, archive_id, dedupe_key, created_at FROM archive_messages "
            "WHERE "
            + " AND ".join(clauses)
            + f" ORDER BY timestamp {direction}, id {direction} LIMIT ?"
        )
        with self.db.connect() as connection:
            rows = connection.execute(sql, tuple(params)).fetchall()
        items = [
            ArchiveMessage(
                id=str(row[0]),
                scope=str(row[1]),
                timestamp=str(row[2]),
                sender=str(row[3]),
                role=str(row[4]),
                body=str(row[5]),
                source=str(row[6]),
                message_id=str(row[7]),
                stanza_id=str(row[8]),
                archive_id=str(row[9]),
                dedupe_key=str(row[10]),
                created_at=str(row[11]),
            )
            for row in rows
        ]
        return items

    def recent(self, scope: str, limit: int = 50) -> list[ArchiveMessage]:
        return list(reversed(self.search(scope, limit=limit, order="desc")))

    def bounds(self, scope: str) -> tuple[str, str] | None:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT MIN(timestamp), MAX(timestamp) FROM archive_messages WHERE scope = ?",
                (scope,),
            ).fetchone()
        if not row or row[0] is None or row[1] is None:
            return None
        return str(row[0]), str(row[1])

    def delete_ids(self, scope: str, ids: list[str]) -> int:
        wanted = [str(item) for item in ids if str(item)]
        if not wanted:
            return 0
        placeholders = ",".join("?" for _ in wanted)
        with self.db.connect() as connection:
            cursor = connection.execute(
                f"DELETE FROM archive_messages WHERE scope = ? AND id IN ({placeholders})",
                (scope, *wanted),
            )
            connection.commit()
        return max(0, int(cursor.rowcount or 0))

    def dedupe_all(self) -> int:
        removed = 0
        with self.db.connect() as connection:
            scopes = [
                str(row[0])
                for row in connection.execute(
                    "SELECT DISTINCT scope FROM archive_messages"
                ).fetchall()
            ]
        for scope in scopes:
            with self.db.connect() as connection:
                rows = connection.execute(
                    "SELECT id, scope, timestamp, sender, role, body, source, message_id, "
                    "stanza_id, archive_id, dedupe_key, created_at FROM archive_messages "
                    "WHERE scope = ? ORDER BY timestamp ASC, id ASC",
                    (scope,),
                ).fetchall()
            existing = [
                ArchiveMessage(
                    id=str(row[0]),
                    scope=str(row[1]),
                    timestamp=str(row[2]),
                    sender=str(row[3]),
                    role=str(row[4]),
                    body=str(row[5]),
                    source=str(row[6]),
                    message_id=str(row[7]),
                    stanza_id=str(row[8]),
                    archive_id=str(row[9]),
                    dedupe_key=str(row[10]),
                    created_at=str(row[11]),
                )
                for row in rows
            ]
            merged, dropped = dedupe_archive_messages(existing)
            removed += dropped
            if dropped:
                with self.db.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute("DELETE FROM archive_messages WHERE scope = ?", (scope,))
                    for item in merged:
                        connection.execute(
                            "INSERT INTO archive_messages "
                            "(id, scope, timestamp, sender, role, body, source, message_id, "
                            "stanza_id, archive_id, dedupe_key, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                item.id,
                                item.scope,
                                normalize_timestamp(item.timestamp),
                                item.sender,
                                item.role,
                                item.body,
                                item.source or "live",
                                item.message_id,
                                item.stanza_id,
                                item.archive_id,
                                item.dedupe_key,
                                item.created_at,
                            ),
                        )
                    connection.commit()
        return removed

    def clear(self, scope: str) -> None:
        with self.db.connect() as connection:
            connection.execute("DELETE FROM archive_messages WHERE scope = ?", (scope,))
            connection.commit()

    def count(self, scope: str) -> int:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM archive_messages WHERE scope = ?", (scope,)
            ).fetchone()
        return int(row[0]) if row else 0
