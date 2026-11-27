"""Persistent runtime skill enable/disable state.

Skill code itself is defined in configuration or built-ins; only the runtime
enabled/disabled flag is mutable. The flag is stored in ``data/state/skills.json``
so an administrative ``/skill disable`` survives a restart.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass
class SkillStateStore:
    path: Path
    disabled: set[str] = field(default_factory=set)

    def load(self) -> SkillStateStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt skill state at %s", self.path)
            return self
        if isinstance(raw, dict):
            values = raw.get("disabled", [])
            if isinstance(values, list):
                self.disabled = {str(name) for name in values if str(name).strip()}
        return self

    def is_enabled(self, name: str) -> bool:
        return name not in self.disabled

    def set_enabled(self, name: str, enabled: bool) -> None:
        if enabled:
            if name not in self.disabled:
                return
            self.disabled.discard(name)
        else:
            self.disabled.add(name)
        self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"disabled": sorted(self.disabled)}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)
