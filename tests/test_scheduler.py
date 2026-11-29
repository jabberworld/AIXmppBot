"""Persistent scheduler: cron, interval and one-shot tasks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.config.models import TaskConfig
from agent.scheduler.scheduler import Scheduler


class Runner:
    def __init__(self) -> None:
        self.ran: list[str] = []

    async def __call__(self, task: TaskConfig) -> None:
        self.ran.append(task.id)


def _task(**overrides: object) -> TaskConfig:
    data = {
        "id": "task",
        "prompt": "do something",
        "jid": "alice@example.com",
        "interval_seconds": 60,
    }
    data.update(overrides)
    return TaskConfig(**data)  # type: ignore[arg-type]


async def test_interval_task_runs_and_reschedules(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = lambda: now  # noqa: E731
    runner = Runner()
    scheduler = Scheduler([_task()], tmp_path / "scheduler.json", runner, clock=clock)

    assert await scheduler.tick() == []
    now += timedelta(seconds=60)
    assert await scheduler.tick() == ["task"]
    assert runner.ran == ["task"]

    now += timedelta(seconds=30)
    assert await scheduler.tick() == []
    now += timedelta(seconds=30)
    assert await scheduler.tick() == ["task"]


async def test_one_shot_runs_once(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = lambda: now  # noqa: E731
    runner = Runner()
    task = _task(interval_seconds=0, run_at="2026-01-01T12:05:00Z")
    scheduler = Scheduler([task], tmp_path / "scheduler.json", runner, clock=clock)

    assert await scheduler.tick() == []
    now += timedelta(minutes=5)
    assert await scheduler.tick() == ["task"]
    now += timedelta(minutes=5)
    assert await scheduler.tick() == []
    assert runner.ran == ["task"]


async def test_cron_task(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    clock = lambda: now  # noqa: E731
    runner = Runner()
    task = _task(interval_seconds=0, schedule="* * * * *")
    scheduler = Scheduler([task], tmp_path / "scheduler.json", runner, clock=clock)

    assert await scheduler.tick() == []
    now = datetime(2026, 1, 1, 12, 1, tzinfo=UTC)
    assert await scheduler.tick() == ["task"]
    assert runner.ran == ["task"]


async def test_state_survives_restart_without_duplicates(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = lambda: now  # noqa: E731
    path = tmp_path / "scheduler.json"
    first = Runner()
    scheduler = Scheduler([_task()], path, first, clock=clock)
    await scheduler.tick()
    now += timedelta(seconds=60)
    assert await scheduler.tick() == ["task"]

    second = Runner()
    restart = Scheduler([_task()], path, second, clock=clock)
    assert await restart.tick() == []
    assert second.ran == []


async def test_runner_failure_isolated(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = lambda: now  # noqa: E731

    async def boom(task: TaskConfig) -> None:
        raise RuntimeError("fail")

    scheduler = Scheduler([_task()], tmp_path / "scheduler.json", boom, clock=clock)
    await scheduler.tick()
    now += timedelta(seconds=60)
    assert await scheduler.tick() == ["task"]


def test_dynamic_task_add_and_remove(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = lambda: now  # noqa: E731
    runner = Runner()
    scheduler = Scheduler([], tmp_path / "scheduler.json", runner, clock=clock)
    scheduler.add_task(_task(id="dynamic"))
    assert [task.id for task in scheduler.list_tasks()] == ["dynamic"]
    scheduler.remove_task("dynamic")
    assert scheduler.list_tasks() == []


async def test_dynamic_task_runs_and_is_removed(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = lambda: now  # noqa: E731
    runner = Runner()
    scheduler = Scheduler([], tmp_path / "scheduler.json", runner, clock=clock)
    scheduler.add_task(_task(id="dynamic"))
    await scheduler.tick()
    now += timedelta(seconds=60)
    assert await scheduler.tick() == ["dynamic"]
    scheduler.remove_task("dynamic")
    now += timedelta(seconds=60)
    assert await scheduler.tick() == []


async def test_cron_uses_task_timezone(tmp_path: Path) -> None:
    now = datetime(2025, 12, 31, 20, 0, tzinfo=UTC)
    clock = lambda: now  # noqa: E731
    runner = Runner()
    task = _task(
        id="moscow",
        interval_seconds=0,
        schedule="0 9 * * *",
        timezone="Europe/Moscow",
    )
    scheduler = Scheduler([task], tmp_path / "scheduler.json", runner, clock=clock)
    await scheduler.tick()
    now = datetime(2026, 1, 1, 6, 0, tzinfo=UTC)
    assert await scheduler.tick() == ["moscow"]
