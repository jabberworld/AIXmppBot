"""MAM synchronization, archive recall and session bootstrap."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from agent.config.models import MamConfig
from agent.mam.models import MAMMessage, MAMResult
from agent.mam.state import MamScopeState, MamStateStore
from agent.memory.archive import (
    ArchiveMessage,
    ArchiveStore,
    archive_dedupe_key,
    message_has_all_tokens,
    normalize_timestamp,
    timestamp_key,
)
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
        reverse: bool = False,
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
    status: str = "ok"
    reason: str = ""
    search_mode: str = "server (XEP-0431)"
    coverage: dict[str, Any] = field(default_factory=dict)
    order: str = "asc"
    dropped_by_dates: int = 0
    partial_match: bool = False
    cached_ids: list[str] = field(default_factory=list)
    matched_ids: list[str] = field(default_factory=list)
    already_cached_ids: list[str] = field(default_factory=list)


@dataclass
class MamRecallResult:
    scope: str
    messages: list[ArchiveMessage] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)
    has_more: bool = False
    order: str = "asc"
    status: str = "ok"
    dropped_by_dates: int = 0


@dataclass
class MamBackfillResult:
    scope: str
    ok: bool
    added: int = 0
    fetched: int = 0
    pages: int = 0
    stopped_reason: str = ""
    error: str = ""
    coverage: dict[str, Any] = field(default_factory=dict)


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
            t0 = time.monotonic()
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
                self._debug_mam(
                    mode="sync",
                    target_jid=target_jid,
                    with_jid=with_jid,
                    start=start_value,
                    end=None,
                    max_messages=self.config.max_messages_per_sync,
                    query_len=0,
                    result=result,
                    elapsed_ms=(time.monotonic() - t0) * 1000,
                )
            except Exception as exc:  # noqa: BLE001 - MAM must never break chat
                self._debug_mam(
                    mode="sync",
                    target_jid=target_jid,
                    with_jid=with_jid,
                    start=start_value,
                    end=None,
                    max_messages=self.config.max_messages_per_sync,
                    query_len=0,
                    result=None,
                    elapsed_ms=(time.monotonic() - t0) * 1000,
                )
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
            added = self.archive.add_many(messages, merge_live=True)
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
            timestamp = normalize_timestamp(message.timestamp or self._now_iso())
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
        timestamp = normalize_timestamp(self._now_iso())
        key = archive_dedupe_key(
            message_id=message_id,
            timestamp=timestamp,
            sender=sender_value,
            role=role_value,
            body=cleaned,
        )
        return (
            self.archive.add_many(
                [
                    ArchiveMessage(
                        scope=scope,
                        timestamp=timestamp,
                        sender=sender_value,
                        role=role_value,
                        body=cleaned,
                        source="live",
                        message_id=message_id,
                        dedupe_key=key,
                    )
                ],
                merge_live=True,
            )
            > 0
        )

    def _clean_body(self, body: str) -> str:
        # Conversation archives preserve the original message text so recall is
        # faithful. Secret redaction is applied only to logs/diagnostics.
        text = str(body or "").strip()
        if not text:
            return ""
        return sanitize_external(text, max_chars=self.config.max_message_chars).strip()

    def _clean_sender(self, sender: str) -> str:
        text = str(sender or "").strip()
        return sanitize_external(text, max_chars=300)

    def coverage(self, scope: str) -> dict[str, Any]:
        bounds = self.archive.bounds(scope)
        return {
            "from": bounds[0] if bounds is not None else None,
            "to": bounds[1] if bounds is not None else None,
            "count": self.archive.count(scope),
        }

    def _debug_body(self, body: str) -> str:
        text = str(body or "")
        if self.redactor is not None:
            text = self.redactor.redact(text)
        if looks_like_secret(text):
            text = "[redacted]"
        return text.replace("\n", " ")[:200]

    def _debug_mam(
        self,
        *,
        mode: str,
        target_jid: str | None,
        with_jid: str | None,
        start: str,
        end: str | None,
        max_messages: int,
        query_len: int,
        result: MAMResult | None,
        elapsed_ms: float,
        local_messages: list[ArchiveMessage] | None = None,
    ) -> None:
        if not self.config.debug:
            return
        messages = result.messages if result is not None else []
        log.debug(
            "MAM exchange mode=%s queryid=%s target=%s with=%s start=%s end=%s max=%s "
            "query_len=%d duration_ms=%.1f results=%d result_error=%s",
            mode,
            result.query_id if result is not None else "",
            target_jid or "",
            with_jid or "",
            start or "",
            end or "",
            max_messages,
            query_len,
            elapsed_ms,
            len(messages),
            result.error if result is not None else "",
        )
        for item in messages[:100]:
            log.debug(
                "MAM result mode=%s id=%s stanza=%s msgid=%s ts=%s sender=%s role=%s body=%s",
                mode,
                item.archive_id[:64],
                item.stanza_id[:64],
                item.message_id[:64],
                item.timestamp,
                item.sender[:120],
                item.role,
                self._debug_body(item.body),
            )
        for local_item in (local_messages or [])[:100]:
            log.debug(
                "MAM local result mode=%s id=%s msgid=%s ts=%s sender=%s role=%s body=%s",
                mode,
                local_item.archive_id[:64] or local_item.id[:64],
                local_item.message_id[:64],
                local_item.timestamp,
                local_item.sender[:120],
                local_item.role,
                self._debug_body(local_item.body),
            )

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

    @staticmethod
    def _order_value(order: str) -> str:
        return "desc" if str(order).lower() == "desc" else "asc"

    @staticmethod
    def _valid_bound(value: str) -> bool:
        raw = str(value or "").strip()
        if not raw:
            return True
        candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            datetime.fromisoformat(candidate)
        except ValueError:
            return False
        return True

    def _filter_dates(
        self,
        messages: list[ArchiveMessage],
        start: str,
        end: str | None,
    ) -> tuple[list[ArchiveMessage], int]:
        if not start and not end:
            return messages, 0
        start_key = timestamp_key(normalize_timestamp(start)) if start else None
        end_key = timestamp_key(normalize_timestamp(end)) if end else None
        kept: list[ArchiveMessage] = []
        dropped = 0
        for item in messages:
            key = timestamp_key(normalize_timestamp(item.timestamp))
            if start_key is not None and key < start_key:
                dropped += 1
                continue
            if end_key is not None and key > end_key:
                dropped += 1
                continue
            kept.append(item)
        return kept, dropped

    def recall_result(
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
        order: str = "asc",
    ) -> MamRecallResult:
        scope = scope_for_context(jid, room_jid, pm_identity)
        order_value = self._order_value(order)
        try:
            limit_value = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            limit_value = 20
        dropped = 0
        if since or until:
            wide = self.archive.search(scope, query, sender=sender, limit=10000, order=order_value)
            dated = self.archive.search(
                scope,
                query,
                since=since,
                until=until,
                sender=sender,
                limit=10000,
                order=order_value,
            )
            dropped = max(0, len(wide) - len(dated))
        rows = self.archive.search(
            scope,
            query,
            since=since,
            until=until,
            sender=sender,
            limit=limit_value + 1,
            order=order_value,
        )
        has_more = len(rows) > limit_value
        messages = rows[:limit_value]
        return MamRecallResult(
            scope=scope,
            messages=messages,
            coverage=self.coverage(scope),
            has_more=has_more,
            order=order_value,
            status="ok" if messages else "no_hits",
            dropped_by_dates=dropped,
        )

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
        order: str = "asc",
    ) -> list[ArchiveMessage]:
        return self.recall_result(
            jid=jid,
            room_jid=room_jid,
            pm_identity=pm_identity,
            query=query,
            since=since,
            until=until,
            sender=sender,
            limit=limit,
            order=order,
        ).messages

    def _fallback_local(
        self,
        *,
        scope: str,
        jid: str,
        room_jid: str | None,
        pm_identity: str,
        query: str,
        start: str,
        end: str | None,
        order: str,
        limit: int,
        reason: str,
    ) -> MamSearchResult:
        recall = self.recall_result(
            jid=jid,
            room_jid=room_jid,
            pm_identity=pm_identity,
            query=query,
            since=start,
            until=end or "",
            limit=limit,
            order=order,
        )
        self._debug_mam(
            mode="fallback_local",
            target_jid=room_jid if room_jid else None,
            with_jid=jid if not room_jid else None,
            start=start,
            end=end,
            max_messages=limit,
            query_len=len(query),
            result=None,
            elapsed_ms=0.0,
            local_messages=recall.messages,
        )
        return MamSearchResult(
            scope=scope,
            ok=True,
            messages=recall.messages,
            cached_added=0,
            has_more=recall.has_more,
            error="",
            status="fallback_local",
            reason=reason,
            search_mode="local (fallback)",
            coverage=recall.coverage,
            order=recall.order,
            dropped_by_dates=recall.dropped_by_dates,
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
        order: str = "asc",
    ) -> MamSearchResult:
        scope = scope_for_context(jid, room_jid, pm_identity)
        order_value = self._order_value(order)
        if not self.config.enabled:
            return MamSearchResult(scope=scope, ok=False, status="error", error="disabled")
        if not self.config.fulltext_search:
            return MamSearchResult(scope=scope, ok=False, status="error", error="fulltext_disabled")
        if self.provider is None:
            return MamSearchResult(scope=scope, ok=False, status="error", error="disabled")
        if room_jid and pm_identity:
            return MamSearchResult(scope=scope, ok=False, status="error", error="pm_unsupported")
        if room_jid:
            if not self._room_allowed(room_jid):
                return MamSearchResult(
                    scope=scope, ok=False, status="error", error="room_not_allowed"
                )
            target_jid: str | None = room_jid
            with_jid: str | None = None
        else:
            if not self._dm_allowed():
                return MamSearchResult(scope=scope, ok=False, status="error", error="disabled")
            target_jid = None
            with_jid = jid
        text = str(query or "").strip()
        if not text or len(text) > 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            return MamSearchResult(scope=scope, ok=False, status="error", error="invalid_query")
        if not self._valid_bound(start) or not self._valid_bound(end or ""):
            return MamSearchResult(scope=scope, ok=False, status="error", error="invalid_query")
        try:
            limit_value = max(1, min(50, int(limit)))
        except (TypeError, ValueError):
            return MamSearchResult(scope=scope, ok=False, status="error", error="invalid_query")

        def fallback(reason: str) -> MamSearchResult:
            return self._fallback_local(
                scope=scope,
                jid=jid,
                room_jid=room_jid,
                pm_identity=pm_identity,
                query=text,
                start=start,
                end=end,
                order=order_value,
                limit=limit_value,
                reason=reason,
            )

        supports = getattr(self.provider, "supports_mam_fulltext", None)
        if callable(supports):
            try:
                supported = await supports(target_jid)
            except Exception:  # noqa: BLE001 - discovery failure → local fallback
                supported = False
            if not supported:
                return fallback("unsupported")
        t0 = time.monotonic()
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
            self._debug_mam(
                mode="server (XEP-0431)",
                target_jid=target_jid,
                with_jid=with_jid,
                start=start,
                end=end,
                max_messages=limit_value,
                query_len=len(text),
                result=result,
                elapsed_ms=(time.monotonic() - t0) * 1000,
            )
        except Exception as exc:  # noqa: BLE001 - search must be fail-soft
            self._debug_mam(
                mode="server (XEP-0431)",
                target_jid=target_jid,
                with_jid=with_jid,
                start=start,
                end=end,
                max_messages=limit_value,
                query_len=len(text),
                result=None,
                elapsed_ms=(time.monotonic() - t0) * 1000,
            )
            log.warning("MAM fulltext search failed for %s: %s", scope, type(exc).__name__)
            reason = (
                "timeout"
                if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                else "error"
            )
            return fallback(reason)
        if not result.supported or result.error:
            reason = result.error or "unsupported"
            if reason == "fulltext_unsupported":
                reason = "unsupported"
            elif reason in {"TimeoutError", "timeout"}:
                reason = "timeout"
            elif reason not in {"unsupported", "timeout"}:
                reason = "error" if result.supported else "unsupported"
            return fallback(reason)
        all_messages = self._to_archive(scope, result.messages)
        filtered, dropped = self._filter_dates(all_messages, start, end)
        descending = order_value == "desc"
        filtered.sort(key=lambda item: timestamp_key(item.timestamp), reverse=descending)
        if len(filtered) <= limit_value:
            selected = filtered
            has_more = bool(result.has_more or not result.complete)
        else:
            selected = filtered[:limit_value]
            has_more = True
        full_matches = [item for item in all_messages if message_has_all_tokens(item, text)]
        partial_match = any(not message_has_all_tokens(item, text) for item in all_messages)
        report = (
            self.archive.add_many_report(full_matches, merge_live=True) if full_matches else None
        )
        added = report.added if report is not None else 0
        cached_ids = list(report.added_ids) if report is not None else []
        merged_ids = list(report.merged_ids) if report is not None else []
        already = (list(report.duplicate_ids) + merged_ids) if report is not None else []
        matched_ids = [item.archive_id or item.message_id or item.id for item in full_matches]
        return MamSearchResult(
            scope=scope,
            ok=True,
            messages=selected,
            cached_added=added,
            has_more=has_more,
            error="",
            status="ok" if selected else "no_hits",
            reason="",
            search_mode="server (XEP-0431)",
            coverage=self.coverage(scope),
            order=order_value,
            dropped_by_dates=dropped,
            partial_match=partial_match,
            cached_ids=cached_ids,
            matched_ids=matched_ids,
            already_cached_ids=already,
        )

    async def backfill_for_context(
        self,
        jid: str,
        room_jid: str | None,
        pm_identity: str,
        *,
        days: int | None = None,
        max_messages: int | None = None,
    ) -> MamBackfillResult:
        scope = scope_for_context(jid, room_jid, pm_identity)
        if not self.enabled:
            return MamBackfillResult(scope=scope, ok=False, error="disabled")
        if room_jid and pm_identity:
            return MamBackfillResult(scope=scope, ok=False, error="pm_unsupported")
        if room_jid:
            if not self._room_allowed(room_jid):
                return MamBackfillResult(scope=scope, ok=False, error="room_not_allowed")
            target_jid: str | None = room_jid
            with_jid: str | None = None
            kind = "room"
        else:
            if not self._dm_allowed():
                return MamBackfillResult(scope=scope, ok=False, error="disabled")
            target_jid = None
            with_jid = jid
            kind = "dm"
        days_value = self.config.backfill_days if days is None else max(1, int(days))
        budget = (
            self.config.backfill_max_messages if max_messages is None else max(1, int(max_messages))
        )
        stop_before = self._now() - timedelta(days=days_value)
        async with self._lock(scope):
            state = self.state.get_or_create(scope)
            state.kind = kind
            state.target_jid = target_jid or ""
            state.with_jid = with_jid or ""
            bounds = self.archive.bounds(scope)
            end_cursor = state.backfill_oldest or (bounds[0] if bounds else self._now_iso())
            fetched = 0
            added = 0
            pages = 0
            stopped = "max_messages"
            error = ""
            deadline = time.monotonic() + max(10.0, self.config.request_timeout * 2)
            while fetched < budget and time.monotonic() < deadline:
                page_limit = min(self.config.page_size, budget - fetched)
                t0 = time.monotonic()
                try:
                    result = await self.provider.fetch_mam(  # type: ignore[union-attr]
                        target_jid=target_jid,
                        with_jid=with_jid,
                        start="",
                        end=end_cursor,
                        page_size=page_limit,
                        max_messages=page_limit,
                        timeout=self.config.request_timeout,
                        reverse=True,
                    )
                except Exception as exc:  # noqa: BLE001 - backfill is fail-soft
                    stopped = (
                        "timeout"
                        if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                        else "error"
                    )
                    error = type(exc).__name__
                    self._debug_mam(
                        mode="backfill",
                        target_jid=target_jid,
                        with_jid=with_jid,
                        start="",
                        end=end_cursor,
                        max_messages=page_limit,
                        query_len=0,
                        result=None,
                        elapsed_ms=(time.monotonic() - t0) * 1000,
                    )
                    break
                self._debug_mam(
                    mode="backfill",
                    target_jid=target_jid,
                    with_jid=with_jid,
                    start="",
                    end=end_cursor,
                    max_messages=page_limit,
                    query_len=0,
                    result=result,
                    elapsed_ms=(time.monotonic() - t0) * 1000,
                )
                if not result.supported or result.error:
                    stopped = result.error or "unsupported"
                    error = stopped
                    break
                pages += 1
                converted = self._to_archive(scope, result.messages)
                fetched += len(converted)
                if not converted:
                    stopped = "empty_page"
                    break
                in_range = [
                    item
                    for item in converted
                    if timestamp_key(item.timestamp) >= stop_before.timestamp()
                ]
                added += self.archive.add_many(in_range, merge_live=True)
                oldest = min(converted, key=lambda item: timestamp_key(item.timestamp))
                oldest_key = timestamp_key(oldest.timestamp)
                state.backfill_oldest = oldest.timestamp
                if oldest_key < stop_before.timestamp():
                    stopped = "days"
                    break
                if not result.has_more:
                    stopped = "complete"
                    break
                next_end = (
                    datetime.fromisoformat(normalize_timestamp(oldest.timestamp))
                    - timedelta(microseconds=1)
                ).isoformat()
                if timestamp_key(next_end) >= timestamp_key(end_cursor):
                    stopped = "no_progress"
                    break
                end_cursor = next_end
            state.backfill_done = stopped in {"complete", "empty_page", "days"}
            self.state.save(state)
            return MamBackfillResult(
                scope=scope,
                ok=not error,
                added=added,
                fetched=fetched,
                pages=pages,
                stopped_reason=stopped,
                error=error,
                coverage=self.coverage(scope),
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
