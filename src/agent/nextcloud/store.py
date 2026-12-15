"""Persistent Nextcloud accounts and calendar reminder state."""

from __future__ import annotations

import json
import logging
import os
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
class NextcloudAccount:
    scope: str
    base_url: str
    username: str
    password: str
    addressbook_href: str = ""
    addressbook_name: str = ""
    calendar_href: str = ""
    calendar_name: str = ""
    task_calendar_href: str = ""
    task_calendar_name: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "base_url": self.base_url,
            "username": self.username,
            "password": self.password,
            "addressbook_href": self.addressbook_href,
            "addressbook_name": self.addressbook_name,
            "calendar_href": self.calendar_href,
            "calendar_name": self.calendar_name,
            "task_calendar_href": self.task_calendar_href,
            "task_calendar_name": self.task_calendar_name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> NextcloudAccount:
        return cls(
            scope=str(data["scope"]),
            base_url=str(data["base_url"]),
            username=str(data["username"]),
            password=str(data["password"]),
            addressbook_href=str(data.get("addressbook_href", "")),
            addressbook_name=str(data.get("addressbook_name", "")),
            calendar_href=str(data.get("calendar_href", "")),
            calendar_name=str(data.get("calendar_name", "")),
            task_calendar_href=str(data.get("task_calendar_href", "")),
            task_calendar_name=str(data.get("task_calendar_name", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass
class NextcloudAccountStore:
    path: Path
    accounts: dict[str, NextcloudAccount] = field(default_factory=dict)
    redactor: Redactor | None = None

    def load(self) -> NextcloudAccountStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt Nextcloud account store at %s", self.path)
            return self
        values = raw.get("accounts", {}) if isinstance(raw, dict) else {}
        if not isinstance(values, dict):
            return self
        for scope, entry in values.items():
            if not isinstance(entry, dict):
                continue
            try:
                account = NextcloudAccount.from_dict(entry)
            except Exception:  # noqa: BLE001 - skip corrupt account
                continue
            self.accounts[str(scope)] = account
            if self.redactor is not None:
                self.redactor.register(account.password)
        return self

    def get(self, scope: str) -> NextcloudAccount | None:
        return self.accounts.get(scope)

    def set(self, account: NextcloudAccount) -> None:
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
class NextcloudStateStore:
    """Delivery targets for bot-created events and deduplication state."""

    path: Path
    targets: dict[str, dict[str, str]] = field(default_factory=dict)
    notified: dict[str, str] = field(default_factory=dict)
    max_notified: int = 2000

    def load(self) -> NextcloudStateStore:
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt Nextcloud state at %s", self.path)
            return self
        if not isinstance(raw, dict):
            return self
        targets = raw.get("targets", {})
        if isinstance(targets, dict):
            for key, value in targets.items():
                if isinstance(value, dict):
                    self.targets[str(key)] = {str(k): str(v) for k, v in value.items()}
        notified = raw.get("notified", {})
        if isinstance(notified, dict):
            for key, value in notified.items():
                self.notified[str(key)] = str(value)
        return self

    def set_target(self, key: str, target: dict[str, str]) -> None:
        self.targets[key] = dict(target)
        self._flush()

    def target_for(self, key: str) -> dict[str, str] | None:
        return self.targets.get(key)

    def is_notified(self, key: str) -> bool:
        return key in self.notified

    def mark_notified(self, key: str, when: str) -> None:
        self.notified[key] = when
        if len(self.notified) > self.max_notified:
            ordered = sorted(self.notified.items(), key=lambda item: item[1])
            for old_key, _ in ordered[: len(self.notified) - self.max_notified]:
                self.notified.pop(old_key, None)
        self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"targets": self.targets, "notified": self.notified}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
