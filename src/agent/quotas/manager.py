"""Token quota enforcement (SPEC §49).

The manager checks the estimated cost of an LLM call against the global daily
budget and the caller's per-user budget, then records the actual usage reported
by the provider. ``on_exceed`` can reject the turn or fall back to the light
model tier.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from agent.config.models import QuotaConfig
from agent.i18n import get_translator
from agent.llm.base import ChatMessage, Usage
from agent.llm.tokenizer import TokenEstimator
from agent.quotas.cost import CostCalculator
from agent.quotas.store import SQLiteUsageStore, UsageTotals, utc_day


class QuotaAction(StrEnum):
    ALLOW = "allow"
    FALLBACK = "fallback"
    REJECT = "reject"


@dataclass(frozen=True)
class QuotaDecision:
    action: QuotaAction
    tier: str
    message: str = ""
    reason: str = ""
    used: int = 0
    limit: int = 0


@dataclass(frozen=True)
class QuotaSnapshot:
    enabled: bool
    day: str
    global_usage: UsageTotals
    user_usage: UsageTotals
    room_usage: UsageTotals
    daily_limit: int
    user_daily_limit: int
    costs_enabled: bool = False


@dataclass
class QuotaGuard:
    """Per-turn quota view bound to one actor and optional room."""

    manager: QuotaManager
    actor: str
    room: str | None
    light_available: bool

    async def before_call(
        self,
        messages: Sequence[ChatMessage],
        *,
        tier: str,
        max_tokens: int | None,
    ) -> QuotaDecision:
        estimated = self.manager.estimator.count_messages(list(messages))
        estimated += max_tokens or 0
        return await self.manager.check(
            actor=self.actor,
            room=self.room,
            estimated_tokens=estimated,
            tier=tier,
            light_available=self.light_available,
        )

    async def after_call(self, usage: Usage, model: str = "") -> None:
        await self.manager.record(actor=self.actor, room=self.room, usage=usage, model=model)


@dataclass
class QuotaManager:
    config: QuotaConfig
    store: SQLiteUsageStore
    estimator: TokenEstimator
    day_provider: Callable[[], str] = field(default=utc_day)
    cost_calculator: CostCalculator | None = None

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    async def initialize(self) -> None:
        await self.store.initialize()

    async def snapshot(self, *, actor: str, room: str | None = None) -> QuotaSnapshot:
        day = self.day_provider()
        scopes = ["global", f"user:{actor}"]
        if room:
            scopes.append(f"room:{room}")
        totals = await self.store.get_many(day, scopes)
        return QuotaSnapshot(
            enabled=self.enabled,
            day=day,
            global_usage=totals.get("global", UsageTotals()),
            user_usage=totals.get(f"user:{actor}", UsageTotals()),
            room_usage=totals.get(f"room:{room}", UsageTotals()) if room else UsageTotals(),
            daily_limit=self.config.daily_tokens,
            user_daily_limit=self.config.per_user_daily_tokens,
            costs_enabled=bool(self.cost_calculator and self.cost_calculator.enabled),
        )

    def for_turn(
        self,
        *,
        actor: str,
        room: str | None,
        light_available: bool,
    ) -> QuotaGuard:
        return QuotaGuard(
            manager=self,
            actor=actor,
            room=room,
            light_available=light_available,
        )

    async def check(
        self,
        *,
        actor: str,
        room: str | None,
        estimated_tokens: int,
        tier: str,
        light_available: bool,
    ) -> QuotaDecision:
        if not self.enabled:
            return QuotaDecision(action=QuotaAction.ALLOW, tier=tier)
        day = self.day_provider()
        scopes = ["global", f"user:{actor}"]
        if room:
            scopes.append(f"room:{room}")
        totals = await self.store.get_many(day, scopes)
        global_used = totals.get("global", UsageTotals()).total
        user_used = totals.get(f"user:{actor}", UsageTotals()).total

        reason = ""
        used = 0
        limit = 0
        if self.config.daily_tokens > 0 and (
            global_used + estimated_tokens > self.config.daily_tokens
        ):
            reason, used, limit = "global", global_used, self.config.daily_tokens
        elif self.config.per_user_daily_tokens > 0 and (
            user_used + estimated_tokens > self.config.per_user_daily_tokens
        ):
            reason, used, limit = "user", user_used, self.config.per_user_daily_tokens

        if not reason:
            return QuotaDecision(action=QuotaAction.ALLOW, tier=tier)

        if self.config.on_exceed == "fallback_light" and tier != "light" and light_available:
            return QuotaDecision(
                action=QuotaAction.FALLBACK,
                tier="light",
                reason=reason,
                used=used,
                limit=limit,
            )
        key = "quota.exceeded_global" if reason == "global" else "quota.exceeded_user"
        message = get_translator().t(key, used=used, limit=limit)
        return QuotaDecision(
            action=QuotaAction.REJECT,
            tier=tier,
            message=message,
            reason=reason,
            used=used,
            limit=limit,
        )

    async def record(
        self,
        *,
        actor: str,
        room: str | None,
        usage: Usage,
        model: str = "",
    ) -> None:
        if not self.enabled:
            return
        day = self.day_provider()
        scopes = ["global", f"user:{actor}"]
        if room:
            scopes.append(f"room:{room}")
        cost = self._cost(model, usage)
        for scope in scopes:
            await self.store.add(
                day,
                scope,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_usd=cost,
            )

    async def record_global(self, usage: Usage, model: str = "") -> None:
        if not self.enabled:
            return
        await self.store.add(
            self.day_provider(),
            "global",
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=self._cost(model, usage),
        )

    def _cost(self, model: str, usage: Usage) -> float:
        if self.cost_calculator is None:
            return 0.0
        return self.cost_calculator.cost(model, usage)

    async def aclose(self) -> None:
        await self.store.aclose()
