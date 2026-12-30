"""SQLite-backed raw conversation archive."""

from __future__ import annotations

from datetime import UTC, datetime

from agent.memory.archive import ArchiveMessage, archive_dedupe_key, normalize_timestamp
from agent.storage.db import Database


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SQLiteArchiveStore:
    def __init__(self, database: Database) -> None:
        self.db = database
        self.db.initialize()

    def add(self, message: ArchiveMessage) -> bool:
        return self.add_many([message]) > 0

    def add_many(self, messages: list[ArchiveMessage]) -> int:
        added = 0
        now = datetime.now(UTC).isoformat()
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for message in messages:
                key = message.dedupe_key or archive_dedupe_key(
                    message_id=message.message_id,
                    stanza_id=message.stanza_id,
                    archive_id=message.archive_id,
                    timestamp=message.timestamp,
                    sender=message.sender,
                    role=message.role,
                    body=message.body,
                )
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO archive_messages "
                    "(id, scope, timestamp, sender, role, body, source, message_id, "
                    "stanza_id, archive_id, dedupe_key, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        message.id,
                        message.scope,
                        normalize_timestamp(message.timestamp),
                        message.sender,
                        message.role,
                        message.body,
                        message.source,
                        message.message_id,
                        message.stanza_id,
                        message.archive_id,
                        key,
                        message.created_at or now,
                    ),
                )
                added += max(0, int(cursor.rowcount or 0))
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
        if str(order).lower() != "desc":
            items.reverse()
        return items

    def recent(self, scope: str, limit: int = 50) -> list[ArchiveMessage]:
        return self.search(scope, limit=limit)

    def bounds(self, scope: str) -> tuple[str, str] | None:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT MIN(timestamp), MAX(timestamp) FROM archive_messages WHERE scope = ?",
                (scope,),
            ).fetchone()
        if not row or row[0] is None or row[1] is None:
            return None
        return str(row[0]), str(row[1])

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
