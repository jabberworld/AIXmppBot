"""Model cost estimation from configured per-million token prices."""

from __future__ import annotations

from agent.config.models import CostConfig, ModelPrice
from agent.llm.base import Usage


class CostCalculator:
    def __init__(self, config: CostConfig) -> None:
        self.config = config

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def cost(self, model: str, usage: Usage) -> float:
        if not self.enabled:
            return 0.0
        price = self._price(model)
        if price is None:
            return 0.0
        return (
            usage.input_tokens * price.input_per_million
            + usage.output_tokens * price.output_per_million
        ) / 1_000_000

    def _price(self, model: str) -> ModelPrice | None:
        if not model:
            return None
        if model in self.config.models:
            return self.config.models[model]
        if ":" in model:
            suffix = model.split(":", 1)[1]
            if suffix in self.config.models:
                return self.config.models[suffix]
        return None
