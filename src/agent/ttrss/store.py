"""Persistent TTRSS accounts and content watches."""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from agent.security.authorization import bare_jid
from agent.security.credentials import Redactor

log = logging.getLogger(__name__)


def user_account_scope(jid: str) -> str:
    return f"user:{bare_jid(jid)}"


def room_account_scope(room_jid: str) -> str:
    return f"room:{room_jid.strip().lower()}"


@dataclass(frozen=True)
class TtrssAccount:
    scope: str
    base_url: str
    username: str
    password: str
    verify_tls: bool = True
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "base_url": self.base_url,
            "username": self.username,
            "password": self.password,
            "verify_tls": self.verify_tls,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> TtrssAccount:
        return cls(
            scope=str(data["scope"]),
            base_url=str(data["base_url"]),
            username=str(data.get("username", "")),
            password=str(data.get("password", "")),
            verify_tls=bool(data.get("verify_tls", True)),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass
class TtrssAccountStore:
    path: Path
    accounts: dict[str, TtrssAccount] = field(default_factory=dict)
    redactor: Redactor | None = None

    def load(self) -> TtrssAccountStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt TTRSS account store at %s", self.path)
            return self
        values = raw.get("accounts", {}) if isinstance(raw, dict) else {}
        if not isinstance(values, dict):
            return self
        for scope, entry in values.items():
            if not isinstance(entry, dict):
                continue
            try:
                account = TtrssAccount.from_dict(entry)
            except Exception:  # noqa: BLE001 - skip corrupt account
                continue
            self.accounts[str(scope)] = account
            if self.redactor is not None:
                self.redactor.register(account.password)
        return self

    def get(self, scope: str) -> TtrssAccount | None:
        return self.accounts.get(scope)

    def set(self, account: TtrssAccount) -> None:
        self.accounts[account.scope] = account
        if self.redactor is not None:
            self.redactor.register(account.password)
        self._flush()

    def remove(self, scope: str) -> bool:
        if self.accounts.pop(scope, None) is None:
            return False
        self._flush()
        return True

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "accounts": {scope: account.to_dict() for scope, account in self.accounts.items()}
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass


@dataclass
class TtrssWatch:
    id: str
    account_scope: str
    room_jid: str = ""
    target_jid: str = ""
    target_nick: str = ""
    target_identity: str = ""
    feed_id: int | None = None
    category_id: int | None = None
    interval_seconds: int = 900
    deliver: str = "room"
    prompt: str = ""
    last_seen_article_id: int = 0
    initialized: bool = False
    last_polled_at: str = ""
    created_at: str = ""
    enabled: bool = True

    @property
    def is_cat(self) -> bool:
        return self.category_id is not None

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "account_scope": self.account_scope,
            "room_jid": self.room_jid,
            "target_jid": self.target_jid,
            "target_nick": self.target_nick,
            "target_identity": self.target_identity,
            "feed_id": self.feed_id,
            "category_id": self.category_id,
            "interval_seconds": self.interval_seconds,
            "deliver": self.deliver,
            "prompt": self.prompt,
            "last_seen_article_id": self.last_seen_article_id,
            "initialized": self.initialized,
            "last_polled_at": self.last_polled_at,
            "created_at": self.created_at,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> TtrssWatch:
        feed = data.get("feed_id")
        category = data.get("category_id")
        return cls(
            id=str(data["id"]),
            account_scope=str(data["account_scope"]),
            room_jid=str(data.get("room_jid", "")),
            target_jid=str(data.get("target_jid", "")),
            target_nick=str(data.get("target_nick", "")),
            target_identity=str(data.get("target_identity", "")),
            feed_id=_optional_int(feed),
            category_id=_optional_int(category),
            interval_seconds=int(str(data.get("interval_seconds", 900) or 900)),
            deliver=str(data.get("deliver", "room")),
            prompt=str(data.get("prompt", "")),
            last_seen_article_id=int(str(data.get("last_seen_article_id", 0) or 0)),
            initialized=bool(data.get("initialized", False)),
            last_polled_at=str(data.get("last_polled_at", "")),
            created_at=str(data.get("created_at", "")),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass
class TtrssWatchStore:
    path: Path
    items: dict[str, TtrssWatch] = field(default_factory=dict)

    def load(self) -> TtrssWatchStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt TTRSS watch store at %s", self.path)
            return self
        for entry in raw.get("watches", []) if isinstance(raw, dict) else []:
            if not isinstance(entry, dict):
                continue
            try:
                watch = TtrssWatch.from_dict(entry)
            except Exception:  # noqa: BLE001 - skip corrupt watch
                continue
            self.items[watch.id] = watch
        return self

    def add(self, watch: TtrssWatch) -> None:
        self.items[watch.id] = watch
        self._flush()

    def remove(self, watch_id: str) -> bool:
        if self.items.pop(watch_id, None) is None:
            return False
        self._flush()
        return True

    def all(self) -> list[TtrssWatch]:
        return list(self.items.values())

    def for_scope(self, scope: str) -> list[TtrssWatch]:
        return [item for item in self.items.values() if item.account_scope == scope]

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"watches": [item.to_dict() for item in self.items.values()]}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)


def new_watch_id() -> str:
    return f"tw_{uuid.uuid4().hex}"


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    return int(str(value))
