"""SQLite-backed structured long-term memory."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from agent.memory.store import MemoryEntry, parse_memory_text
from agent.storage.db import Database


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SQLiteMemoryStore:
    def __init__(self, database: Database) -> None:
        self.db = database
        self.db.initialize()

    def add_entry(
        self,
        key: str,
        content: str,
        *,
        category: str = "",
        source: str = "",
    ) -> None:
        now = _now()
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO memory_entries "
                "(id, scope, category, content, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, key, category, content, source, now, now),
            )
            connection.commit()

    def append(self, key: str, content: str) -> None:
        entries = parse_memory_text(content)
        if not entries and content.strip():
            entries = [MemoryEntry(content=content.strip())]
        for entry in entries:
            self.add_entry(
                key,
                entry.content,
                category=entry.category,
                source=entry.source or "append",
            )

    def write(self, key: str, content: str) -> None:
        entries = parse_memory_text(content)
        if not entries and content.strip():
            entries = [MemoryEntry(content=content.strip())]
        base = datetime.now(UTC)
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM memory_entries WHERE scope = ?", (key,))
            for index, entry in enumerate(entries):
                created = (base + timedelta(microseconds=index)).isoformat()
                connection.execute(
                    "INSERT INTO memory_entries "
                    "(id, scope, category, content, source, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        uuid.uuid4().hex,
                        key,
                        entry.category,
                        entry.content,
                        entry.source or "import",
                        created,
                        created,
                    ),
                )
            connection.commit()

    def read(self, key: str) -> str:
        return self.export_markdown(key)

    def export_markdown(self, key: str) -> str:
        entries = self._select(key, limit=None)
        return "\n".join(entry.to_markdown() for entry in entries)

    def recent(self, key: str, limit: int = 50) -> list[MemoryEntry]:
        return self._select(key, limit=max(1, limit))

    def search(self, key: str, query: str, limit: int = 50) -> list[MemoryEntry]:
        pattern = f"%{_escape_like(query)}%"
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT content, category, source, created_at, updated_at, pinned "
                "FROM memory_entries "
                "WHERE scope = ? AND deleted_at IS NULL "
                "AND (content LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\') "
                "ORDER BY pinned DESC, updated_at DESC, id DESC LIMIT ?",
                (key, pattern, pattern, max(1, limit)),
            ).fetchall()
        return [_row_to_entry(row) for row in rows]

    def clear(self, key: str) -> None:
        with self.db.connect() as connection:
            connection.execute("DELETE FROM memory_entries WHERE scope = ?", (key,))
            connection.commit()

    def _select(self, key: str, *, limit: int | None) -> list[MemoryEntry]:
        sql = (
            "SELECT content, category, source, created_at, updated_at, pinned "
            "FROM memory_entries WHERE scope = ? AND deleted_at IS NULL "
            "ORDER BY pinned DESC, updated_at DESC, id DESC"
        )
        params: tuple[object, ...] = (key,)
        if limit is not None:
            sql += " LIMIT ?"
            params = (key, max(1, limit))
        with self.db.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [_row_to_entry(row) for row in rows]


def _row_to_entry(row: tuple[object, ...]) -> MemoryEntry:
    return MemoryEntry(
        content=str(row[0]),
        category=str(row[1] or ""),
        source=str(row[2] or ""),
        created_at=str(row[3] or ""),
        updated_at=str(row[4] or ""),
        pinned=bool(row[5]),
    )
