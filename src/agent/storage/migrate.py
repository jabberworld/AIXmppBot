"""One-time filesystem-to-SQLite migration."""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent.memory.archive import ArchiveMessage
from agent.memory.session import read_jsonl_lenient
from agent.memory.store import DataLayout
from agent.storage.archive import SQLiteArchiveStore
from agent.storage.db import Database
from agent.storage.memory import SQLiteMemoryStore
from agent.storage.sessions import SQLiteSessionStore
from agent.storage.state import (
    FilesystemDeferredStore,
    FilesystemSchedulerStore,
    SQLiteDeferredStore,
    SQLiteSchedulerStore,
)


@dataclass
class MigrationReport:
    backup: str = ""
    sessions: int = 0
    memory_entries: int = 0
    usage_rows: int = 0
    scheduler_tasks: int = 0
    deferred_tasks: int = 0
    archive_messages: int = 0

    def render(self) -> str:
        lines = [
            "Storage migration complete.",
            f"Backup: {self.backup or '(disabled)'}",
            f"Sessions imported: {self.sessions}",
            f"Memory entries imported: {self.memory_entries}",
            f"Usage rows imported: {self.usage_rows}",
            f"Scheduler tasks imported: {self.scheduler_tasks}",
            f"Deferred tasks imported: {self.deferred_tasks}",
            f"Archive messages imported: {self.archive_messages}",
        ]
        return "\n".join(lines)


def migrate_to_sqlite(
    data_dir: Path,
    database_path: Path,
    *,
    backup: bool = True,
) -> MigrationReport:
    layout = DataLayout(data_dir)
    report = MigrationReport()
    if backup and data_dir.is_dir():
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        target = data_dir.with_name(f"{data_dir.name}.backup-{stamp}")
        shutil.copytree(data_dir, target)
        report.backup = str(target)

    database = Database(database_path)
    database.initialize()
    sessions = SQLiteSessionStore(database)
    memory = SQLiteMemoryStore(database)
    archive = SQLiteArchiveStore(database)

    for path in sorted(layout.memory_dir.rglob("history.jsonl")):
        try:
            scope = str(path.parent.relative_to(layout.memory_dir))
        except ValueError:
            continue
        if sessions.load(scope):
            continue
        events, _ = read_jsonl_lenient(path)
        for event in events:
            sessions.append(scope, event)
        report.sessions += len(events)

    for path in sorted(layout.memory_dir.rglob("memory.md")):
        try:
            key = str(path.relative_to(layout.memory_dir))
        except ValueError:
            continue
        if memory.recent(key, limit=1):
            continue
        content = path.read_text(encoding="utf-8")
        entries = len([line for line in content.splitlines() if line.strip().startswith("- ")])
        memory.write(key, content)
        report.memory_entries += entries

    for path in sorted(layout.memory_dir.rglob("archive.jsonl")):
        try:
            scope = str(path.parent.relative_to(layout.memory_dir))
        except ValueError:
            continue
        messages: list[ArchiveMessage] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                if isinstance(raw, dict):
                    message = ArchiveMessage.from_dict(raw)
                    if message.scope == scope:
                        messages.append(message)
            except Exception:  # noqa: BLE001 - skip corrupt archive row
                continue
        if messages:
            report.archive_messages += archive.add_many(messages)

    source_usage = layout.state_dir / "usage.db"
    if source_usage.is_file() and source_usage.resolve() != database_path.resolve():
        report.usage_rows += _import_usage(source_usage, database)

    scheduler_path = layout.state_dir / "scheduler.json"
    if scheduler_path.is_file():
        scheduler_payload = FilesystemSchedulerStore(scheduler_path).load()
        SQLiteSchedulerStore(database).save(scheduler_payload)
        report.scheduler_tasks += len(scheduler_payload)

    deferred_path = layout.state_dir / "deferred.json"
    if deferred_path.is_file():
        deferred_payload = FilesystemDeferredStore(deferred_path).load()
        SQLiteDeferredStore(database).save(deferred_payload)
        report.deferred_tasks += len(deferred_payload)

    return report


def _import_usage(source: Path, database: Database) -> int:
    imported = 0
    source_connection = sqlite3.connect(str(source))
    try:
        columns = {
            str(row[1]) for row in source_connection.execute("PRAGMA table_info(usage)").fetchall()
        }
        cost_column = "cost_usd" if "cost_usd" in columns else "0 AS cost_usd"
        rows = source_connection.execute(
            f"SELECT day, scope, input_tokens, output_tokens, {cost_column} FROM usage"
        ).fetchall()
    except sqlite3.Error:
        return 0
    finally:
        source_connection.close()
    with database.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        for row in rows:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO usage "
                "(day, scope, input_tokens, output_tokens, cost_usd) VALUES (?, ?, ?, ?, ?)",
                tuple(row),
            )
            imported += max(0, int(cursor.rowcount or 0))
        connection.commit()
    return imported
