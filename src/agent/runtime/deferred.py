"""Deferred proactive delivery queue (SPEC §36/§37).

When a proactive message or agent turn cannot be delivered (typically because
XMPP is temporarily disconnected), it is persisted and retried with exponential
backoff. The queue is deliberately small and at-least-once.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from agent.config.models import DeferredConfig
from agent.storage.state import DeferredStateStore, FilesystemDeferredStore

log = logging.getLogger(__name__)

DeferredKind = Literal["message", "agent_turn"]
Runner = Callable[["DeferredTask"], Awaitable[None]]


@dataclass
class DeferredTask:
    id: str
    kind: DeferredKind
    payload: str
    target_jid: str = ""
    room_jid: str = ""
    attempts: int = 0
    next_attempt_at: str = ""
    created_at: str = ""
    last_error: str = ""


@dataclass
class DeferredQueue:
    path: Path | None
    config: DeferredConfig
    store: DeferredStateStore | None = None
    tasks: dict[str, DeferredTask] = field(default_factory=dict)
    _loaded: bool = False

    def __post_init__(self) -> None:
        if self.store is None:
            if self.path is None:
                raise ValueError("DeferredQueue requires a path or a store")
            self.store = FilesystemDeferredStore(self.path)

    def load(self) -> DeferredQueue:
        if self._loaded:
            return self
        self._loaded = True
        assert self.store is not None
        raw = self.store.load()
        if not isinstance(raw, list):
            return self
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get("kind", ""))
            if kind not in ("message", "agent_turn"):
                continue
            task = DeferredTask(
                id=str(entry.get("id", "")),
                kind=kind,  # type: ignore[arg-type]
                payload=str(entry.get("payload", "")),
                target_jid=str(entry.get("target_jid", "")),
                room_jid=str(entry.get("room_jid", "")),
                attempts=int(str(entry.get("attempts", 0) or 0)),
                next_attempt_at=str(entry.get("next_attempt_at", "")),
                created_at=str(entry.get("created_at", "")),
                last_error=str(entry.get("last_error", "")),
            )
            if task.id:
                self.tasks[task.id] = task
        return self

    def enqueue(
        self,
        *,
        kind: DeferredKind,
        payload: str,
        target_jid: str = "",
        room_jid: str = "",
        delay_seconds: float = 0.0,
    ) -> DeferredTask:
        self.load()
        now = datetime.now(UTC)
        task = DeferredTask(
            id=uuid.uuid4().hex,
            kind=kind,
            payload=payload,
            target_jid=target_jid,
            room_jid=room_jid,
            next_attempt_at=(now + timedelta(seconds=delay_seconds)).isoformat(),
            created_at=now.isoformat(),
        )
        self.tasks[task.id] = task
        self._save()
        return task

    def due(self, now: datetime | None = None) -> list[DeferredTask]:
        self.load()
        current = _as_utc(now or datetime.now(UTC))
        result: list[DeferredTask] = []
        for task in self.tasks.values():
            when = _optional_when(task.next_attempt_at)
            if when is None or when <= current:
                result.append(task)
        return result

    def mark_done(self, task_id: str) -> None:
        if self.tasks.pop(task_id, None) is not None:
            self._save()

    def mark_failed(self, task_id: str, error: str) -> None:
        task = self.tasks.get(task_id)
        if task is None:
            return
        task.attempts += 1
        task.last_error = error[:300]
        if task.attempts >= max(1, self.config.max_attempts):
            log.warning("Dropping deferred task %s after %d attempts", task.id, task.attempts)
            self.tasks.pop(task_id, None)
        else:
            delay = min(
                self.config.max_delay_seconds,
                self.config.base_delay_seconds * (2 ** (task.attempts - 1)),
            )
            task.next_attempt_at = (
                datetime.now(UTC) + timedelta(seconds=max(0.0, delay))
            ).isoformat()
        self._save()

    def prune(self, now: datetime | None = None) -> int:
        self.load()
        current = _as_utc(now or datetime.now(UTC))
        cutoff = current - timedelta(days=max(1, self.config.retention_days))
        expired = [
            task_id
            for task_id, task in self.tasks.items()
            if (created := _optional_when(task.created_at)) is not None and created < cutoff
        ]
        for task_id in expired:
            self.tasks.pop(task_id, None)
        if expired:
            self._save()
        return len(expired)

    def _save(self) -> None:
        assert self.store is not None
        self.store.save([asdict(task) for task in self.tasks.values()])


@dataclass
class DeferredWorker:
    queue: DeferredQueue
    runner: Runner
    clock: Callable[[], datetime] | None = None
    _task: asyncio.Task[None] | None = None
    _stopped: bool = False

    async def start(self) -> None:
        self.queue.load()
        self.queue.prune(self._now())
        self._stopped = False
        await self.tick()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def tick(self, now: datetime | None = None) -> list[str]:
        if not self.queue.config.enabled:
            return []
        processed: list[str] = []
        for task in self.queue.due(now or self._now()):
            try:
                await self.runner(task)
            except Exception as exc:  # noqa: BLE001 - retry later
                self.queue.mark_failed(task.id, str(exc))
            else:
                self.queue.mark_done(task.id)
            processed.append(task.id)
        return processed

    async def _loop(self) -> None:
        while not self._stopped:
            await asyncio.sleep(max(1.0, self.queue.config.tick_seconds))
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - keep the worker alive
                log.exception("Deferred worker tick failed")

    def _now(self) -> datetime:
        return self.clock() if self.clock is not None else datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _optional_when(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        return _as_utc(datetime.fromisoformat(text))
    except ValueError:
        return None
