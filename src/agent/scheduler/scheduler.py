"""Persistent scheduled-task runner (SPEC §36).

Supports cron expressions, fixed intervals and one-shot timestamps. Task state
(``next_run``/``last_run``/``done``) is kept in ``data/state/scheduler.json`` so
restarts do not duplicate runs.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.config.models import TaskConfig
from agent.scheduler.cron import CronExpression, parse_cron
from agent.storage.state import FilesystemSchedulerStore, SchedulerStateStore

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
        state: SchedulerStateStore | Path,
        runner: Runner,
        *,
        tick_seconds: float = 30.0,
        clock: Callable[[], datetime] | None = None,
        default_timezone: tzinfo = UTC,
    ) -> None:
        self.tasks = list(tasks)
        self._task_ids = {task.id for task in self.tasks}
        self.state = state if not isinstance(state, Path) else FilesystemSchedulerStore(state)
        self.runner = runner
        self.tick_seconds = max(1.0, tick_seconds)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.default_timezone = default_timezone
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
        for task in list(self.tasks):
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

    def add_task(self, task: TaskConfig) -> None:
        """Register a dynamic task (also used when loading from storage)."""
        self._load()
        if task.id in self._task_ids:
            raise ValueError(f"duplicate scheduled task id: {task.id}")
        if task.schedule:
            self._crons[task.id] = parse_cron(task.schedule)
        self.tasks.append(task)
        self._task_ids.add(task.id)
        self._states.setdefault(task.id, _TaskState())
        self._initialize_missing(self.clock())
        self._save()

    def update_task(self, task: TaskConfig) -> None:
        """Replace a task definition without resetting its run state."""
        self._load()
        if task.id not in self._task_ids:
            raise ValueError(f"unknown scheduled task id: {task.id}")
        self.tasks = [item if item.id != task.id else task for item in self.tasks]
        if task.schedule:
            self._crons[task.id] = parse_cron(task.schedule)
        else:
            self._crons.pop(task.id, None)
        self._save()

    def remove_task(self, task_id: str) -> bool:
        self._load()
        before = len(self.tasks)
        self.tasks = [task for task in self.tasks if task.id != task_id]
        if len(self.tasks) == before:
            return False
        self._task_ids.discard(task_id)
        self._crons.pop(task_id, None)
        self._states.pop(task_id, None)
        self._save()
        return True

    def list_tasks(self) -> list[TaskConfig]:
        return list(self.tasks)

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
        task_tz = self._task_timezone(task)
        if task.schedule:
            local = self._crons[task.id].next_after(after.astimezone(task_tz))
            return local.astimezone(UTC)
        if task.interval_seconds > 0:
            return after + timedelta(seconds=task.interval_seconds)
        if task.run_at:
            return _parse_when(task.run_at, task_tz)
        log.warning("Scheduled task %s has no schedule", task.id)
        return None

    def _task_timezone(self, task: TaskConfig) -> tzinfo:
        if task.timezone:
            try:
                return ZoneInfo(task.timezone)
            except (ZoneInfoNotFoundError, ValueError):
                log.warning("Unknown timezone %r for task %s", task.timezone, task.id)
        return self.default_timezone

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        raw = self.state.load()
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
        payload: dict[str, dict[str, object]] = {
            task_id: {
                "next_run": _iso(state.next_run),
                "last_run": _iso(state.last_run),
                "done": state.done,
            }
            for task_id, state in self._states.items()
        }
        self.state.save(payload)


def _is_one_shot(task: TaskConfig) -> bool:
    return bool(task.run_at) and not task.schedule and task.interval_seconds <= 0


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_when(value: str, tz: tzinfo = UTC) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(UTC)


def _optional_when(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _parse_when(value)
    except ValueError:
        return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
