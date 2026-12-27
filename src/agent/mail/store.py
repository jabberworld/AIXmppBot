"""Persistent email accounts, mail watches and reply-tracking state."""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.security.authorization import bare_jid
from agent.security.credentials import Redactor

log = logging.getLogger(__name__)


def user_account_scope(jid: str) -> str:
    return f"user:{bare_jid(jid)}"


def room_account_scope(room_jid: str) -> str:
    return f"room:{room_jid.strip().lower()}"


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


@dataclass(frozen=True)
class MailAccount:
    scope: str
    email: str
    username: str
    password: str
    protocol: str = "imap"
    incoming_host: str = ""
    incoming_port: int = 993
    incoming_security: str = "ssl"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "ssl"
    display_name: str = ""
    default_folder: str = "INBOX"
    allow_unattended_send: bool = False
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "email": self.email,
            "username": self.username,
            "password": self.password,
            "protocol": self.protocol,
            "incoming_host": self.incoming_host,
            "incoming_port": self.incoming_port,
            "incoming_security": self.incoming_security,
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "smtp_security": self.smtp_security,
            "display_name": self.display_name,
            "default_folder": self.default_folder,
            "allow_unattended_send": self.allow_unattended_send,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MailAccount:
        return cls(
            scope=str(data["scope"]),
            email=str(data["email"]),
            username=str(data["username"]),
            password=str(data["password"]),
            protocol=str(data.get("protocol", "imap")).lower(),
            incoming_host=str(data.get("incoming_host", "")),
            incoming_port=int(data.get("incoming_port", 993) or 993),
            incoming_security=str(data.get("incoming_security", "ssl")).lower(),
            smtp_host=str(data.get("smtp_host", "")),
            smtp_port=int(data.get("smtp_port", 465) or 465),
            smtp_security=str(data.get("smtp_security", "ssl")).lower(),
            display_name=str(data.get("display_name", "")),
            default_folder=str(data.get("default_folder", "INBOX") or "INBOX"),
            allow_unattended_send=bool(data.get("allow_unattended_send", False)),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass
class MailAccountStore:
    path: Path
    accounts: dict[str, MailAccount] = field(default_factory=dict)
    redactor: Redactor | None = None

    def load(self) -> MailAccountStore:
        self.accounts = {}
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt email account store at %s", self.path)
            return self
        values = raw.get("accounts", {}) if isinstance(raw, dict) else {}
        if not isinstance(values, dict):
            return self
        for scope, entry in values.items():
            if not isinstance(entry, dict):
                continue
            try:
                account = MailAccount.from_dict(entry)
            except Exception:  # noqa: BLE001 - skip corrupt account
                continue
            self.accounts[str(scope)] = account
            if self.redactor is not None:
                self.redactor.register(account.password)
        return self

    def get(self, scope: str) -> MailAccount | None:
        return self.accounts.get(scope)

    def set(self, account: MailAccount) -> None:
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
        _write_json(
            self.path,
            {"accounts": {scope: account.to_dict() for scope, account in self.accounts.items()}},
        )


@dataclass
class MailWatch:
    id: str
    account_scope: str
    folder: str = "INBOX"
    query: str = ""
    interval_seconds: int = 900
    deliver: str = "dm"
    room_jid: str = ""
    target_jid: str = ""
    target_nick: str = ""
    target_identity: str = ""
    cursor: dict[str, Any] = field(default_factory=dict)
    initialized: bool = False
    last_polled_at: str = ""
    created_at: str = ""
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "account_scope": self.account_scope,
            "folder": self.folder,
            "query": self.query,
            "interval_seconds": self.interval_seconds,
            "deliver": self.deliver,
            "room_jid": self.room_jid,
            "target_jid": self.target_jid,
            "target_nick": self.target_nick,
            "target_identity": self.target_identity,
            "cursor": self.cursor,
            "initialized": self.initialized,
            "last_polled_at": self.last_polled_at,
            "created_at": self.created_at,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MailWatch:
        cursor = data.get("cursor")
        return cls(
            id=str(data["id"]),
            account_scope=str(data["account_scope"]),
            folder=str(data.get("folder", "INBOX") or "INBOX"),
            query=str(data.get("query", "")),
            interval_seconds=int(data.get("interval_seconds", 900) or 900),
            deliver=str(data.get("deliver", "dm")),
            room_jid=str(data.get("room_jid", "")),
            target_jid=str(data.get("target_jid", "")),
            target_nick=str(data.get("target_nick", "")),
            target_identity=str(data.get("target_identity", "")),
            cursor=dict(cursor) if isinstance(cursor, dict) else {},
            initialized=bool(data.get("initialized", False)),
            last_polled_at=str(data.get("last_polled_at", "")),
            created_at=str(data.get("created_at", "")),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass
class ReplyTrack:
    id: str
    account_scope: str
    message_id: str
    subject: str = ""
    recipients: list[str] = field(default_factory=list)
    folder: str = "INBOX"
    cursor: dict[str, Any] = field(default_factory=dict)
    deliver: str = "dm"
    room_jid: str = ""
    target_jid: str = ""
    target_nick: str = ""
    target_identity: str = ""
    actor_key: str = ""
    last_polled_at: str = ""
    notified: bool = False
    notified_at: str = ""
    created_at: str = ""
    expires_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "account_scope": self.account_scope,
            "message_id": self.message_id,
            "subject": self.subject,
            "recipients": self.recipients,
            "folder": self.folder,
            "cursor": self.cursor,
            "deliver": self.deliver,
            "room_jid": self.room_jid,
            "target_jid": self.target_jid,
            "target_nick": self.target_nick,
            "target_identity": self.target_identity,
            "actor_key": self.actor_key,
            "last_polled_at": self.last_polled_at,
            "notified": self.notified,
            "notified_at": self.notified_at,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReplyTrack:
        cursor = data.get("cursor")
        recipients = data.get("recipients")
        return cls(
            id=str(data["id"]),
            account_scope=str(data["account_scope"]),
            message_id=str(data["message_id"]),
            subject=str(data.get("subject", "")),
            recipients=[str(item) for item in recipients] if isinstance(recipients, list) else [],
            folder=str(data.get("folder", "INBOX") or "INBOX"),
            cursor=dict(cursor) if isinstance(cursor, dict) else {},
            deliver=str(data.get("deliver", "dm")),
            room_jid=str(data.get("room_jid", "")),
            target_jid=str(data.get("target_jid", "")),
            target_nick=str(data.get("target_nick", "")),
            target_identity=str(data.get("target_identity", "")),
            actor_key=str(data.get("actor_key", "")),
            last_polled_at=str(data.get("last_polled_at", "")),
            notified=bool(data.get("notified", False)),
            notified_at=str(data.get("notified_at", "")),
            created_at=str(data.get("created_at", "")),
            expires_at=str(data.get("expires_at", "")),
        )


def new_watch_id() -> str:
    return f"watch_{uuid.uuid4().hex[:12]}"


def new_track_id() -> str:
    return f"track_{uuid.uuid4().hex[:12]}"


@dataclass
class MailWatchStore:
    path: Path
    watches: dict[str, MailWatch] = field(default_factory=dict)

    def load(self) -> MailWatchStore:
        self.watches = {}
        raw = _load_list_store(self.path, "watches")
        for entry in raw:
            try:
                watch = MailWatch.from_dict(entry)
            except Exception:  # noqa: BLE001 - skip corrupt watch
                continue
            self.watches[watch.id] = watch
        return self

    def all(self) -> list[MailWatch]:
        return list(self.watches.values())

    def for_scope(self, scope: str) -> list[MailWatch]:
        return [watch for watch in self.watches.values() if watch.account_scope == scope]

    def add(self, watch: MailWatch) -> None:
        self.watches[watch.id] = watch
        self._flush()

    def remove(self, watch_id: str) -> bool:
        if self.watches.pop(watch_id, None) is None:
            return False
        self._flush()
        return True

    def remove_for_scope(self, scope: str) -> None:
        removed = [
            watch_id for watch_id, watch in self.watches.items() if watch.account_scope == scope
        ]
        for watch_id in removed:
            self.watches.pop(watch_id, None)
        if removed:
            self._flush()

    def _flush(self) -> None:
        _write_json(self.path, {"watches": [item.to_dict() for item in self.watches.values()]})


@dataclass
class ReplyTrackStore:
    path: Path
    tracks: dict[str, ReplyTrack] = field(default_factory=dict)

    def load(self) -> ReplyTrackStore:
        self.tracks = {}
        raw = _load_list_store(self.path, "tracks")
        for entry in raw:
            try:
                track = ReplyTrack.from_dict(entry)
            except Exception:  # noqa: BLE001 - skip corrupt track
                continue
            self.tracks[track.id] = track
        return self

    def all(self) -> list[ReplyTrack]:
        return list(self.tracks.values())

    def for_scope(self, scope: str) -> list[ReplyTrack]:
        return [track for track in self.tracks.values() if track.account_scope == scope]

    def add(self, track: ReplyTrack) -> None:
        self.tracks[track.id] = track
        self._flush()

    def remove(self, track_id: str) -> bool:
        if self.tracks.pop(track_id, None) is None:
            return False
        self._flush()
        return True

    def remove_for_scope(self, scope: str) -> None:
        removed = [
            track_id for track_id, track in self.tracks.items() if track.account_scope == scope
        ]
        for track_id in removed:
            self.tracks.pop(track_id, None)
        if removed:
            self._flush()

    def _flush(self) -> None:
        _write_json(self.path, {"tracks": [item.to_dict() for item in self.tracks.values()]})


def _load_list_store(path: Path, key: str) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        log.warning("Ignoring corrupt email state store at %s", path)
        return []
    values = raw.get(key, []) if isinstance(raw, dict) else []
    if not isinstance(values, list):
        return []
    return [entry for entry in values if isinstance(entry, dict)]
