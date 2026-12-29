"""Storage backend selection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agent.config.models import AppConfig
from agent.errors import ConfigError
from agent.memory.archive import ArchiveStore, FilesystemArchiveStore
from agent.memory.store import (
    DataLayout,
    FilesystemMemoryStore,
    FilesystemSessionStore,
    MemoryStore,
    SessionStore,
)
from agent.storage.archive import SQLiteArchiveStore
from agent.storage.db import Database
from agent.storage.memory import SQLiteMemoryStore
from agent.storage.sessions import SQLiteSessionStore


@dataclass
class Storage:
    backend: str
    layout: DataLayout
    sessions: SessionStore
    memory: MemoryStore
    archive: ArchiveStore
    database: Database | None = None

    @property
    def usage_path(self) -> Path:
        if self.database is not None:
            return self.database.path
        return self.layout.state_dir / "usage.db"


def build_storage(config: AppConfig, layout: DataLayout) -> Storage:
    backend = config.storage.backend
    if backend == "filesystem":
        return Storage(
            backend="filesystem",
            layout=layout,
            sessions=FilesystemSessionStore(layout.memory_dir),
            memory=FilesystemMemoryStore(layout.memory_dir),
            archive=FilesystemArchiveStore(layout.memory_dir),
        )
    if backend == "sqlite":
        database_path = Path(config.storage.database)
        if not database_path.is_absolute():
            database_path = layout.data_dir / database_path
        database = Database(database_path)
        database.initialize()
        return Storage(
            backend="sqlite",
            layout=layout,
            sessions=SQLiteSessionStore(database),
            memory=SQLiteMemoryStore(database),
            archive=SQLiteArchiveStore(database),
            database=database,
        )
    raise ConfigError(f"Unsupported storage backend: {backend!r}")
