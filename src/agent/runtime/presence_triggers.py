"""Presence-based proactive triggers (SPEC §39).

A trigger fires on a contact's online/offline transition, not on the initial
presence observed after the agent starts. The last known availability is kept in
``data/state/presence.json`` so a restart does not replay old transitions.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from agent.config.models import PresenceTriggerConfig
from agent.security.authorization import bare_jid

log = logging.getLogger(__name__)

Runner = Callable[[PresenceTriggerConfig], Awaitable[None]]


@dataclass
class PresenceStateStore:
    path: Path
    available: dict[str, bool] = field(default_factory=dict)

    def load(self) -> PresenceStateStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt presence state at %s", self.path)
            return self
        if isinstance(raw, dict):
            self.available = {
                str(jid): bool(value) for jid, value in raw.items() if isinstance(value, bool)
            }
        return self

    def set_available(self, jid: str, available: bool) -> None:
        key = bare_jid(jid)
        if self.available.get(key) == available:
            return
        self.available[key] = available
        self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.available, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)


@dataclass
class PresenceTriggerManager:
    triggers: list[PresenceTriggerConfig]
    state: PresenceStateStore
    runner: Runner
    is_allowed: Callable[[str], bool] | None = None

    async def handle(self, jid: str, available: bool) -> list[str]:
        bare = bare_jid(jid)
        if not bare:
            return []
        if self.is_allowed is not None and not self.is_allowed(bare):
            return []
        previous = self.state.available.get(bare)
        self.state.set_available(bare, available)
        if previous is None or previous == available:
            return []
        event = "online" if available else "offline"
        fired: list[str] = []
        for trigger in self.triggers:
            if not trigger.enabled or trigger.event != event:
                continue
            if bare_jid(trigger.jid) != bare:
                continue
            try:
                await self.runner(trigger)
            except Exception:  # noqa: BLE001 - one trigger must not stop presence handling
                log.exception("Presence trigger %s failed", trigger.id)
            fired.append(trigger.id)
        return fired
