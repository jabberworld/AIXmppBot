"""Persistent scheduled-task runner (SPEC §36).

Supports cron expressions, fixed intervals and one-shot timestamps. Task state
(``next_run``/``last_run``/``done``) is kept in ``data/state/scheduler.json`` so
restarts do not duplicate runs.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.config.models import TaskConfig
from agent.scheduler.cron import CronExpression, parse_cron

log = logging.getLogger(__name__)

Runner = Callable[[TaskConfig], Awaitable[None]]


@dataclass
class _TaskState:
    next_run: datetime | None = None
    last_run: datetime | None = None
    done: bool = False


class Scheduler:
    def __init__(
        self,
        tasks: list[TaskConfig],
        state_path: Path,
        runner: Runner,
        *,
        tick_seconds: float = 30.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.tasks = list(tasks)
        self.state_path = state_path
        self.runner = runner
        self.tick_seconds = max(1.0, tick_seconds)
        self.clock = clock or (lambda: datetime.now(UTC))
        self._states: dict[str, _TaskState] = {}
        self._crons: dict[str, CronExpression] = {}
        self._loaded = False
        self._loop_task: asyncio.Task[None] | None = None
        self._stopped = False
        self._validate()

    def _validate(self) -> None:
        ids: set[str] = set()
        for task in self.tasks:
            if task.id in ids:
                raise ValueError(f"duplicate scheduled task id: {task.id}")
            ids.add(task.id)
            if task.schedule:
                self._crons[task.id] = parse_cron(task.schedule)

    async def start(self) -> None:
        self._load()
        self._initialize_missing(self.clock())
        self._save()
        self._stopped = False
        await self.tick()
        self._loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopped = True
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None

    async def tick(self, now: datetime | None = None) -> list[str]:
        self._load()
        current = _as_utc(now or self.clock())
        executed: list[str] = []
        changed = False
        for task in self.tasks:
            if not task.enabled:
                continue
            state = self._states.setdefault(task.id, _TaskState())
            if state.done:
                continue
            if state.next_run is None:
                state.next_run = self._next_run(task, current)
                changed = True
                continue
            if state.next_run > current:
                continue
            try:
                await self.runner(task)
            except Exception:  # noqa: BLE001 - one task must not stop the scheduler
                log.exception("Scheduled task %s failed", task.id)
            executed.append(task.id)
            state.last_run = current
            if _is_one_shot(task):
                state.done = True
                state.next_run = None
            else:
                state.next_run = self._next_run(task, current)
            changed = True
        if changed:
            self._save()
        return executed

    async def _loop(self) -> None:
        while not self._stopped:
            await asyncio.sleep(self.tick_seconds)
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - keep the scheduler alive
                log.exception("Scheduler tick failed")

    def _initialize_missing(self, now: datetime) -> None:
        for task in self.tasks:
            if task.id in self._states:
                continue
            state = _TaskState()
            if task.enabled:
                state.next_run = self._next_run(task, now)
            self._states[task.id] = state

    def _next_run(self, task: TaskConfig, after: datetime) -> datetime | None:
        after = _as_utc(after)
        if task.schedule:
            return self._crons[task.id].next_after(after)
        if task.interval_seconds > 0:
            return after + timedelta(seconds=task.interval_seconds)
        if task.run_at:
            return _parse_when(task.run_at)
        log.warning("Scheduled task %s has no schedule", task.id)
        return None

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.state_path.is_file():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt scheduler state at %s", self.state_path)
            return
        if not isinstance(raw, dict):
            return
        for task_id, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            self._states[str(task_id)] = _TaskState(
                next_run=_optional_when(entry.get("next_run")),
                last_run=_optional_when(entry.get("last_run")),
                done=bool(entry.get("done", False)),
            )

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            task_id: {
                "next_run": _iso(state.next_run),
                "last_run": _iso(state.last_run),
                "done": state.done,
            }
            for task_id, state in self._states.items()
        }
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)


def _is_one_shot(task: TaskConfig) -> bool:
    return bool(task.run_at) and not task.schedule and task.interval_seconds <= 0


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_when(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    return _as_utc(datetime.fromisoformat(text))


def _optional_when(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _parse_when(value)
    except ValueError:
        return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
