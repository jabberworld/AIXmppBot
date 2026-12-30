"""MAM synchronization, archive recall and session bootstrap."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from agent.config.models import MamConfig
from agent.mam.models import MAMMessage, MAMResult
from agent.mam.state import MamScopeState, MamStateStore
from agent.memory.archive import ArchiveMessage, ArchiveStore, archive_dedupe_key
from agent.memory.store import jid_to_dirname
from agent.security.credentials import Redactor
from agent.security.injection import sanitize_external
from agent.security.secrets import looks_like_secret

log = logging.getLogger(__name__)

_OVERLAP = timedelta(seconds=300)


class MamProvider(Protocol):
    async def fetch_mam(
        self,
        *,
        target_jid: str | None,
        with_jid: str | None,
        start: str,
        end: str | None,
        page_size: int,
        max_messages: int,
        timeout: float,
        fulltext: str = "",
    ) -> MAMResult: ...

    async def supports_mam_fulltext(self, target_jid: str | None) -> bool: ...


@dataclass
class MamSyncResult:
    scope: str
    ok: bool
    added: int = 0
    fetched: int = 0
    has_more: bool = False
    error: str = ""


@dataclass
class MamSearchResult:
    scope: str
    ok: bool
    messages: list[ArchiveMessage] = field(default_factory=list)
    cached_added: int = 0
    has_more: bool = False
    error: str = ""


def user_archive_scope(jid: str) -> str:
    return f"users/{jid_to_dirname(jid)}"


def room_archive_scope(room_jid: str) -> str:
    return f"rooms/{jid_to_dirname(room_jid)}"


def pm_archive_scope(room_jid: str, identity: str) -> str:
    return f"rooms/{jid_to_dirname(room_jid)}/pm/{jid_to_dirname(identity)}"


def scope_for_context(jid: str, room_jid: str | None, pm_identity: str) -> str:
    if room_jid and pm_identity:
        return pm_archive_scope(room_jid, pm_identity)
    if room_jid:
        return room_archive_scope(room_jid)
    return user_archive_scope(jid)


class MamService:
    def __init__(
        self,
        archive: ArchiveStore,
        state: MamStateStore,
        provider: MamProvider | None,
        config: MamConfig,
        *,
        redactor: Redactor | None = None,
        clock: Any | None = None,
    ) -> None:
        self.archive = archive
        self.state = state
        self.provider = provider
        self.config = config
        self.redactor = redactor
        self.clock = clock or (lambda: datetime.now(UTC))
        self._locks: dict[str, asyncio.Lock] = {}
        self._task: asyncio.Task[None] | None = None
        self._stopped = False

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled and self.provider is not None)

    def _lock(self, scope: str) -> asyncio.Lock:
        lock = self._locks.get(scope)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[scope] = lock
        return lock

    def _now(self) -> datetime:
        value = self.clock()
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    def _now_iso(self) -> str:
        return self._now().astimezone(UTC).isoformat()

    def _room_allowed(self, room_jid: str) -> bool:
        return room_jid.strip().lower() in {item.lower() for item in self.config.rooms}

    def _dm_allowed(self) -> bool:
        return bool(self.config.dm)

    def _is_due(self, state: MamScopeState) -> bool:
        if state.last_sync_at:
            try:
                previous = datetime.fromisoformat(state.last_sync_at)
                if previous.tzinfo is None:
                    previous = previous.replace(tzinfo=UTC)
                if self._now() - previous < timedelta(seconds=self.config.sync_interval_seconds):
                    return False
            except ValueError:
                pass
        return True

    def _initial_start(self) -> str:
        return (self._now() - timedelta(days=self.config.initial_days)).astimezone(UTC).isoformat()

    def _sync_start(self, state: MamScopeState) -> str:
        if state.last_timestamp:
            try:
                parsed = datetime.fromisoformat(state.last_timestamp)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return (parsed - _OVERLAP).astimezone(UTC).isoformat()
            except ValueError:
                pass
        return self._initial_start()

    async def sync_dm(
        self, jid: str, *, force: bool = False, start: str | None = None
    ) -> MamSyncResult:
        if not self.enabled or not self._dm_allowed():
            return MamSyncResult(scope=user_archive_scope(jid), ok=False, error="disabled")
        scope = user_archive_scope(jid)
        return await self._sync(
            scope,
            kind="dm",
            target_jid=None,
            with_jid=jid,
            force=force,
            start=start,
        )

    async def sync_room(
        self, room_jid: str, *, force: bool = False, start: str | None = None
    ) -> MamSyncResult:
        scope = room_archive_scope(room_jid)
        if not self.enabled:
            return MamSyncResult(scope=scope, ok=False, error="disabled")
        if not self._room_allowed(room_jid):
            return MamSyncResult(scope=scope, ok=False, error="room_not_allowed")
        return await self._sync(
            scope,
            kind="room",
            target_jid=room_jid,
            with_jid=None,
            force=force,
            start=start,
        )

    async def _sync(
        self,
        scope: str,
        *,
        kind: str,
        target_jid: str | None,
        with_jid: str | None,
        force: bool,
        start: str | None,
    ) -> MamSyncResult:
        state = self.state.get_or_create(scope)
        state.kind = kind
        state.target_jid = target_jid or ""
        state.with_jid = with_jid or ""
        if not force and state.last_sync_at and not self._is_due(state):
            return MamSyncResult(scope=scope, ok=True, error="")
        if self.provider is None:
            return MamSyncResult(scope=scope, ok=False, error="disabled")
        async with self._lock(scope):
            state = self.state.get_or_create(scope)
            state.kind = kind
            state.target_jid = target_jid or ""
            state.with_jid = with_jid or ""
            start_value = start or self._sync_start(state)
            try:
                result = await self.provider.fetch_mam(
                    target_jid=target_jid,
                    with_jid=with_jid,
                    start=start_value,
                    end=None,
                    page_size=self.config.page_size,
                    max_messages=self.config.max_messages_per_sync,
                    timeout=self.config.request_timeout,
                )
            except Exception as exc:  # noqa: BLE001 - MAM must never break chat
                log.warning("MAM sync failed for %s: %s", scope, type(exc).__name__)
                state.last_error = type(exc).__name__
                state.last_sync_at = self._now_iso()
                self.state.save(state)
                return MamSyncResult(scope=scope, ok=False, error=state.last_error)
            if not result.supported or result.error:
                state.last_error = result.error or "unsupported"
                state.last_sync_at = self._now_iso()
                self.state.save(state)
                return MamSyncResult(
                    scope=scope, ok=False, fetched=len(result.messages), error=state.last_error
                )
            messages = self._to_archive(scope, result.messages)
            added = self.archive.add_many(messages)
            latest = max((item.timestamp for item in messages), default="")
            if latest:
                state.last_timestamp = latest
                last_message = max(messages, key=lambda item: item.timestamp)
                state.last_archive_id = last_message.archive_id
            elif not state.last_timestamp:
                state.last_timestamp = self._now_iso()
            state.has_more = bool(result.has_more or (not result.complete))
            state.last_error = ""
            state.last_sync_at = self._now_iso()
            self.state.save(state)
            return MamSyncResult(
                scope=scope,
                ok=True,
                added=added,
                fetched=len(result.messages),
                has_more=state.has_more,
                error="",
            )

    def _to_archive(self, scope: str, messages: list[MAMMessage]) -> list[ArchiveMessage]:
        result: list[ArchiveMessage] = []
        for message in messages:
            body = self._clean_body(message.body)
            if not body:
                continue
            timestamp = message.timestamp or self._now_iso()
            role = message.role if message.role in {"user", "assistant"} else "user"
            sender = self._clean_sender(message.sender)
            key = archive_dedupe_key(
                message_id=message.message_id,
                stanza_id=message.stanza_id,
                archive_id=message.archive_id,
                timestamp=timestamp,
                sender=sender,
                role=role,
                body=body,
            )
            result.append(
                ArchiveMessage(
                    scope=scope,
                    timestamp=timestamp,
                    sender=sender,
                    role=role,
                    body=body,
                    source="mam",
                    message_id=message.message_id,
                    stanza_id=message.stanza_id,
                    archive_id=message.archive_id,
                    dedupe_key=key,
                )
            )
        return result

    def record_live(
        self,
        *,
        jid: str,
        room_jid: str | None = None,
        pm_identity: str = "",
        sender: str = "",
        role: str = "user",
        body: str = "",
        message_id: str = "",
    ) -> bool:
        if not self.config.enabled:
            return False
        scope = scope_for_context(jid, room_jid, pm_identity)
        cleaned = self._clean_body(body)
        if not cleaned:
            return False
        sender_value = self._clean_sender(sender)
        role_value = role if role in {"user", "assistant"} else "user"
        key = archive_dedupe_key(
            message_id=message_id,
            timestamp=self._now_iso(),
            sender=sender_value,
            role=role_value,
            body=cleaned,
        )
        return self.archive.add(
            ArchiveMessage(
                scope=scope,
                timestamp=self._now_iso(),
                sender=sender_value,
                role=role_value,
                body=cleaned,
                source="live",
                message_id=message_id,
                dedupe_key=key,
            )
        )

    def _clean_body(self, body: str) -> str:
        text = str(body or "").strip()
        if not text or looks_like_secret(text):
            return ""
        if self.redactor is not None:
            text = self.redactor.redact(text)
        return sanitize_external(text, max_chars=self.config.max_message_chars).strip()

    def _clean_sender(self, sender: str) -> str:
        text = str(sender or "").strip()
        return sanitize_external(text, max_chars=300)

    async def sync_for_context(
        self,
        jid: str,
        room_jid: str | None,
        pm_identity: str,
        *,
        force: bool = False,
        manual: bool = False,
    ) -> MamSyncResult | None:
        if not self.enabled:
            return None
        if not manual and not self.config.sync_on_activity:
            return None
        if room_jid and pm_identity:
            return None
        if room_jid:
            return await self.sync_room(room_jid, force=force)
        return await self.sync_dm(jid, force=force)

    async def bootstrap_for_context(
        self,
        jid: str,
        room_jid: str | None,
        pm_identity: str,
        *,
        limit: int | None = None,
    ) -> list[ArchiveMessage]:
        if not self.enabled:
            return []
        if room_jid and pm_identity:
            return []
        scope = scope_for_context(jid, room_jid, pm_identity)
        state = self.state.get_or_create(scope)
        if state.bootstrap_done or state.bootstrap_suppressed:
            return []
        await self.sync_for_context(jid, room_jid, pm_identity, force=False, manual=True)
        count = self.config.bootstrap_context_messages if limit is None else limit
        if count <= 0:
            return []
        messages = self.archive.recent(scope, limit=count)
        if messages:
            state.bootstrap_done = True
            self.state.save(state)
        return messages

    def suppress_bootstrap(self, scope: str) -> None:
        state = self.state.get_or_create(scope)
        state.bootstrap_done = True
        state.bootstrap_suppressed = True
        self.state.save(state)

    def clear_scope(self, scope: str, *, suppress_bootstrap: bool = True) -> None:
        self.archive.clear(scope)
        state = self.state.get_or_create(scope)
        state.last_timestamp = self._now_iso()
        state.last_archive_id = ""
        state.has_more = False
        state.last_error = ""
        if suppress_bootstrap:
            state.bootstrap_done = True
            state.bootstrap_suppressed = True
        self.state.save(state)

    def recall(
        self,
        *,
        jid: str,
        room_jid: str | None,
        pm_identity: str,
        query: str = "",
        since: str = "",
        until: str = "",
        sender: str = "",
        limit: int = 20,
    ) -> list[ArchiveMessage]:
        scope = scope_for_context(jid, room_jid, pm_identity)
        return self.archive.search(
            scope,
            query,
            since=since,
            until=until,
            sender=sender,
            limit=max(1, min(50, limit)),
        )

    async def mam_search(
        self,
        *,
        jid: str,
        room_jid: str | None,
        pm_identity: str,
        query: str,
        start: str = "",
        end: str | None = None,
        limit: int = 20,
    ) -> MamSearchResult:
        scope = scope_for_context(jid, room_jid, pm_identity)
        if not self.config.enabled:
            return MamSearchResult(scope=scope, ok=False, error="disabled")
        if not self.config.fulltext_search:
            return MamSearchResult(scope=scope, ok=False, error="fulltext_disabled")
        if self.provider is None:
            return MamSearchResult(scope=scope, ok=False, error="disabled")
        if room_jid and pm_identity:
            return MamSearchResult(scope=scope, ok=False, error="pm_unsupported")
        if room_jid:
            if not self._room_allowed(room_jid):
                return MamSearchResult(scope=scope, ok=False, error="room_not_allowed")
            target_jid: str | None = room_jid
            with_jid: str | None = None
        else:
            if not self._dm_allowed():
                return MamSearchResult(scope=scope, ok=False, error="disabled")
            target_jid = None
            with_jid = jid
        text = str(query or "").strip()
        if not text or len(text) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            return MamSearchResult(scope=scope, ok=False, error="invalid_query")
        try:
            limit_value = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            return MamSearchResult(scope=scope, ok=False, error="invalid_query")
        supports = getattr(self.provider, "supports_mam_fulltext", None)
        if callable(supports):
            try:
                if not await supports(target_jid):
                    return MamSearchResult(scope=scope, ok=False, error="fulltext_unsupported")
            except Exception:  # noqa: BLE001 - probe failure falls back to explicit error
                return MamSearchResult(scope=scope, ok=False, error="fulltext_unsupported")
        try:
            result = await self.provider.fetch_mam(
                target_jid=target_jid,
                with_jid=with_jid,
                start=start or "",
                end=end or None,
                page_size=min(limit_value, self.config.page_size),
                max_messages=limit_value,
                timeout=self.config.request_timeout,
                fulltext=text,
            )
        except Exception as exc:  # noqa: BLE001 - search must be fail-soft
            log.warning("MAM fulltext search failed for %s: %s", scope, type(exc).__name__)
            return MamSearchResult(scope=scope, ok=False, error=type(exc).__name__)
        if not result.supported or result.error:
            return MamSearchResult(
                scope=scope,
                ok=False,
                error=result.error or "fulltext_unsupported",
            )
        messages = self._to_archive(scope, result.messages)[:limit_value]
        added = self.archive.add_many(messages)
        return MamSearchResult(
            scope=scope,
            ok=True,
            messages=messages,
            cached_added=added,
            has_more=bool(result.has_more or not result.complete),
        )

    async def sync_known_once(self) -> list[MamSyncResult]:
        results: list[MamSyncResult] = []
        if not self.enabled:
            return results
        for state in self.state.all():
            if not state.kind:
                continue
            if state.kind == "dm":
                if not state.with_jid or not self._dm_allowed():
                    continue
                results.append(await self.sync_dm(state.with_jid, force=False))
            elif state.kind == "room":
                if not state.target_jid or not self._room_allowed(state.target_jid):
                    continue
                results.append(await self.sync_room(state.target_jid, force=False))
        return results

    async def start(self) -> None:
        if self._task is not None or not self.enabled:
            return
        self._stopped = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stopped:
            try:
                await self.sync_known_once()
            except Exception:  # noqa: BLE001 - keep loop alive
                log.exception("MAM sync loop failed")
            await asyncio.sleep(min(max(10, self.config.sync_interval_seconds), 60))
