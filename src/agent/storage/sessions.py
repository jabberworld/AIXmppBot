"""SQLite-backed session transcripts."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from agent.errors import StorageError
from agent.memory.session import SessionEvent
from agent.storage.db import Database


class SQLiteSessionStore:
    def __init__(self, database: Database) -> None:
        self.db = database
        self.db.initialize()

    def append(self, scope: str, event: SessionEvent) -> None:
        payload = json.dumps(event.model_dump(exclude_none=True), ensure_ascii=False)
        now = event.timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM session_events WHERE scope = ?",
                (scope,),
            ).fetchone()
            seq = int(row[0]) if row else 1
            connection.execute(
                "INSERT INTO session_events (id, scope, seq, timestamp, payload_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, scope, seq, now, payload),
            )
            connection.commit()

    def load(self, scope: str) -> list[SessionEvent]:
        events, skipped = self.load_lenient(scope)
        if skipped:
            raise StorageError(f"Corrupt session event(s) in scope {scope!r}")
        return events

    def load_lenient(self, scope: str) -> tuple[list[SessionEvent], int]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM session_events WHERE scope = ? ORDER BY seq",
                (scope,),
            ).fetchall()
        events: list[SessionEvent] = []
        skipped = 0
        for (payload,) in rows:
            try:
                data = json.loads(str(payload))
                if not isinstance(data, dict):
                    raise ValueError
                events.append(SessionEvent.model_validate(data))
            except (json.JSONDecodeError, ValueError, TypeError):
                skipped += 1
        return events, skipped

    def clear(self, scope: str) -> None:
        with self.db.connect() as connection:
            connection.execute("DELETE FROM session_events WHERE scope = ?", (scope,))
            connection.commit()

    def replace(self, scope: str, events: list[SessionEvent]) -> None:
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM session_events WHERE scope = ?", (scope,))
            for seq, event in enumerate(events, start=1):
                payload = json.dumps(event.model_dump(exclude_none=True), ensure_ascii=False)
                timestamp = event.timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                connection.execute(
                    "INSERT INTO session_events (id, scope, seq, timestamp, payload_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (uuid.uuid4().hex, scope, seq, timestamp, payload),
                )
            connection.commit()
