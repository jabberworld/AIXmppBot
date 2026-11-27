"""Presence-based proactive triggers (SPEC §39)."""

from __future__ import annotations

from pathlib import Path

from agent.config.models import PresenceTriggerConfig
from agent.runtime.presence_triggers import PresenceStateStore, PresenceTriggerManager


class Runner:
    def __init__(self) -> None:
        self.ran: list[str] = []

    async def __call__(self, trigger: PresenceTriggerConfig) -> None:
        self.ran.append(trigger.id)


def _trigger(**overrides: object) -> PresenceTriggerConfig:
    data = {
        "id": "online",
        "jid": "alice@example.com",
        "event": "online",
        "prompt": "hello",
    }
    data.update(overrides)
    return PresenceTriggerConfig(**data)  # type: ignore[arg-type]


async def test_first_presence_only_records_state(tmp_path: Path) -> None:
    runner = Runner()
    manager = PresenceTriggerManager(
        [_trigger()],
        PresenceStateStore(tmp_path / "presence.json"),
        runner,
    )
    assert await manager.handle("alice@example.com", True) == []
    assert runner.ran == []
    assert PresenceStateStore(tmp_path / "presence.json").load().available["alice@example.com"]


async def test_online_transition_fires_once(tmp_path: Path) -> None:
    runner = Runner()
    manager = PresenceTriggerManager(
        [_trigger()],
        PresenceStateStore(tmp_path / "presence.json"),
        runner,
    )
    await manager.handle("alice@example.com", False)
    assert await manager.handle("alice@example.com", True) == ["online"]
    assert await manager.handle("alice@example.com", True) == []
    assert runner.ran == ["online"]


async def test_offline_transition(tmp_path: Path) -> None:
    runner = Runner()
    manager = PresenceTriggerManager(
        [_trigger(event="offline")],
        PresenceStateStore(tmp_path / "presence.json"),
        runner,
    )
    await manager.handle("alice@example.com", True)
    assert await manager.handle("alice@example.com", False) == ["online"]
    assert runner.ran == ["online"]


async def test_unauthorized_presence_is_ignored(tmp_path: Path) -> None:
    runner = Runner()
    manager = PresenceTriggerManager(
        [_trigger()],
        PresenceStateStore(tmp_path / "presence.json"),
        runner,
        is_allowed=lambda jid: False,
    )
    await manager.handle("alice@example.com", False)
    assert await manager.handle("alice@example.com", True) == []
    assert runner.ran == []


async def test_trigger_failure_is_isolated(tmp_path: Path) -> None:
    async def boom(trigger: PresenceTriggerConfig) -> None:
        raise RuntimeError("fail")

    manager = PresenceTriggerManager(
        [_trigger()],
        PresenceStateStore(tmp_path / "presence.json"),
        boom,
    )
    await manager.handle("alice@example.com", False)
    assert await manager.handle("alice@example.com", True) == ["online"]


async def test_state_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "presence.json"
    first = Runner()
    manager = PresenceTriggerManager([_trigger()], PresenceStateStore(path), first)
    await manager.handle("alice@example.com", False)

    second = Runner()
    restarted = PresenceTriggerManager([_trigger()], PresenceStateStore(path).load(), second)
    assert await restarted.handle("alice@example.com", True) == ["online"]
    assert second.ran == ["online"]
