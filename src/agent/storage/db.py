"""SQLite database wrapper and versioned schema application."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from agent.errors import StorageError
from agent.storage.schema import MIGRATIONS, SCHEMA_VERSION


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._initialized = False
        self._lock = threading.Lock()

    def initialize(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.connect() as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at TEXT NOT NULL
                    )
                    """
                )
                current = self._version(connection)
                for version in sorted(MIGRATIONS):
                    if version <= current:
                        continue
                    MIGRATIONS[version](connection)
                    connection.execute(
                        "INSERT INTO schema_migrations (version, applied_at) "
                        "VALUES (?, strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
                        (version,),
                    )
                    current = version
                if current > SCHEMA_VERSION:
                    raise StorageError(
                        f"Database schema {current} is newer than supported {SCHEMA_VERSION}"
                    )
            self._initialized = True

    @staticmethod
    def _version(connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return int(row[0] or 0) if row else 0

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=10.0)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
        self.initialize()
        with self.connect() as connection:
            connection.execute(sql, params)

    def fetchone(self, sql: str, params: tuple[object, ...] = ()) -> tuple[object, ...] | None:
        self.initialize()
        with self.connect() as connection:
            row = connection.execute(sql, params).fetchone()
        return tuple(row) if row is not None else None

    def fetchall(self, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
        self.initialize()
        with self.connect() as connection:
            return connection.execute(sql, params).fetchall()
