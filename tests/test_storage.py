"""SQLite storage backends and factory selection."""

from __future__ import annotations

from pathlib import Path

from agent.config.models import StorageConfig
from agent.memory.session import SessionEvent
from agent.memory.store import DataLayout
from agent.storage.db import Database
from agent.storage.factory import build_storage
from agent.storage.memory import SQLiteMemoryStore
from agent.storage.sessions import SQLiteSessionStore
from tests.conftest import make_config


def _db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "agent.db")
    database.initialize()
    return database


def test_session_store_append_load_and_isolation(tmp_path: Path) -> None:
    store = SQLiteSessionStore(_db(tmp_path))
    store.append("users/alice", SessionEvent(type="message", role="user", content="hello"))
    store.append("users/alice", SessionEvent(type="message", role="assistant", content="hi"))
    store.append("users/bob", SessionEvent(type="message", role="user", content="secret"))

    alice = store.load("users/alice")
    bob = store.load("users/bob")
    assert [event.content for event in alice] == ["hello", "hi"]
    assert [event.content for event in bob] == ["secret"]


def test_session_store_replace_and_clear(tmp_path: Path) -> None:
    store = SQLiteSessionStore(_db(tmp_path))
    store.append("scope", SessionEvent(type="message", role="user", content="old"))
    store.replace("scope", [SessionEvent(type="message", role="user", content="new")])
    assert [event.content for event in store.load("scope")] == ["new"]
    store.clear("scope")
    assert store.load("scope") == []


def test_memory_store_entries_search_and_scope(tmp_path: Path) -> None:
    memory = SQLiteMemoryStore(_db(tmp_path))
    memory.add_entry("users/alice", "Alice prefers Python", category="preference")
    memory.add_entry("users/alice", "Release is on Friday", category="project")
    memory.add_entry("users/bob", "Bob prefers Go")

    recent = memory.recent("users/alice", limit=10)
    assert [entry.content for entry in recent] == ["Release is on Friday", "Alice prefers Python"]
    assert all("Go" not in entry.content for entry in recent)

    found = memory.search("users/alice", "python")
    assert len(found) == 1
    assert found[0].category == "preference"

    markdown = memory.export_markdown("users/alice")
    assert "- Alice prefers Python" in markdown
    assert "_(category: preference)_" in markdown


def test_memory_write_imports_markdown(tmp_path: Path) -> None:
    memory = SQLiteMemoryStore(_db(tmp_path))
    memory.write("users/alice", "- one  _(category: a)_\n- two\n")
    assert [entry.content for entry in memory.recent("users/alice")] == ["two", "one"]
    memory.clear("users/alice")
    assert memory.recent("users/alice") == []


def test_factory_selects_sqlite_and_shares_database_path(tmp_path: Path) -> None:
    config = make_config()
    config.storage = StorageConfig(data_dir=str(tmp_path / "data"), backend="sqlite")
    layout = DataLayout(tmp_path / "data")
    storage = build_storage(config, layout)
    assert storage.backend == "sqlite"
    assert storage.database is not None
    assert storage.usage_path == storage.database.path
    assert isinstance(storage.sessions, SQLiteSessionStore)
    assert isinstance(storage.memory, SQLiteMemoryStore)


def test_factory_filesystem_fallback(tmp_path: Path) -> None:
    config = make_config()
    config.storage = StorageConfig(data_dir=str(tmp_path / "data"), backend="filesystem")
    layout = DataLayout(tmp_path / "data")
    storage = build_storage(config, layout)
    assert storage.backend == "filesystem"
    assert storage.database is None


def test_sqlite_scheduler_state_store(tmp_path: Path) -> None:
    from agent.storage.state import SQLiteSchedulerStore

    store = SQLiteSchedulerStore(_db(tmp_path))
    store.save({"task": {"next_run": "2026-01-01T00:00:00+00:00", "last_run": None, "done": False}})
    assert store.load()["task"]["next_run"] == "2026-01-01T00:00:00+00:00"
    store.save({})
    assert store.load() == {}


def test_sqlite_deferred_state_store(tmp_path: Path) -> None:
    from agent.storage.state import SQLiteDeferredStore

    store = SQLiteDeferredStore(_db(tmp_path))
    store.save(
        [
            {
                "id": "a",
                "kind": "message",
                "payload": "hello",
                "target_jid": "alice@example.com",
                "room_jid": "",
                "attempts": 0,
                "next_attempt_at": "2026-01-01T00:00:00+00:00",
                "created_at": "2026-01-01T00:00:00+00:00",
                "last_error": "",
            }
        ]
    )
    loaded = store.load()
    assert loaded[0]["id"] == "a"
    assert loaded[0]["payload"] == "hello"


async def test_migration_imports_filesystem_data(tmp_path: Path) -> None:
    from agent.memory.session import SessionEvent, write_jsonl
    from agent.quotas.store import SQLiteUsageStore
    from agent.storage.migrate import migrate_to_sqlite
    from agent.storage.state import (
        FilesystemDeferredStore,
        FilesystemSchedulerStore,
        SQLiteDeferredStore,
        SQLiteSchedulerStore,
    )

    data = tmp_path / "data"
    alice_dir = data / "memory" / "users" / "alice@example.com"
    alice_dir.mkdir(parents=True)
    write_jsonl(
        alice_dir / "history.jsonl",
        [
            SessionEvent(type="message", role="user", content="hello"),
            SessionEvent(type="message", role="assistant", content="hi"),
        ],
    )
    (alice_dir / "memory.md").write_text(
        "- likes Python  _(category: preference)_\n", encoding="utf-8"
    )
    state = data / "state"
    state.mkdir(parents=True)
    usage = SQLiteUsageStore(state / "usage.db")
    await usage.add("2026-01-01", "global", input_tokens=10, output_tokens=5)
    FilesystemSchedulerStore(state / "scheduler.json").save(
        {"task": {"next_run": None, "last_run": None, "done": False}}
    )
    FilesystemDeferredStore(state / "deferred.json").save(
        [
            {
                "id": "x",
                "kind": "message",
                "payload": "hello",
                "target_jid": "alice@example.com",
                "room_jid": "",
                "attempts": 0,
                "next_attempt_at": "2026-01-01T00:00:00+00:00",
                "created_at": "2026-01-01T00:00:00+00:00",
                "last_error": "",
            }
        ]
    )

    database_path = data / "state" / "agent.db"
    report = migrate_to_sqlite(data, database_path)
    assert report.sessions == 2
    assert report.memory_entries == 1
    assert report.usage_rows == 1
    assert report.scheduler_tasks == 1
    assert report.deferred_tasks == 1
    assert Path(report.backup).is_dir()

    database = Database(database_path)
    sessions = SQLiteSessionStore(database)
    assert [event.content for event in sessions.load("users/alice@example.com")] == ["hello", "hi"]
    memory = SQLiteMemoryStore(database)
    assert memory.recent("users/alice@example.com/memory.md")[0].content == "likes Python"
    assert (await SQLiteUsageStore(database_path).get("2026-01-01", "global")).total == 15
    assert "task" in SQLiteSchedulerStore(database).load()
    assert SQLiteDeferredStore(database).load()[0]["id"] == "x"

    # Rerun is idempotent for rows.
    migrate_to_sqlite(data, database_path, backup=False)
    assert len(sessions.load("users/alice@example.com")) == 2
    assert (await SQLiteUsageStore(database_path).get("2026-01-01", "global")).total == 15


def test_memory_prompt_selection_uses_recent_entries(tmp_path: Path) -> None:
    memory = SQLiteMemoryStore(_db(tmp_path))
    for index in range(60):
        memory.add_entry("users/alice", f"fact {index}")
    recent = memory.recent("users/alice", limit=50)
    assert len(recent) == 50
    assert recent[0].content == "fact 59"


async def test_runtime_uses_sqlite_sessions_and_memory(tmp_path: Path) -> None:
    from agent.config.models import StorageConfig
    from agent.runtime.runtime import AgentRuntime
    from agent.security.credentials import Redactor
    from agent.skills.memory import user_memory_key
    from agent.skills.registry import SkillRegistry
    from tests.conftest import FakeLLMClient, make_config
    from tests.test_runtime import FakeRouter

    config = make_config()
    config.storage = StorageConfig(data_dir=str(tmp_path / "data"), backend="sqlite")
    layout = DataLayout(tmp_path / "data")
    storage = build_storage(config, layout)
    storage.memory.add_entry(user_memory_key("alice@example.com"), "Alice likes Python")
    client = FakeLLMClient()
    runtime = AgentRuntime(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        SkillRegistry(),
        storage.sessions,
        layout,
        redactor=Redactor(),
        memory_store=storage.memory,
    )

    client.queue_text("noted")
    await runtime.handle_dm("alice@example.com", "what do I like?")
    assert "Alice likes Python" in client.calls[0][0].content
    events = storage.sessions.load(layout.scope_for_user("alice@example.com"))
    assert [event.content for event in events] == ["what do I like?", "noted"]


async def test_deferred_queue_uses_sqlite_store(tmp_path: Path) -> None:
    from agent.config.models import DeferredConfig
    from agent.runtime.deferred import DeferredQueue
    from agent.storage.state import SQLiteDeferredStore

    database = _db(tmp_path)
    store = SQLiteDeferredStore(database)
    queue = DeferredQueue(None, DeferredConfig(), store=store)
    task = queue.enqueue(kind="message", payload="hello", target_jid="alice@example.com")

    restored = DeferredQueue(None, DeferredConfig(), store=SQLiteDeferredStore(database))
    assert restored.load().tasks[task.id].payload == "hello"


def test_schema_v5_adds_task_owner_key_without_losing_rows(tmp_path: Path) -> None:
    import sqlite3

    from agent.storage.schema import MIGRATIONS, SCHEMA_VERSION
    from agent.storage.tasks import SQLiteTaskDefinitionStore

    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    for version in range(1, 5):
        MIGRATIONS[version](connection)
        connection.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, "2026-01-01T00:00:00Z"),
        )
    connection.execute(
        "INSERT INTO scheduled_task_defs (id, owner_scope, owner_jid, prompt, kind, created_at) "
        "VALUES ('old', 'rooms/room', 'room@conference.example.com/Alice', 'old task', 'interval', "
        "'2026-01-01T00:00:00Z')"
    )
    connection.commit()
    connection.close()

    database = Database(path)
    database.initialize()
    assert SCHEMA_VERSION >= 5
    assert database.fetchone("SELECT MAX(version) FROM schema_migrations") == (SCHEMA_VERSION,)
    loaded = SQLiteTaskDefinitionStore(database).load()
    assert len(loaded) == 1
    assert loaded[0].task.id == "old"
    assert loaded[0].owner_key == ""
