"""SQLite-backed token usage ledger (SPEC §49).

Usage is stored per UTC day and scope (``global``, ``user:<actor>`` and
``room:<jid>``). SQLite keeps the ledger durable across restarts without adding
a dependency; all blocking calls run in a worker thread.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


def utc_day() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class UsageTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


class SQLiteUsageStore:
    """Durable per-day token totals."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._ready = False
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            await asyncio.to_thread(self._initialize)
            self._ready = True

    def _initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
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
            columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(usage)").fetchall()
            }
            if "cost_usd" not in columns:
                connection.execute("ALTER TABLE usage ADD COLUMN cost_usd REAL NOT NULL DEFAULT 0")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=5.0)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    async def add(
        self,
        day: str,
        scope: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        await self.initialize()
        await asyncio.to_thread(self._add, day, scope, input_tokens, output_tokens, cost_usd)

    def _add(
        self,
        day: str,
        scope: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO usage (day, scope, input_tokens, output_tokens, cost_usd)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(day, scope) DO UPDATE SET
                    input_tokens = input_tokens + excluded.input_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    cost_usd = cost_usd + excluded.cost_usd
                """,
                (day, scope, input_tokens, output_tokens, cost_usd),
            )

    async def get(self, day: str, scope: str) -> UsageTotals:
        await self.initialize()
        return await asyncio.to_thread(self._get, day, scope)

    def _get(self, day: str, scope: str) -> UsageTotals:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT input_tokens, output_tokens, cost_usd "
                "FROM usage WHERE day = ? AND scope = ?",
                (day, scope),
            ).fetchone()
        if row is None:
            return UsageTotals()
        return UsageTotals(
            input_tokens=int(row[0]),
            output_tokens=int(row[1]),
            cost_usd=float(row[2]),
        )

    async def get_many(self, day: str, scopes: list[str]) -> dict[str, UsageTotals]:
        await self.initialize()
        return await asyncio.to_thread(self._get_many, day, scopes)

    def _get_many(self, day: str, scopes: list[str]) -> dict[str, UsageTotals]:
        if not scopes:
            return {}
        placeholders = ",".join("?" for _ in scopes)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT scope, input_tokens, output_tokens, cost_usd FROM usage "
                f"WHERE day = ? AND scope IN ({placeholders})",
                (day, *scopes),
            ).fetchall()
        found = {
            str(scope): UsageTotals(
                input_tokens=int(inp),
                output_tokens=int(out),
                cost_usd=float(cost),
            )
            for scope, inp, out, cost in rows
        }
        return {scope: found.get(scope, UsageTotals()) for scope in scopes}

    async def prune(self, before_day: str) -> int:
        await self.initialize()
        return await asyncio.to_thread(self._prune, before_day)

    def _prune(self, before_day: str) -> int:
        with self._connect() as connection:
            cursor = connection.execute("DELETE FROM usage WHERE day < ?", (before_day,))
            return int(cursor.rowcount or 0)

    async def aclose(self) -> None:
        return None
