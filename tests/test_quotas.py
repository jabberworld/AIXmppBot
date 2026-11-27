"""SQLite usage ledger and quota enforcement (SPEC §49, §57)."""

from __future__ import annotations

from pathlib import Path

from agent.config.models import QuotaConfig
from agent.llm.base import ChatMessage, Usage
from agent.llm.tokenizer import TokenEstimator
from agent.quotas.manager import QuotaAction, QuotaManager
from agent.quotas.store import SQLiteUsageStore
from agent.runtime.loop import AgentLoop
from agent.skills.base import SkillContext
from agent.skills.registry import SkillRegistry


def _manager(tmp_path: Path, **overrides: object) -> tuple[QuotaManager, SQLiteUsageStore]:
    config = QuotaConfig(
        enabled=True,
        daily_tokens=100,
        per_user_daily_tokens=50,
        on_exceed="reject",
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    store = SQLiteUsageStore(tmp_path / "usage.db")
    manager = QuotaManager(
        config,
        store,
        TokenEstimator("test"),
        day_provider=lambda: "2026-01-01",
    )
    return manager, store


async def test_store_accumulates_and_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "usage.db"
    store = SQLiteUsageStore(path)
    await store.add("2026-01-01", "global", input_tokens=10, output_tokens=5)
    await store.add("2026-01-01", "global", input_tokens=5, output_tokens=1)

    totals = await store.get("2026-01-01", "global")
    assert totals.input_tokens == 15
    assert totals.output_tokens == 6
    assert totals.total == 21

    reopened = SQLiteUsageStore(path)
    assert (await reopened.get("2026-01-01", "global")).total == 21


async def test_per_user_and_global_limits(tmp_path: Path) -> None:
    manager, _ = _manager(tmp_path)

    allowed = await manager.check(
        actor="alice@example.com",
        room=None,
        estimated_tokens=10,
        tier="standard",
        light_available=True,
    )
    assert allowed.action is QuotaAction.ALLOW

    await manager.record(
        actor="alice@example.com",
        room=None,
        usage=Usage(input_tokens=40, output_tokens=10),
    )
    denied = await manager.check(
        actor="alice@example.com",
        room=None,
        estimated_tokens=5,
        tier="standard",
        light_available=True,
    )
    assert denied.action is QuotaAction.REJECT
    assert denied.reason == "user"

    # Bob is unaffected by Alice's per-user budget, but not by a full global one.
    assert (
        await manager.check(
            actor="bob@example.com",
            room=None,
            estimated_tokens=1,
            tier="standard",
            light_available=True,
        )
    ).action is QuotaAction.ALLOW
    await manager.record(
        actor="bob@example.com",
        room=None,
        usage=Usage(input_tokens=40, output_tokens=10),
    )
    global_denied = await manager.check(
        actor="bob@example.com",
        room=None,
        estimated_tokens=1,
        tier="standard",
        light_available=True,
    )
    assert global_denied.action is QuotaAction.REJECT
    assert global_denied.reason == "global"


async def test_fallback_light_requires_configured_tier(tmp_path: Path) -> None:
    manager, _ = _manager(tmp_path, on_exceed="fallback_light", daily_tokens=10)
    await manager.record(actor="alice@example.com", room=None, usage=Usage(input_tokens=10))

    fallback = await manager.check(
        actor="alice@example.com",
        room=None,
        estimated_tokens=1,
        tier="standard",
        light_available=True,
    )
    assert fallback.action is QuotaAction.FALLBACK
    assert fallback.tier == "light"

    rejected = await manager.check(
        actor="alice@example.com",
        room=None,
        estimated_tokens=1,
        tier="heavy",
        light_available=False,
    )
    assert rejected.action is QuotaAction.REJECT


async def test_room_usage_is_recorded(tmp_path: Path) -> None:
    manager, store = _manager(tmp_path)
    await manager.record(
        actor="alice@example.com",
        room="room@conference.example.com",
        usage=Usage(input_tokens=3, output_tokens=4),
    )
    snapshot = await manager.snapshot(actor="alice@example.com", room="room@conference.example.com")
    assert snapshot.global_usage.total == 7
    assert snapshot.user_usage.total == 7
    assert snapshot.room_usage.total == 7


async def test_agent_loop_rejects_before_calling_the_model(tmp_path: Path) -> None:
    from tests.conftest import FakeLLMClient
    from tests.test_runtime import FakeRouter

    manager, _ = _manager(tmp_path, daily_tokens=1, per_user_daily_tokens=1)
    client = FakeLLMClient()
    loop = AgentLoop(
        FakeRouter(client),
        SkillRegistry(),
        quota=manager.for_turn(  # type: ignore[arg-type]
            actor="alice@example.com", room=None, light_available=True
        ),
    )
    outcome = await loop.run(
        [ChatMessage(role="user", content="hello")], SkillContext(jid="alice@example.com")
    )

    assert outcome.quota_exceeded
    assert "quota" in outcome.content.lower() or "квота" in outcome.content.lower()
    assert client.calls == []


async def test_agent_loop_records_usage(tmp_path: Path) -> None:
    from tests.conftest import FakeLLMClient
    from tests.test_runtime import FakeRouter

    manager, store = _manager(tmp_path, daily_tokens=1000, per_user_daily_tokens=1000)
    client = FakeLLMClient()
    client.queue_text("hello")
    loop = AgentLoop(
        FakeRouter(client),
        SkillRegistry(),
        quota=manager.for_turn(  # type: ignore[arg-type]
            actor="alice@example.com", room=None, light_available=True
        ),
    )
    outcome = await loop.run(
        [ChatMessage(role="user", content="hi")], SkillContext(jid="alice@example.com")
    )

    assert outcome.content == "hello"
    assert (await store.get("2026-01-01", "global")).total > 0


async def test_runtime_rejects_when_quota_exhausted(tmp_path: Path) -> None:
    from agent.memory.store import DataLayout, FilesystemSessionStore
    from agent.runtime.runtime import AgentRuntime
    from agent.skills.registry import SkillRegistry
    from tests.conftest import FakeLLMClient, make_config
    from tests.test_runtime import FakeRouter

    manager, _ = _manager(tmp_path, daily_tokens=1, per_user_daily_tokens=1)
    config = make_config()
    config.quotas = manager.config
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    client = FakeLLMClient()
    client.queue_text("the model should not be called")
    runtime = AgentRuntime(
        config,
        FakeRouter(client),  # type: ignore[arg-type]
        SkillRegistry(),
        store,
        layout,
        quota=manager,
    )

    reply = await runtime.handle_dm("alice@example.com", "hello")

    assert reply is not None
    assert "quota" in reply.lower() or "квота" in reply.lower()
    assert client.calls == []


def test_usage_command_shows_sqlite_snapshot(tmp_path: Path) -> None:
    from agent.i18n import Translator
    from agent.llm.tokenizer import TokenEstimator
    from agent.memory.store import DataLayout, FilesystemSessionStore
    from agent.quotas.manager import QuotaSnapshot
    from agent.quotas.store import UsageTotals
    from agent.runtime.commands import CommandContext, CommandHandler
    from agent.runtime.sessions import Session
    from tests.conftest import make_config

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    session = Session.load(
        layout.scope_for_user("alice@example.com"),
        store,
        TokenEstimator("test"),
        budget=1000,
    )
    snapshot = QuotaSnapshot(
        enabled=True,
        day="2026-01-01",
        global_usage=UsageTotals(input_tokens=10, output_tokens=5),
        user_usage=UsageTotals(input_tokens=3, output_tokens=2),
        room_usage=UsageTotals(),
        daily_limit=100,
        user_daily_limit=50,
    )
    context = CommandContext(
        session=session,
        config=config,
        jid="alice@example.com",
        translator=Translator("en"),
        quota=snapshot,
    )
    result = CommandHandler(config, translator=Translator("en")).dispatch("/usage", context)
    assert result is not None
    assert "2026-01-01" in result.reply
    assert "15/100" in result.reply
    assert "5/50" in result.reply


def test_cost_calculator_uses_per_million_prices() -> None:
    from agent.config.models import CostConfig, ModelPrice
    from agent.quotas.cost import CostCalculator

    calculator = CostCalculator(
        CostConfig(
            enabled=True,
            models={"test-model": ModelPrice(input_per_million=2.0, output_per_million=8.0)},
        )
    )
    cost = calculator.cost("test-model", Usage(input_tokens=1_000_000, output_tokens=500_000))
    assert cost == 6.0
    # provider-prefixed names resolve to the same price
    assert calculator.cost("p:test-model", Usage(input_tokens=1_000_000)) == 2.0
    assert calculator.cost("unknown", Usage(input_tokens=100)) == 0.0


async def test_manager_records_cost(tmp_path: Path) -> None:
    from agent.config.models import CostConfig, ModelPrice
    from agent.quotas.cost import CostCalculator

    manager, _ = _manager(tmp_path)
    manager.cost_calculator = CostCalculator(
        CostConfig(
            enabled=True,
            models={"test-model": ModelPrice(input_per_million=1.0, output_per_million=1.0)},
        )
    )
    await manager.record(
        actor="alice@example.com",
        room=None,
        usage=Usage(input_tokens=1_000_000, output_tokens=1_000_000),
        model="test-model",
    )
    snapshot = await manager.snapshot(actor="alice@example.com")
    assert snapshot.costs_enabled
    assert snapshot.global_usage.cost_usd == 2.0
    assert snapshot.user_usage.cost_usd == 2.0


def test_cost_command_shows_today_cost(tmp_path: Path) -> None:
    from agent.i18n import Translator
    from agent.llm.tokenizer import TokenEstimator
    from agent.memory.store import DataLayout, FilesystemSessionStore
    from agent.quotas.manager import QuotaSnapshot
    from agent.quotas.store import UsageTotals
    from agent.runtime.commands import CommandContext, CommandHandler
    from agent.runtime.sessions import Session
    from tests.conftest import make_config

    config = make_config()
    layout = DataLayout(tmp_path / "data")
    store = FilesystemSessionStore(layout.memory_dir)
    session = Session.load(
        layout.scope_for_user("alice@example.com"),
        store,
        TokenEstimator("test"),
        budget=1000,
    )
    snapshot = QuotaSnapshot(
        enabled=True,
        day="2026-01-01",
        global_usage=UsageTotals(cost_usd=1.25),
        user_usage=UsageTotals(cost_usd=0.5),
        room_usage=UsageTotals(),
        daily_limit=100,
        user_daily_limit=50,
        costs_enabled=True,
    )
    context = CommandContext(
        session=session,
        config=config,
        jid="alice@example.com",
        translator=Translator("en"),
        quota=snapshot,
    )
    result = CommandHandler(config, translator=Translator("en")).dispatch("/cost", context)
    assert result is not None
    assert "1.2500" in result.reply
    assert "0.5000" in result.reply


async def test_usage_store_migrates_old_schema(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "usage.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE usage (day TEXT NOT NULL, scope TEXT NOT NULL, "
            "input_tokens INTEGER NOT NULL DEFAULT 0, "
            "output_tokens INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, scope))"
        )
        connection.execute(
            "INSERT INTO usage (day, scope, input_tokens, output_tokens) VALUES (?, ?, ?, ?)",
            ("2026-01-01", "global", 1, 2),
        )

    store = SQLiteUsageStore(path)
    await store.add("2026-01-01", "global", cost_usd=0.25)
    totals = await store.get("2026-01-01", "global")
    assert totals.input_tokens == 1
    assert totals.output_tokens == 2
    assert totals.cost_usd == 0.25
