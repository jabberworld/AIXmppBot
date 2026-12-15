"""TTRSS account management, operations and content watches."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from agent.i18n import get_translator
from agent.security.authorization import bare_jid
from agent.security.credentials import Redactor
from agent.ttrss.client import JsonFetcher, TtrssClient, TtrssError, normalize_base_url
from agent.ttrss.store import (
    TtrssAccount,
    TtrssAccountStore,
    TtrssWatch,
    TtrssWatchStore,
    new_watch_id,
    room_account_scope,
    user_account_scope,
)

log = logging.getLogger(__name__)

WatchDelivery = Callable[[TtrssWatch, list[dict[str, Any]]], Awaitable[bool]]


@dataclass
class _PendingSetup:
    base_url: str
    username: str
    expires_at: datetime


class TtrssService:
    def __init__(
        self,
        account_store: TtrssAccountStore,
        watch_store: TtrssWatchStore,
        fetcher: JsonFetcher,
        redactor: Redactor,
        config: dict[str, Any] | None = None,
        *,
        deliver: WatchDelivery | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.accounts = account_store
        self.watches = watch_store
        self.fetcher = fetcher
        self.redactor = redactor
        self.config = config or {}
        self.deliver = deliver
        self.clock = clock or (lambda: datetime.now(UTC))
        self._clients: dict[str, TtrssClient] = {}
        self._pending: dict[str, _PendingSetup] = {}
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        self.max_items = int(self.config.get("max_items", 50) or 50)
        self.min_poll_interval = max(60, int(self.config.get("min_poll_interval", 300) or 300))
        self.max_watches = int(self.config.get("max_watches", 50) or 50)

    # -- setup / status -------------------------------------------------

    def begin_setup(self, scope: str, *, base_url: str, username: str) -> str:
        tr = get_translator()
        base = normalize_base_url(base_url)
        user = username.strip()
        if not user:
            raise TtrssError("TTRSS username is required.")
        self._pending[scope] = _PendingSetup(
            base_url=base,
            username=user,
            expires_at=self.clock() + timedelta(minutes=10),
        )
        return str(tr.t("ttrss.setup.password_prompt"))

    def has_pending(self, scope: str) -> bool:
        pending = self._pending.get(scope)
        if pending is None:
            return False
        if pending.expires_at <= self.clock():
            self._pending.pop(scope, None)
            return False
        return True

    async def handle_secret(self, scope: str, text: str) -> str | None:
        tr = get_translator()
        pending = self._pending.get(scope)
        if pending is None:
            return None
        stripped = text.strip()
        if stripped.lower() in {"/cancel", "cancel", "отмена"}:
            self._pending.pop(scope, None)
            return str(tr.t("ttrss.setup.cancel"))
        if stripped.startswith("/"):
            # Let normal slash commands run while keeping the pending setup.
            return None
        if pending.expires_at <= self.clock():
            self._pending.pop(scope, None)
            return str(tr.t("ttrss.setup.expired"))
        password = text.strip()
        if not password:
            return str(tr.t("ttrss.setup.password_repeat"))
        try:
            await self._save_and_test(
                scope,
                base_url=pending.base_url,
                username=pending.username,
                password=password,
            )
        except TtrssError as exc:
            # Keep the pending URL/username so the user can retry the password
            # or cancel; never echo the secret.
            log.warning(
                "TTRSS setup failed for %s at %s: %s",
                scope,
                pending.base_url,
                exc,
            )
            return str(tr.t("ttrss.setup.failed", error=exc))
        except Exception as exc:  # noqa: BLE001 - setup must not crash the DM handler
            log.warning("TTRSS setup failed for %s: %s", scope, exc)
            return str(tr.t("ttrss.setup.failed", error="could not save connection"))
        self._pending.pop(scope, None)
        return str(
            tr.t(
                "ttrss.setup.connected",
                username=pending.username,
                url=pending.base_url,
            )
        )

    async def update_nonsecret(self, scope: str, *, base_url: str, username: str) -> str:
        tr = get_translator()
        account = self.accounts.get(scope)
        if account is None:
            raise TtrssError("TTRSS is not configured for this scope.")
        base = normalize_base_url(base_url)
        user = username.strip()
        if not user:
            raise TtrssError("TTRSS username is required.")
        await self._save_and_test(
            scope,
            base_url=base,
            username=user,
            password=account.password,
            created_at=account.created_at,
        )
        return str(tr.t("ttrss.updated", username=user, url=base))

    async def _save_and_test(
        self,
        scope: str,
        *,
        base_url: str,
        username: str,
        password: str,
        created_at: str = "",
    ) -> None:
        client = TtrssClient(
            self.fetcher,
            base_url=base_url,
            username=username,
            password=password,
        )
        await client.get_version()  # validates URL, credentials and API access
        now = self.clock().isoformat()
        account = TtrssAccount(
            scope=scope,
            base_url=base_url,
            username=username,
            password=password,
            created_at=created_at or now,
            updated_at=now,
        )
        self.accounts.set(account)
        self._clients[scope] = client

    def remove_account(self, scope: str) -> bool:
        self._pending.pop(scope, None)
        self._clients.pop(scope, None)
        removed = self.accounts.remove(scope)
        for watch in self.watches.for_scope(scope):
            self.watches.remove(watch.id)
        return removed

    async def status(self, scope: str) -> dict[str, Any]:
        account = self.accounts.get(scope)
        if account is None:
            return {"configured": False, "connected": False}
        result: dict[str, Any] = {
            "configured": True,
            "connected": False,
            "base_url": account.base_url,
            "username": account.username,
        }
        try:
            client = self._client(scope)
            version = await client.get_version()
            result["connected"] = True
            result["version"] = version.get("version", "")
            result["api_level"] = client.api_level
        except TtrssError as exc:
            result["error"] = str(exc)
        return result

    def _client(self, scope: str) -> TtrssClient:
        account = self.accounts.get(scope)
        if account is None:
            raise TtrssError("TTRSS is not configured for this scope.")
        client = self._clients.get(scope)
        if client is None:
            client = TtrssClient(
                self.fetcher,
                base_url=account.base_url,
                username=account.username,
                password=account.password,
            )
            self._clients[scope] = client
        return client

    def account_for(self, scope: str) -> TtrssAccount | None:
        return self.accounts.get(scope)

    @staticmethod
    def user_scope(jid: str) -> str:
        return user_account_scope(jid)

    @staticmethod
    def room_scope(room_jid: str) -> str:
        return room_account_scope(room_jid)

    async def list_feeds(self, scope: str) -> list[dict[str, Any]]:
        return await self._client(scope).get_feeds()

    async def list_categories(self, scope: str) -> list[dict[str, Any]]:
        return await self._client(scope).get_categories()

    async def unread_digest(
        self, scope: str, *, limit: int = 20, show_content: bool = False
    ) -> list[dict[str, Any]]:
        return await self._client(scope).get_headlines(
            feed_id=-4,
            limit=max(1, min(self.max_items, limit)),
            view_mode="unread",
            show_content=show_content,
        )

    async def headlines(
        self,
        scope: str,
        *,
        feed_id: int | str = -4,
        is_cat: bool = False,
        limit: int = 20,
        view_mode: str = "unread",
        show_content: bool = False,
    ) -> list[dict[str, Any]]:
        return await self._client(scope).get_headlines(
            feed_id=feed_id,
            is_cat=is_cat,
            limit=max(1, min(self.max_items, limit)),
            view_mode=view_mode,
            show_content=show_content,
        )

    async def add_feed(self, scope: str, *, feed_url: str, category_id: int = 0) -> Any:
        if not feed_url.strip().lower().startswith(("http://", "https://")):
            raise TtrssError("Feed URL must start with http:// or https://.")
        return await self._client(scope).subscribe_feed(feed_url.strip(), category_id=category_id)

    async def remove_feed(self, scope: str, feed_id: int) -> Any:
        return await self._client(scope).unsubscribe_feed(feed_id)

    async def mark_read(self, scope: str, article_ids: list[int]) -> Any:
        return await self._client(scope).update_article(article_ids, field=2, mode=0)

    async def catchup(self, scope: str, feed_id: int, *, is_cat: bool = False) -> Any:
        return await self._client(scope).catchup_feed(feed_id, is_cat=is_cat)

    async def add_category(self, scope: str, caption: str, parent_id: int = 0) -> Any:
        try:
            return await self._client(scope).add_category(caption, parent_id)
        except TtrssError as exc:
            raise TtrssError(
                f"TTRSS category creation is not supported by this API: {exc}"
            ) from exc

    async def remove_category(self, scope: str, category_id: int) -> Any:
        try:
            return await self._client(scope).remove_category(category_id)
        except TtrssError as exc:
            raise TtrssError(f"TTRSS category removal is not supported by this API: {exc}") from exc

    # -- watches --------------------------------------------------------

    def create_watch(
        self,
        scope: str,
        *,
        feed_id: int | None,
        category_id: int | None,
        interval_seconds: int,
        deliver: str,
        room_jid: str = "",
        target_jid: str = "",
        target_nick: str = "",
        target_identity: str = "",
        prompt: str = "",
    ) -> TtrssWatch:
        if self.accounts.get(scope) is None:
            raise TtrssError("TTRSS is not configured for this scope.")
        if (feed_id is None) == (category_id is None):
            raise TtrssError("Set exactly one of feed_id or category_id.")
        if interval_seconds < self.min_poll_interval:
            raise TtrssError(f"Watch interval must be at least {self.min_poll_interval} seconds.")
        if len(self.watches.for_scope(scope)) >= self.max_watches:
            raise TtrssError(f"Watch limit reached ({self.max_watches}).")
        if deliver not in {"room", "pm", "dm"}:
            raise TtrssError("deliver must be room, pm or dm.")
        if scope.startswith("room:") and deliver in {"room", "pm"} and not room_jid:
            raise TtrssError("Room watches require a room.")
        now = self.clock().isoformat()
        watch = TtrssWatch(
            id=new_watch_id(),
            account_scope=scope,
            room_jid=room_jid.strip(),
            target_jid=target_jid.strip(),
            target_nick=target_nick.strip(),
            target_identity=target_identity.strip(),
            feed_id=feed_id,
            category_id=category_id,
            interval_seconds=interval_seconds,
            deliver=deliver,
            prompt=prompt.strip(),
            created_at=now,
        )
        self.watches.add(watch)
        return watch

    def list_watches(self, scope: str) -> list[TtrssWatch]:
        return self.watches.for_scope(scope)

    def delete_watch(self, scope: str, watch_id: str) -> bool:
        watch = self.watches.items.get(watch_id)
        if watch is None or watch.account_scope != scope:
            return False
        return self.watches.remove(watch_id)

    async def poll_once(self, now: datetime | None = None) -> list[str]:
        current = now or self.clock()
        fired: list[str] = []
        for watch in list(self.watches.all()):
            if not watch.enabled:
                continue
            if not self._watch_due(watch, current):
                continue
            try:
                await self._poll_watch(watch, current)
            except TtrssError as exc:
                log.warning("TTRSS watch %s failed: %s", watch.id, exc)
                watch.last_polled_at = current.isoformat()
                self.watches.add(watch)
            except Exception:  # noqa: BLE001 - one watch must not stop others
                log.exception("TTRSS watch %s raised", watch.id)
                watch.last_polled_at = current.isoformat()
                self.watches.add(watch)
            else:
                fired.append(watch.id)
        return fired

    def _watch_due(self, watch: TtrssWatch, current: datetime) -> bool:
        if not watch.last_polled_at:
            return True
        try:
            previous = datetime.fromisoformat(watch.last_polled_at)
        except ValueError:
            return True
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=UTC)
        return current - previous >= timedelta(seconds=watch.interval_seconds)

    async def _poll_watch(self, watch: TtrssWatch, current: datetime) -> None:
        client = self._client(watch.account_scope)
        if watch.is_cat and watch.category_id is not None:
            feed_id: int | str = watch.category_id
        else:
            feed_id = watch.feed_id if watch.feed_id is not None else -4
        if not watch.initialized:
            latest = await client.get_headlines(
                feed_id=feed_id,
                limit=1,
                is_cat=watch.is_cat,
                view_mode="all_articles",
            )
            watch.last_seen_article_id = max(
                (int(item.get("id", 0) or 0) for item in latest), default=0
            )
            watch.initialized = True
            watch.last_polled_at = current.isoformat()
            self.watches.add(watch)
            return
        articles = await client.get_headlines(
            feed_id=feed_id,
            limit=self.max_items,
            is_cat=watch.is_cat,
            view_mode="all_articles",
            since_id=watch.last_seen_article_id,
        )
        fresh = [
            item for item in articles if int(item.get("id", 0) or 0) > watch.last_seen_article_id
        ]
        if not fresh:
            watch.last_polled_at = current.isoformat()
            self.watches.add(watch)
            return
        delivered = await self.deliver(watch, fresh) if self.deliver is not None else True
        if delivered:
            watch.last_seen_article_id = max(int(item.get("id", 0) or 0) for item in fresh)
        watch.last_polled_at = current.isoformat()
        self.watches.add(watch)

    async def start(self) -> None:
        if self._task is not None:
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
                await self.poll_once()
            except Exception:  # noqa: BLE001 - keep the poller alive
                log.exception("TTRSS watch loop failed")
            await asyncio.sleep(30)


def user_scope(jid: str) -> str:
    return user_account_scope(jid)


def room_scope(room_jid: str) -> str:
    return room_account_scope(room_jid)


def scope_for_context(jid: str, room_jid: str | None, pm_identity: str) -> str:
    if room_jid and pm_identity:
        return room_scope(room_jid)
    if room_jid:
        return ""
    return user_scope(bare_jid(jid))
