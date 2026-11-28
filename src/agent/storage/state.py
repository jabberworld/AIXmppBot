"""SQLite-backed operational state stores."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from agent.storage.db import Database


class SchedulerStateStore(Protocol):
    def load(self) -> dict[str, dict[str, object]]: ...

    def save(self, payload: dict[str, dict[str, object]]) -> None: ...


class DeferredStateStore(Protocol):
    def load(self) -> list[dict[str, object]]: ...

    def save(self, payload: list[dict[str, object]]) -> None: ...


class FilesystemSchedulerStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, dict[str, object]]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def save(self, payload: dict[str, dict[str, object]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)


class SQLiteSchedulerStore:
    def __init__(self, database: Database) -> None:
        self.db = database
        self.db.initialize()

    def load(self) -> dict[str, dict[str, object]]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT id, next_run, last_run, done FROM scheduler_tasks"
            ).fetchall()
        return {
            str(task_id): {
                "next_run": next_run,
                "last_run": last_run,
                "done": bool(done),
            }
            for task_id, next_run, last_run, done in rows
        }

    def save(self, payload: dict[str, dict[str, object]]) -> None:
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM scheduler_tasks")
            for task_id, entry in payload.items():
                connection.execute(
                    "INSERT INTO scheduler_tasks (id, next_run, last_run, done) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        task_id,
                        entry.get("next_run"),
                        entry.get("last_run"),
                        1 if entry.get("done") else 0,
                    ),
                )
            connection.commit()


class FilesystemDeferredStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[dict[str, object]]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        return [entry for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []

    def save(self, payload: list[dict[str, object]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)


class SQLiteDeferredStore:
    def __init__(self, database: Database) -> None:
        self.db = database
        self.db.initialize()

    def load(self) -> list[dict[str, object]]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT id, kind, payload, target_jid, room_jid, attempts, "
                "next_attempt_at, created_at, last_error FROM deferred_tasks "
                "ORDER BY created_at"
            ).fetchall()
        return [
            {
                "id": row[0],
                "kind": row[1],
                "payload": row[2],
                "target_jid": row[3],
                "room_jid": row[4],
                "attempts": int(str(row[5] or 0)),
                "next_attempt_at": row[6],
                "created_at": row[7],
                "last_error": row[8],
            }
            for row in rows
        ]

    def save(self, payload: list[dict[str, object]]) -> None:
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM deferred_tasks")
            for entry in payload:
                connection.execute(
                    "INSERT INTO deferred_tasks "
                    "(id, kind, payload, target_jid, room_jid, attempts, "
                    "next_attempt_at, created_at, last_error) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        entry.get("id"),
                        entry.get("kind"),
                        entry.get("payload"),
                        entry.get("target_jid", ""),
                        entry.get("room_jid", ""),
                        int(str(entry.get("attempts", 0) or 0)),
                        entry.get("next_attempt_at"),
                        entry.get("created_at"),
                        entry.get("last_error", ""),
                    ),
                )
            connection.commit()
