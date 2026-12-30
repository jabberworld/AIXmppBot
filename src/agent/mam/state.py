"""Persistent MAM sync cursors and bootstrap state."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class MamScopeState:
    scope: str
    kind: str = ""
    target_jid: str = ""
    with_jid: str = ""
    last_timestamp: str = ""
    last_archive_id: str = ""
    last_sync_at: str = ""
    last_error: str = ""
    has_more: bool = False
    bootstrap_done: bool = False
    bootstrap_suppressed: bool = False
    backfill_oldest: str = ""
    backfill_done: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "kind": self.kind,
            "target_jid": self.target_jid,
            "with_jid": self.with_jid,
            "last_timestamp": self.last_timestamp,
            "last_archive_id": self.last_archive_id,
            "last_sync_at": self.last_sync_at,
            "last_error": self.last_error,
            "has_more": self.has_more,
            "bootstrap_done": self.bootstrap_done,
            "bootstrap_suppressed": self.bootstrap_suppressed,
            "backfill_oldest": self.backfill_oldest,
            "backfill_done": self.backfill_done,
        }

    @classmethod
    def from_dict(cls, scope: str, data: dict[str, Any]) -> MamScopeState:
        return cls(
            scope=scope,
            kind=str(data.get("kind", "")),
            target_jid=str(data.get("target_jid", "")),
            with_jid=str(data.get("with_jid", "")),
            last_timestamp=str(data.get("last_timestamp", "")),
            last_archive_id=str(data.get("last_archive_id", "")),
            last_sync_at=str(data.get("last_sync_at", "")),
            last_error=str(data.get("last_error", "")),
            has_more=bool(data.get("has_more", False)),
            bootstrap_done=bool(data.get("bootstrap_done", False)),
            bootstrap_suppressed=bool(data.get("bootstrap_suppressed", False)),
            backfill_oldest=str(data.get("backfill_oldest", "")),
            backfill_done=bool(data.get("backfill_done", False)),
        )


@dataclass
class MamStateStore:
    path: Path
    states: dict[str, MamScopeState] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.states is None:
            self.states = {}

    def load(self) -> MamStateStore:
        self.states = {}
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt MAM state store at %s", self.path)
            return self
        scopes = raw.get("scopes", {}) if isinstance(raw, dict) else {}
        if not isinstance(scopes, dict):
            return self
        for scope, data in scopes.items():
            if isinstance(data, dict):
                self.states[str(scope)] = MamScopeState.from_dict(str(scope), data)
        return self

    def get(self, scope: str) -> MamScopeState | None:
        return self.states.get(scope)

    def get_or_create(self, scope: str) -> MamScopeState:
        state = self.states.get(scope)
        if state is None:
            state = MamScopeState(scope=scope)
            self.states[scope] = state
        return state

    def save(self, state: MamScopeState) -> None:
        self.states[state.scope] = state
        self._flush()

    def remove(self, scope: str) -> None:
        if self.states.pop(scope, None) is not None:
            self._flush()

    def all(self) -> list[MamScopeState]:
        return list(self.states.values())

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"scopes": {scope: state.to_dict() for scope, state in self.states.items()}}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)
