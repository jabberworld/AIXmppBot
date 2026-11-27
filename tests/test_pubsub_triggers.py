"""PubSub/PEP event triggers (SPEC §38/§40)."""

from __future__ import annotations

from pathlib import Path

from agent.config.models import (
    DeferredConfig,
    PepConfig,
    PubSubConfig,
    PubSubSubscriptionConfig,
)
from agent.runtime.deferred import DeferredQueue
from agent.runtime.pubsub_triggers import PubSubTriggerManager
from agent.xmpp.events import PubSubEvent


def _queue(tmp_path: Path, *, enabled: bool = True) -> DeferredQueue:
    return DeferredQueue(tmp_path / "deferred.json", DeferredConfig(enabled=enabled))


def _manager(
    tmp_path: Path, config: PubSubConfig, *, allowed: bool = True
) -> tuple[PubSubTriggerManager, DeferredQueue]:
    queue = _queue(tmp_path)
    return (
        PubSubTriggerManager(config, queue, is_allowed=lambda jid: allowed),
        queue,
    )


async def test_pubsub_subscription_enqueues_agent_turn(tmp_path: Path) -> None:
    config = PubSubConfig(
        subscriptions=[
            PubSubSubscriptionConfig(
                id="news",
                service="pubsub.example.com",
                node="news",
                jid="alice@example.com",
                prompt="Summarise",
            )
        ]
    )
    manager, queue = _manager(tmp_path, config)
    tasks = await manager.handle(
        PubSubEvent(
            node="news",
            sender_jid="pubsub.example.com",
            payload="<item>hello</item>",
        )
    )
    assert len(tasks) == 1
    task = queue.load().tasks[tasks[0]]
    assert task.kind == "agent_turn"
    assert task.target_jid == "alice@example.com"
    assert "Summarise" in task.payload
    assert "UNTRUSTED_EXTERNAL_CONTENT" in task.payload


async def test_pubsub_filters_node_and_service(tmp_path: Path) -> None:
    config = PubSubConfig(
        subscriptions=[
            PubSubSubscriptionConfig(
                id="news",
                service="pubsub.example.com",
                node="news",
                jid="alice@example.com",
            )
        ]
    )
    manager, queue = _manager(tmp_path, config)
    assert (
        await manager.handle(
            PubSubEvent(node="other", sender_jid="pubsub.example.com", payload="x")
        )
        == []
    )
    assert (
        await manager.handle(PubSubEvent(node="news", sender_jid="other.example.com", payload="x"))
        == []
    )
    assert queue.load().tasks == {}


async def test_pep_requires_allowed_jid(tmp_path: Path) -> None:
    config = PubSubConfig(
        pep=PepConfig(
            enabled=True,
            allowed_jids=["alice@example.com"],
            event_types=["mood"],
            jid="alice@example.com",
        )
    )
    manager, queue = _manager(tmp_path, config)
    assert (
        await manager.handle(
            PubSubEvent(
                node="http://jabber.org/protocol/mood",
                sender_jid="mallory@example.com",
                payload="<mood/>",
            )
        )
        == []
    )
    assert queue.load().tasks == {}

    tasks = await manager.handle(
        PubSubEvent(
            node="http://jabber.org/protocol/mood",
            sender_jid="alice@example.com",
            payload="<mood/>",
        )
    )
    assert len(tasks) == 1


async def test_pep_ignores_unconfigured_event_type(tmp_path: Path) -> None:
    config = PubSubConfig(
        pep=PepConfig(
            enabled=True,
            allowed_jids=["alice@example.com"],
            event_types=["tune"],
            jid="alice@example.com",
        )
    )
    manager, _ = _manager(tmp_path, config)
    assert (
        await manager.handle(
            PubSubEvent(
                node="http://jabber.org/protocol/mood",
                sender_jid="alice@example.com",
                payload="<mood/>",
            )
        )
        == []
    )


async def test_deferred_disabled_drops_events(tmp_path: Path) -> None:
    config = PubSubConfig(
        subscriptions=[
            PubSubSubscriptionConfig(
                id="news",
                service="pubsub.example.com",
                node="news",
                jid="alice@example.com",
            )
        ]
    )
    manager = PubSubTriggerManager(config, _queue(tmp_path, enabled=False))
    assert (
        await manager.handle(PubSubEvent(node="news", sender_jid="pubsub.example.com", payload="x"))
        == []
    )
