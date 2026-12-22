"""Dynamic scheduled-task definitions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent.config.models import TaskConfig
from agent.storage.db import Database


@dataclass(frozen=True)
class StoredTask:
    task: TaskConfig
    owner_scope: str
    owner_jid: str
    created_at: str
    owner_key: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "task": self.task.model_dump(),
            "owner_scope": self.owner_scope,
            "owner_jid": self.owner_jid,
            "created_at": self.created_at,
            "owner_key": self.owner_key,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> StoredTask:
        return cls(
            task=TaskConfig.model_validate(data["task"]),
            owner_scope=str(data.get("owner_scope", "")),
            owner_jid=str(data.get("owner_jid", "")),
            created_at=str(data.get("created_at", "")),
            owner_key=str(data.get("owner_key", "") or ""),
        )


class TaskDefinitionStore(Protocol):
    def load(self) -> list[StoredTask]: ...

    def add(self, stored: StoredTask) -> None: ...

    def delete(self, task_id: str) -> bool: ...


class FilesystemTaskDefinitionStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[StoredTask]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        if not isinstance(raw, list):
            return []
        tasks: list[StoredTask] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            try:
                tasks.append(StoredTask.from_dict(entry))
            except Exception:  # noqa: BLE001 - skip corrupt persisted task
                continue
        return tasks

    def add(self, stored: StoredTask) -> None:
        tasks = [task for task in self.load() if task.task.id != stored.task.id]
        tasks.append(stored)
        self._save(tasks)

    def delete(self, task_id: str) -> bool:
        tasks = self.load()
        kept = [task for task in tasks if task.task.id != task_id]
        if len(kept) == len(tasks):
            return False
        self._save(kept)
        return True

    def _save(self, tasks: list[StoredTask]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps([task.to_dict() for task in tasks], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)


class SQLiteTaskDefinitionStore:
    def __init__(self, database: Database) -> None:
        self.db = database
        self.db.initialize()

    def load(self) -> list[StoredTask]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT id, owner_scope, owner_jid, target_jid, room_jid, prompt, "
                "kind, schedule, interval_seconds, run_at, timezone, enabled, created_at, "
                "notify_if_away, notify_jid, notify_nick, pm_nick, pm_occupant_id, owner_key "
                "FROM scheduled_task_defs ORDER BY created_at, id"
            ).fetchall()
        tasks: list[StoredTask] = []
        for row in rows:
            try:
                task = TaskConfig(
                    id=str(row[0]),
                    jid=str(row[3] or ""),
                    room_jid=str(row[4] or ""),
                    prompt=str(row[5]),
                    schedule=str(row[7] or ""),
                    interval_seconds=int(str(row[8] or 0)),
                    run_at=str(row[9] or ""),
                    timezone=str(row[10] or ""),
                    enabled=bool(row[11]),
                    notify_if_away=bool(row[13]),
                    notify_jid=str(row[14] or ""),
                    notify_nick=str(row[15] or ""),
                    pm_nick=str(row[16] or ""),
                    pm_occupant_id=str(row[17] or ""),
                )
                tasks.append(
                    StoredTask(
                        task=task,
                        owner_scope=str(row[1]),
                        owner_jid=str(row[2]),
                        created_at=str(row[12]),
                        owner_key=str(row[18] or ""),
                    )
                )
            except Exception:  # noqa: BLE001 - skip corrupt row
                continue
        return tasks

    def add(self, stored: StoredTask) -> None:
        task = stored.task
        with self.db.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO scheduled_task_defs "
                "(id, owner_scope, owner_jid, target_jid, room_jid, prompt, kind, "
                "schedule, interval_seconds, run_at, timezone, enabled, created_at, "
                "notify_if_away, notify_jid, notify_nick, pm_nick, pm_occupant_id, owner_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task.id,
                    stored.owner_scope,
                    stored.owner_jid,
                    task.jid,
                    task.room_jid,
                    task.prompt,
                    _kind(task),
                    task.schedule,
                    task.interval_seconds,
                    task.run_at,
                    task.timezone,
                    1 if task.enabled else 0,
                    stored.created_at,
                    1 if task.notify_if_away else 0,
                    task.notify_jid,
                    task.notify_nick,
                    task.pm_nick,
                    task.pm_occupant_id,
                    stored.owner_key,
                ),
            )
            connection.commit()

    def delete(self, task_id: str) -> bool:
        with self.db.connect() as connection:
            cursor = connection.execute("DELETE FROM scheduled_task_defs WHERE id = ?", (task_id,))
            connection.commit()
            return bool(cursor.rowcount)


def _kind(task: TaskConfig) -> str:
    if task.schedule:
        return "cron"
    if task.interval_seconds > 0:
        return "interval"
    return "once"
