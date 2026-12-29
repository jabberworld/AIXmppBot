"""Versioned SQLite schema.

The SQL is deliberately portable: TEXT UUIDs, ISO timestamps and TEXT JSON keep
a later MariaDB adapter straightforward.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

SCHEMA_VERSION = 6


def _v1(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS session_events (
            id TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            seq INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            UNIQUE(scope, seq)
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_scope_seq ON session_events(scope, seq)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_scope_time ON session_events(scope, timestamp)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS memory_entries (
            id TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            deleted_at TEXT,
            pinned INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_scope_updated ON memory_entries(scope, updated_at)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_scope_category ON memory_entries(scope, category)"
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS usage (
            day TEXT NOT NULL,
            scope TEXT NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (day, scope)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS scheduler_tasks (
            id TEXT PRIMARY KEY,
            next_run TEXT,
            last_run TEXT,
            done INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS deferred_tasks (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL,
            target_jid TEXT NOT NULL DEFAULT '',
            room_jid TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_error TEXT NOT NULL DEFAULT ''
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_deferred_due ON deferred_tasks(next_attempt_at)"
    )


def _v2(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS scheduled_task_defs (
            id TEXT PRIMARY KEY,
            owner_scope TEXT NOT NULL,
            owner_jid TEXT NOT NULL,
            target_jid TEXT NOT NULL DEFAULT '',
            room_jid TEXT NOT NULL DEFAULT '',
            prompt TEXT NOT NULL,
            kind TEXT NOT NULL,
            schedule TEXT NOT NULL DEFAULT '',
            interval_seconds INTEGER NOT NULL DEFAULT 0,
            run_at TEXT NOT NULL DEFAULT '',
            timezone TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_defs_owner ON scheduled_task_defs(owner_scope)"
    )


def _v3(connection: sqlite3.Connection) -> None:
    connection.execute(
        "ALTER TABLE scheduled_task_defs ADD COLUMN notify_if_away INTEGER NOT NULL DEFAULT 0"
    )
    connection.execute(
        "ALTER TABLE scheduled_task_defs ADD COLUMN notify_jid TEXT NOT NULL DEFAULT ''"
    )
    connection.execute(
        "ALTER TABLE scheduled_task_defs ADD COLUMN notify_nick TEXT NOT NULL DEFAULT ''"
    )


def _v4(connection: sqlite3.Connection) -> None:
    connection.execute(
        "ALTER TABLE scheduled_task_defs ADD COLUMN pm_nick TEXT NOT NULL DEFAULT ''"
    )
    connection.execute(
        "ALTER TABLE scheduled_task_defs ADD COLUMN pm_occupant_id TEXT NOT NULL DEFAULT ''"
    )


def _v5(connection: sqlite3.Connection) -> None:
    connection.execute(
        "ALTER TABLE scheduled_task_defs ADD COLUMN owner_key TEXT NOT NULL DEFAULT ''"
    )


def _v6(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS archive_messages (
            id TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            sender TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'live',
            message_id TEXT NOT NULL DEFAULT '',
            stanza_id TEXT NOT NULL DEFAULT '',
            archive_id TEXT NOT NULL DEFAULT '',
            dedupe_key TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_archive_scope_dedupe "
        "ON archive_messages(scope, dedupe_key)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_archive_scope_time ON archive_messages(scope, timestamp)"
    )


MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _v1,
    2: _v2,
    3: _v3,
    4: _v4,
    5: _v5,
    6: _v6,
}
