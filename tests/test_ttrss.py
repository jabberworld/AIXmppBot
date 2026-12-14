"""Tiny Tiny RSS account setup, API actions and watch polling."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent.security.credentials import Redactor
from agent.security.room_permissions import RoomAction
from agent.skills.base import SkillContext
from agent.skills.ttrss import TtrssSkill
from agent.ttrss.client import TtrssError
from agent.ttrss.service import TtrssService
from agent.ttrss.store import TtrssAccountStore, TtrssWatchStore


class FakeFetcher:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.headlines_queue: list[list[dict[str, Any]]] = []
        self.category_error = False
        self.login_error = False
        self.logged_in = False

    async def post_json(
        self,
        url: str,
        payload: dict[str, object],
        *,
        headers: dict[str, str] | None = None,
    ) -> Any:
        self.requests.append(dict(payload))
        op = str(payload.get("op", ""))
        if op == "login":
            if self.login_error:
                content: Any = {"error": "LOGIN_ERROR"}
                status = 1
            else:
                content = {"session_id": "sid-1", "api_level": 17}
                status = 0
        elif op == "getVersion":
            content = {"version": "1.2.3"}
            status = 0
        elif op == "getFeeds":
            content = [{"id": 1, "title": "News", "feed_url": "https://example.com/rss"}]
            status = 0
        elif op == "getCategories":
            content = [{"id": 0, "title": "Uncategorized", "unread": 2}]
            status = 0
        elif op == "getHeadlines":
            content = self.headlines_queue.pop(0) if self.headlines_queue else []
            status = 0
        elif op == "subscribeToFeed":
            content = {"status": "OK"}
            status = 0
        elif op == "unsubscribeFeed":
            content = {"status": "OK"}
            status = 0
        elif op in {"addCategory", "removeCategory"}:
            if self.category_error:
                content = {"error": "UNKNOWN_METHOD"}
                status = 1
            else:
                content = {"id": 7}
                status = 0
        else:
            content = {"status": "OK"}
            status = 0
        body = json.dumps({"seq": 0, "status": status, "content": content}).encode()
        return type("Result", (), {"status_code": 200, "body": body})()


def _service(tmp_path: Path, fetcher: FakeFetcher, *, deliver=None):
    redactor = Redactor()
    accounts = TtrssAccountStore(tmp_path / "ttrss_accounts.json", redactor=redactor)
    watches = TtrssWatchStore(tmp_path / "ttrss_watches.json")
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = lambda: now  # noqa: E731
    service = TtrssService(
        accounts,
        watches,
        fetcher,
        redactor,
        {"min_poll_interval": 300, "max_items": 10},
        deliver=deliver,
        clock=clock,
    )
    return service, accounts, watches, redactor


async def test_ttrss_setup_status_and_redaction(tmp_path: Path) -> None:
    fetcher = FakeFetcher()
    service, accounts, _, redactor = _service(tmp_path, fetcher)
    scope = "user:alice@example.com"
    message = service.begin_setup(scope, base_url="https://ttrss.example/", username="alice")
    assert "password" in message.lower()

    reply = await service.handle_secret(scope, "super-secret")
    assert reply is not None and "connected" in reply.lower()
    account = accounts.get(scope)
    assert account is not None
    assert account.base_url == "https://ttrss.example/api/"
    assert redactor.redact("password=super-secret") == "password=***"
    assert stat.S_IMODE((tmp_path / "ttrss_accounts.json").stat().st_mode) == 0o600

    status = await service.status(scope)
    assert status["configured"] is True
    assert status["connected"] is True
    assert "super-secret" not in json.dumps(status)


async def test_ttrss_login_error_returns_message_and_keeps_pending(tmp_path: Path) -> None:
    fetcher = FakeFetcher()
    fetcher.login_error = True
    service, accounts, _, _ = _service(tmp_path, fetcher)
    scope = "user:alice@example.com"
    service.begin_setup(scope, base_url="https://ttrss.example", username="alice")
    failed = await service.handle_secret(scope, "wrong-password")
    assert failed is not None and "failed" in failed.lower()
    assert "wrong-password" not in failed
    assert accounts.get(scope) is None

    fetcher.login_error = False
    retried = await service.handle_secret(scope, "correct-password")
    assert retried is not None and "connected" in retried.lower()
    assert accounts.get(scope) is not None


async def test_ttrss_pending_cancel_and_slash_commands(tmp_path: Path) -> None:
    service, accounts, _, _ = _service(tmp_path, FakeFetcher())
    scope = "user:alice@example.com"
    service.begin_setup(scope, base_url="https://ttrss.example", username="alice")
    # A regular slash command is not consumed as a password.
    assert await service.handle_secret(scope, "/help") is None
    assert await service.handle_secret(scope, "/cancel") is not None
    assert accounts.get(scope) is None


async def test_ttrss_feeds_actions_and_category_plugin_fallback(tmp_path: Path) -> None:
    fetcher = FakeFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    scope = "user:alice@example.com"
    service.begin_setup(scope, base_url="https://ttrss.example", username="alice")
    await service.handle_secret(scope, "secret")

    feeds = await service.list_feeds(scope)
    assert feeds[0]["title"] == "News"
    assert await service.add_feed(scope, feed_url="https://example.com/rss", category_id=0)
    assert await service.remove_feed(scope, 1)
    assert await service.add_category(scope, "My category") == {"id": 7}

    fetcher.category_error = True
    try:
        await service.add_category(scope, "Broken")
        raise AssertionError("expected TtrssError")
    except TtrssError as exc:
        assert "not supported" in str(exc)


async def test_watch_polling_baseline_dedupe_and_delivery(tmp_path: Path) -> None:
    fetcher = FakeFetcher()
    delivered: list[tuple[str, list[dict[str, Any]]]] = []

    async def deliver(watch, articles):
        delivered.append((watch.id, articles))
        return True

    service, _, watches, _ = _service(tmp_path, fetcher, deliver=deliver)
    scope = "user:alice@example.com"
    service.begin_setup(scope, base_url="https://ttrss.example", username="alice")
    await service.handle_secret(scope, "secret")
    watch = service.create_watch(
        scope,
        feed_id=1,
        category_id=None,
        interval_seconds=300,
        deliver="dm",
        target_jid="alice@example.com",
    )
    fetcher.headlines_queue = [[{"id": 10, "title": "old"}], [{"id": 11, "title": "new"}]]
    await service.poll_once()
    assert delivered == []
    assert watches.items[watch.id].last_seen_article_id == 10

    await service.poll_once(service.clock() + timedelta(seconds=301))
    assert len(delivered) == 1
    assert delivered[0][1][0]["id"] == 11
    assert watches.items[watch.id].last_seen_article_id == 11


async def test_ttrss_skill_scope_and_permissions(tmp_path: Path) -> None:
    fetcher = FakeFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    skill = TtrssSkill(service)
    dm = SkillContext(jid="alice@example.com")
    result = await skill.execute(
        {"action": "configure", "base_url": "https://ttrss.example", "username": "alice"}, dm
    )
    assert result.ok
    assert "password" in result.content.lower()

    room = "room@conference.example.com"
    member = SkillContext(
        jid=f"{room}/Alice",
        room_jid=room,
        pm_nick="Alice",
        pm_identity="occ_a",
    )
    denied = await skill.execute(
        {"action": "configure", "base_url": "https://ttrss.example", "username": "room"}, member
    )
    assert not denied.ok

    owner = SkillContext(
        jid=f"{room}/Owner",
        room_jid=room,
        pm_nick="Owner",
        pm_identity="occ_o",
        room_actions=frozenset({RoomAction.MANAGE_TTRSS}),
    )
    allowed = await skill.execute(
        {"action": "configure", "base_url": "https://ttrss.example", "username": "room"},
        owner,
    )
    assert allowed.ok

    public = SkillContext(jid="alice@example.com", room_jid=room)
    blocked = await skill.execute({"action": "status"}, public)
    assert not blocked.ok
