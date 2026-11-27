"""Deferred proactive delivery queue."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent.config.models import DeferredConfig
from agent.runtime.deferred import DeferredQueue, DeferredTask, DeferredWorker


def _queue(tmp_path: Path, **overrides: object) -> DeferredQueue:
    config = DeferredConfig(**{"base_delay_seconds": 10, "max_delay_seconds": 60, **overrides})  # type: ignore[arg-type]
    return DeferredQueue(tmp_path / "deferred.json", config)


def test_queue_persists(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    task = queue.enqueue(kind="message", payload="hello", target_jid="alice@example.com")
    assert queue.due() == [task]

    reloaded = _queue(tmp_path).load()
    assert reloaded.tasks[task.id].payload == "hello"


def test_mark_failed_backs_off_and_drops(tmp_path: Path) -> None:
    queue = _queue(tmp_path, max_attempts=2)
    task = queue.enqueue(kind="message", payload="hello", target_jid="alice@example.com")
    queue.mark_failed(task.id, "boom")
    assert queue.tasks[task.id].attempts == 1
    assert queue.tasks[task.id].next_attempt_at
    queue.mark_failed(task.id, "boom")
    assert task.id not in queue.tasks


async def test_worker_retries_then_succeeds(tmp_path: Path) -> None:
    now = [datetime.now(UTC)]
    queue = _queue(tmp_path, base_delay_seconds=0, max_attempts=3)
    attempts: list[str] = []

    async def runner(task: DeferredTask) -> None:
        attempts.append(task.id)
        if len(attempts) == 1:
            raise RuntimeError("offline")

    worker = DeferredWorker(queue, runner, clock=lambda: now[0])
    task = queue.enqueue(kind="message", payload="hello", target_jid="alice@example.com")
    now[0] = datetime.now(UTC)
    await worker.tick()
    assert task.id in queue.tasks

    now[0] = datetime.now(UTC) + timedelta(seconds=2)
    await worker.tick()
    assert task.id not in queue.tasks
    assert attempts == [task.id, task.id]


async def test_worker_success_removes_task(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    ran: list[str] = []

    async def runner(task: DeferredTask) -> None:
        ran.append(task.id)

    task = queue.enqueue(kind="message", payload="hello", target_jid="alice@example.com")
    worker = DeferredWorker(queue, runner)
    await worker.tick()
    assert ran == [task.id]
    assert queue.tasks == {}


def test_prune_old_tasks(tmp_path: Path) -> None:
    queue = _queue(tmp_path, retention_days=1)
    task = queue.enqueue(kind="message", payload="old", target_jid="alice@example.com")
    queue.tasks[task.id].created_at = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    assert queue.prune() == 1
    assert queue.tasks == {}
