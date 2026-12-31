"""MAM archive, sync, recall and runtime bootstrap tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent.config.models import MamConfig
from agent.mam.models import MAMMessage, MAMResult
from agent.mam.service import MamService, scope_for_context
from agent.mam.state import MamStateStore
from agent.memory.archive import (
    ArchiveMessage,
    FilesystemArchiveStore,
    archive_dedupe_key,
)
from agent.security.credentials import Redactor
from agent.skills.base import SkillContext
from agent.skills.history import HistoryRecallSkill
from agent.storage.archive import SQLiteArchiveStore
from agent.storage.db import Database
from tests.conftest import make_config
from tests.test_runtime_phase2 import _runtime as _phase2_runtime


class FakeMAMProvider:
    def __init__(self, results: list[MAMResult] | None = None) -> None:
        self.results = list(results or [])
        self.calls: list[dict[str, Any]] = []
        self.fulltext_supported = True

    async def supports_mam_fulltext(self, target_jid: str | None) -> bool:
        return self.fulltext_supported

    async def fetch_mam(self, **kwargs: Any) -> MAMResult:
        self.calls.append(dict(kwargs))
        if self.results:
            return self.results.pop(0)
        return MAMResult()


def _msg(
    *,
    archive_id: str = "a1",
    message_id: str = "m1",
    stamp: str = "2026-12-10T10:00:00+00:00",
    sender: str = "alice@example.com",
    role: str = "user",
    body: str = "Hello earlier",
) -> MAMMessage:
    return MAMMessage(
        archive_id=archive_id,
        message_id=message_id,
        timestamp=stamp,
        sender=sender,
        role=role,
        body=body,
    )


def _service(
    tmp_path: Path,
    provider: FakeMAMProvider,
    *,
    store: Any | None = None,
    redactor: Redactor | None = None,
    **config: Any,
) -> tuple[MamService, Any]:
    archive = store or FilesystemArchiveStore(tmp_path / "memory")
    state = MamStateStore(tmp_path / "mam_state.json").load()
    cfg = MamConfig(enabled=True, **config)
    service = MamService(archive, state, provider, cfg, redactor=redactor)
    return service, archive


def test_archive_stores_dedupe_search_scope_and_clear(tmp_path: Path) -> None:
    fs = FilesystemArchiveStore(tmp_path / "fs")
    sqlite = SQLiteArchiveStore(Database(tmp_path / "archive.db"))
    for store in (fs, sqlite):
        scope = "users/alice@example.com"
        other = "users/bob@example.com"
        first = ArchiveMessage(
            scope=scope,
            timestamp="2026-12-10T10:00:00+00:00",
            sender="alice@example.com",
            role="user",
            body="Need to remember the release date",
            message_id="<m1@example.com>",
            dedupe_key=archive_dedupe_key(message_id="<m1@example.com>"),
        )
        assert store.add(first) is True
        assert store.add(first) is False
        assert (
            store.add(
                ArchiveMessage(
                    scope=other,
                    timestamp="2026-12-10T10:01:00+00:00",
                    sender="bob@example.com",
                    role="user",
                    body="Bob private",
                    message_id="<b1@example.com>",
                    dedupe_key=archive_dedupe_key(message_id="<b1@example.com>"),
                )
            )
            is True
        )
        found = store.search(scope, "release")
        assert len(found) == 1 and found[0].body.startswith("Need to remember")
        assert store.search(scope, "Bob") == []
        assert store.count(scope) == 1
        assert store.recent(scope, limit=1)[0].body.startswith("Need")
        store.clear(scope)
        assert store.count(scope) == 0
        assert store.count(other) == 1


async def test_mam_sync_cursors_dedupe_redaction_and_room_opt_in(tmp_path: Path) -> None:
    provider = FakeMAMProvider(
        [
            MAMResult(
                messages=[
                    _msg(body="hello from mam"),
                    _msg(
                        archive_id="a2",
                        message_id="m2",
                        sender="bot@example.com",
                        role="assistant",
                        body="answer from mam",
                    ),
                    _msg(
                        archive_id="a3",
                        message_id="m3",
                        body="password: super-secret-value",
                    ),
                ]
            )
        ]
    )
    redactor = Redactor()
    redactor.register("known-secret")
    service, archive = _service(
        tmp_path,
        provider,
        redactor=redactor,
        sync_interval_seconds=300,
        rooms=["room@conference.example.com"],
    )
    result = await service.sync_dm("alice@example.com")
    assert result.ok and result.fetched == 3 and result.added == 3
    scope = scope_for_context("alice@example.com", None, "")
    items = archive.search(scope)
    assert [item.body for item in items] == [
        "hello from mam",
        "answer from mam",
        "password: super-secret-value",
    ]
    assert service.state.get(scope) is not None
    assert service.state.get(scope).last_timestamp == "2026-12-10T10:00:00.000000Z"

    # Within sync interval normal activity does not hammer the server.
    await service.sync_dm("alice@example.com")
    assert len(provider.calls) == 1
    # Forced sync overlaps the cursor and deduplicates existing messages.
    provider.results.append(MAMResult(messages=[_msg(body="hello from mam")]))
    forced = await service.sync_dm("alice@example.com", force=True)
    assert forced.ok and forced.added == 0
    assert "start" in provider.calls[-1]
    assert provider.calls[-1]["start"] < "2026-12-10T10:00:00+00:00"

    room = "room@conference.example.com"
    denied = await service.sync_room("other@conference.example.com")
    assert not denied.ok and denied.error == "room_not_allowed"
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id="r1",
                    message_id="rm1",
                    sender=f"{room}/Alice",
                    body="room history",
                )
            ]
        )
    )
    room_result = await service.sync_room(room)
    assert room_result.ok and room_result.added == 1


async def test_mam_activity_bootstrap_live_recording_and_clear(tmp_path: Path) -> None:
    provider = FakeMAMProvider(
        [
            MAMResult(
                messages=[
                    _msg(
                        archive_id="a1",
                        message_id="m1",
                        stamp="2026-12-10T09:00:00+00:00",
                        body="old fact",
                    )
                ]
            )
        ]
    )
    service, archive = _service(tmp_path, provider)
    scope = scope_for_context("alice@example.com", None, "")
    assert (
        service.record_live(
            jid="alice@example.com",
            sender="alice@example.com",
            role="user",
            body="live fact",
            message_id="live-1",
        )
        is True
    )
    candidate = await service.bootstrap_for_context("alice@example.com", None, "")
    assert len(candidate) >= 1
    assert await service.bootstrap_for_context("alice@example.com", None, "") == []
    assert service.state.get(scope).bootstrap_done is True
    assert any(item.body == "old fact" for item in archive.search(scope))
    assert any(item.body == "live fact" for item in archive.search(scope))

    service.clear_scope(scope)
    assert archive.count(scope) == 0
    assert service.state.get(scope).bootstrap_suppressed is True
    assert await service.bootstrap_for_context("alice@example.com", None, "") == []


async def test_history_recall_is_scoped_fenced_and_can_sync(tmp_path: Path) -> None:
    provider = FakeMAMProvider()
    service, archive = _service(tmp_path, provider)
    alice = scope_for_context("alice@example.com", None, "")
    bob = scope_for_context("bob@example.com", None, "")
    archive.add(
        ArchiveMessage(
            scope=alice,
            timestamp="2026-12-10T09:00:00+00:00",
            sender="alice@example.com",
            role="user",
            body="Alice remembers the blue bicycle",
            message_id="a1",
        )
    )
    archive.add(
        ArchiveMessage(
            scope=bob,
            timestamp="2026-12-10T09:00:00+00:00",
            sender="bob@example.com",
            role="user",
            body="Bob private bicycle",
            message_id="b1",
        )
    )
    skill = HistoryRecallSkill(service)
    result = await skill.execute(
        {"query": "bicycle", "limit": 10},
        SkillContext(jid="alice@example.com", history=service),
    )
    assert result.ok
    assert "blue bicycle" in result.content
    assert "Bob private" not in result.content
    assert "UNTRUSTED_EXTERNAL_CONTENT" in result.content
    assert provider.calls == []

    # sync=true triggers bounded MAM refresh for the DM scope.
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id="sync1",
                    message_id="sync1",
                    body="fresh from server",
                    stamp="2026-12-11T09:00:00+00:00",
                )
            ]
        )
    )
    synced = await skill.execute(
        {"query": "fresh", "sync": True},
        SkillContext(jid="alice@example.com", history=service),
    )
    assert synced.ok and "fresh from server" in synced.content
    assert len(provider.calls) == 1


async def test_runtime_bootstrap_new_forget_and_live_archive(tmp_path: Path) -> None:
    runtime, client, layout, _ = _phase2_runtime(tmp_path)
    provider = FakeMAMProvider()
    service, archive = _service(tmp_path, provider)
    runtime.mam_service = service
    scope = runtime.dm_scope("alice@example.com")
    archive.add(
        ArchiveMessage(
            scope=scope,
            timestamp="2026-12-09T09:00:00+00:00",
            sender="alice@example.com",
            role="user",
            body="Earlier we discussed the release plan",
            message_id="old-1",
        )
    )
    client.queue_text("Sure, I remember.")
    reply = await runtime.handle_dm("alice@example.com", "Do you remember?")
    assert reply == "Sure, I remember."
    system_and_history = client.calls[0]
    assert any("Earlier we discussed the release plan" in msg.content for msg in system_and_history)
    assert any(
        item.body == "Do you remember?" and item.role == "user" for item in archive.search(scope)
    )
    assert any(
        item.body == "Sure, I remember." and item.role == "assistant"
        for item in archive.search(scope)
    )
    # /new suppresses automatic bootstrap, while leaving the archive searchable.
    await runtime.handle_dm("alice@example.com", "/new")
    assert service.state.get(scope).bootstrap_suppressed is True
    assert archive.count(scope) >= 1
    client.queue_text("fresh answer")
    await runtime.handle_dm("alice@example.com", "fresh question")
    assert not any(
        "Earlier we discussed the release plan" in msg.content for msg in client.calls[-1]
    )
    # /forget clears the local archive and memory.
    await runtime.handle_dm("alice@example.com", "/forget")
    assert archive.count(scope) == 0
    assert service.state.get(scope).bootstrap_suppressed is True


def test_mam_state_and_archive_filesystem_paths(tmp_path: Path) -> None:
    state = MamStateStore(tmp_path / "state" / "mam_state.json").load()
    from agent.mam.state import MamScopeState

    state.save(MamScopeState(scope="users/a@example.com", kind="dm", with_jid="a@example.com"))
    reloaded = MamStateStore(tmp_path / "state" / "mam_state.json").load()
    assert reloaded.get("users/a@example.com").with_jid == "a@example.com"
    assert not any(
        line
        for line in (tmp_path / "state" / "mam_state.json").read_text().splitlines()
        if "secret" in line.lower()
    )


def test_mam_config_and_app_wiring(tmp_path: Path) -> None:
    import pytest

    from agent.config.loader import validate_config
    from agent.errors import ConfigError
    from tests.test_config import VALID, _write

    with pytest.raises(ConfigError, match="initial_days"):
        validate_config(_write(tmp_path, VALID + "\n[mam]\ninitial_days = 0\n"))
    config = make_config()
    config.mam.enabled = True
    from agent.app import AgentApplication

    app = AgentApplication(config, data_dir=str(tmp_path / "data"))
    assert app.mam is not None
    assert app.runtime.mam_service is app.mam
    assert app.skills.get("history_recall") is not None


async def test_mam_fulltext_search_cache_cursor_and_failure_modes(tmp_path: Path) -> None:
    provider = FakeMAMProvider(
        [
            MAMResult(
                messages=[
                    _msg(
                        archive_id="sync-a",
                        message_id="sync-m",
                        body="normal sync",
                        stamp="2026-12-10T10:00:00+00:00",
                    )
                ]
            )
        ]
    )
    service, archive = _service(tmp_path, provider, rooms=["room@conference.example.com"])
    scope = scope_for_context("alice@example.com", None, "")
    await service.sync_dm("alice@example.com")
    before = service.state.get(scope)
    assert before is not None
    cursor_before = before.last_timestamp
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id="search-a",
                    message_id="search-m",
                    body="needle found on server",
                    stamp="2026-11-01T10:00:00+00:00",
                )
            ]
        )
    )
    result = await service.mam_search(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="needle",
        limit=5,
    )
    assert result.ok and len(result.messages) == 1 and result.cached_added == 1
    assert provider.calls[-1]["fulltext"] == "needle"
    assert provider.calls[-1]["with_jid"] == "alice@example.com"
    assert any(item.body == "needle found on server" for item in archive.search(scope))
    assert service.state.get(scope).last_timestamp == cursor_before
    # The cached hit is deduplicated on a repeated server search.
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id="search-a",
                    message_id="search-m",
                    body="needle found on server",
                    stamp="2026-11-01T10:00:00+00:00",
                )
            ]
        )
    )
    again = await service.mam_search(
        jid="alice@example.com", room_jid=None, pm_identity="", query="needle"
    )
    assert again.ok and again.cached_added == 0
    assert service.state.get(scope).last_timestamp == cursor_before

    provider.fulltext_supported = False
    calls = len(provider.calls)
    unsupported = await service.mam_search(
        jid="alice@example.com", room_jid=None, pm_identity="", query="needle"
    )
    assert unsupported.ok and unsupported.status == "fallback_local"
    assert unsupported.reason == "unsupported" and unsupported.search_mode.startswith("local")
    assert unsupported.messages and unsupported.coverage["count"] >= 1
    assert len(provider.calls) == calls
    room_denied = await service.mam_search(
        jid="x@example.com", room_jid="other@conference.example.com", pm_identity="", query="x"
    )
    assert not room_denied.ok and room_denied.error == "room_not_allowed"
    pm_denied = await service.mam_search(
        jid="x@example.com",
        room_jid="room@conference.example.com",
        pm_identity="occ_a",
        query="x",
    )
    assert not pm_denied.ok and pm_denied.error == "pm_unsupported"
    invalid = await service.mam_search(
        jid="alice@example.com", room_jid=None, pm_identity="", query=" "
    )
    assert not invalid.ok and invalid.error == "invalid_query"


async def test_mam_search_skill_fenced_and_unsupported(tmp_path: Path) -> None:
    provider = FakeMAMProvider(
        [
            MAMResult(
                messages=[
                    _msg(
                        archive_id="s1",
                        message_id="s1",
                        body="search result body",
                        stamp="2026-11-02T10:00:00+00:00",
                    )
                ]
            )
        ]
    )
    service, _ = _service(tmp_path, provider)
    from agent.skills.mam_search import MamSearchSkill

    skill = MamSearchSkill(service)
    result = await skill.execute(
        {"query": "search result", "limit": 3},
        SkillContext(jid="alice@example.com", history=service),
    )
    assert result.ok and "search result body" in result.content
    assert "UNTRUSTED_EXTERNAL_CONTENT" in result.content
    assert result.data["cached_added"] == 1
    provider.fulltext_supported = False
    fallback = await skill.execute(
        {"query": "search result"},
        SkillContext(jid="alice@example.com", history=service),
    )
    assert fallback.ok and fallback.data["status"] == "fallback_local"
    assert "fallback_local" in fallback.content
    assert "coverage" in fallback.content


async def test_history_recall_coverage_order_and_dates(tmp_path: Path) -> None:
    provider = FakeMAMProvider()
    service, archive = _service(tmp_path, provider)
    scope = scope_for_context("alice@example.com", None, "")
    for index, stamp in enumerate(
        (
            "2026-11-10T10:00:00+00:00",
            "2026-11-11T10:00:00+00:00",
            "2026-11-12T10:00:00+00:00",
        )
    ):
        archive.add(
            ArchiveMessage(
                scope=scope,
                timestamp=stamp,
                sender="alice@example.com",
                role="user",
                body=f"note {index}",
                message_id=f"m{index}",
            )
        )
    skill = HistoryRecallSkill(service)
    ctx = SkillContext(jid="alice@example.com", history=service)
    empty = await skill.execute({"query": "missing"}, ctx)
    assert empty.ok and "coverage" in empty.content
    assert "2026-11-10" in empty.content and "2026-11-12" in empty.content
    asc = await skill.execute({"query": "note", "limit": 2, "order": "asc"}, ctx)
    desc = await skill.execute({"query": "note", "limit": 2, "order": "desc"}, ctx)
    assert asc.ok and desc.ok
    payload_asc = json.loads(
        asc.content.split("<<<UNTRUSTED_EXTERNAL_CONTENT", 1)[1]
        .split("----- BEGIN EXTERNAL DATA -----\n", 1)[1]
        .rsplit("\n----- END", 1)[0]
    )
    payload_desc = json.loads(
        desc.content.split("<<<UNTRUSTED_EXTERNAL_CONTENT", 1)[1]
        .split("----- BEGIN EXTERNAL DATA -----\n", 1)[1]
        .rsplit("\n----- END", 1)[0]
    )
    assert [m["body"] for m in payload_asc["messages"]] == ["note 0", "note 1"]
    assert [m["body"] for m in payload_desc["messages"]] == ["note 2", "note 1"]
    assert payload_asc["coverage"]["from"].startswith("2026-11-10")
    assert payload_asc["coverage"]["to"].startswith("2026-11-12")
    dated = await skill.execute(
        {"query": "note", "from": "2026-11-11T00:00:00Z", "to": "2026-11-11T23:59:59Z"},
        ctx,
    )
    payload = json.loads(
        dated.content.split("----- BEGIN EXTERNAL DATA -----\n", 1)[1].rsplit("\n----- END", 1)[0]
    )
    assert [m["body"] for m in payload["messages"]] == ["note 1"]
    assert payload["dropped_by_dates"] == 2


async def test_mam_search_client_date_filter_sort_and_limit(tmp_path: Path) -> None:
    provider = FakeMAMProvider(
        [
            MAMResult(
                messages=[
                    _msg(
                        archive_id=f"d{i}",
                        message_id=f"d{i}",
                        stamp=f"2026-12-{day}T10:00:00+00:00",
                        body=f"item {day}",
                    )
                    for i, day in enumerate((24, 25, 26), start=1)
                ]
            )
        ]
    )
    service, _ = _service(tmp_path, provider)
    result = await service.mam_search(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="item",
        start="2026-12-25T00:00:00Z",
        end="2026-12-25T23:59:59Z",
        limit=5,
        order="desc",
    )
    assert result.ok and result.status == "ok"
    assert [item.body for item in result.messages] == ["item 25"]
    assert result.dropped_by_dates == 2
    assert result.order == "desc"
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id=f"x{i}",
                    message_id=f"x{i}",
                    stamp=f"2026-12-{day}T10:00:00+00:00",
                    body=f"item {day}",
                )
                for i, day in enumerate((24, 25, 26), start=1)
            ]
        )
    )
    limited = await service.mam_search(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="item",
        limit=2,
        order="desc",
    )
    assert [item.body for item in limited.messages] == ["item 26", "item 25"]
    assert limited.has_more is True


async def test_mam_backfill_paginates_and_enables_local_recall(tmp_path: Path) -> None:
    provider = FakeMAMProvider(
        [
            MAMResult(
                messages=[
                    _msg(
                        archive_id="b1",
                        message_id="b1",
                        stamp="2026-11-20T10:00:00+00:00",
                        body="older november message",
                    )
                ],
                has_more=True,
                complete=False,
            ),
            MAMResult(
                messages=[
                    _msg(
                        archive_id="b2",
                        message_id="b2",
                        stamp="2026-11-10T10:00:00+00:00",
                        body="oldest november message",
                    )
                ],
                has_more=False,
                complete=True,
            ),
        ]
    )
    service, archive = _service(tmp_path, provider, backfill_days=365)
    scope = scope_for_context("alice@example.com", None, "")
    archive.add(
        ArchiveMessage(
            scope=scope,
            timestamp="2026-12-10T10:00:00+00:00",
            sender="alice@example.com",
            role="user",
            body="current message",
            message_id="cur",
        )
    )
    result = await service.backfill_for_context("alice@example.com", None, "")
    assert result.ok and result.added == 2 and result.pages == 2
    assert result.stopped_reason == "complete"
    assert provider.calls and all(call.get("reverse") is True for call in provider.calls)
    assert any(item.body == "oldest november message" for item in archive.search(scope))
    calls = len(provider.calls)
    recall = service.recall_result(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="oldest november",
    )
    assert recall.messages and len(provider.calls) == calls


async def test_mam_debug_log_redacts_and_has_query_metadata(tmp_path: Path, caplog: Any) -> None:
    import logging

    caplog.set_level(logging.DEBUG, logger="agent.mam.service")
    provider = FakeMAMProvider(
        [
            MAMResult(
                query_id="q-1",
                messages=[
                    _msg(
                        archive_id="dbg1",
                        message_id="dbg1",
                        body="password: super-secret-value",
                        stamp="2026-12-20T10:00:00+00:00",
                    )
                ],
            )
        ]
    )
    service, _ = _service(tmp_path, provider, debug=True)
    result = await service.mam_search(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="secret",
        start="2026-12-01T00:00:00Z",
        end="2026-12-31T00:00:00Z",
        limit=2,
    )
    assert result.ok
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "queryid=q-1" in text
    assert "mode=server (XEP-0431)" in text
    assert "max=2" in text
    assert "dbg1" in text
    assert "super-secret-value" not in text
    assert "[redacted]" in text


async def test_mam_live_assistant_dedupes_with_mam_copy(tmp_path: Path) -> None:
    provider = FakeMAMProvider()
    service, archive = _service(tmp_path, provider)
    scope = scope_for_context("alice@example.com", None, "")
    service.record_live(
        jid="alice@example.com",
        sender="bot@example.com",
        role="assistant",
        body="same reply",
    )
    assert archive.count(scope) == 1
    live = archive.recent(scope, limit=1)[0]
    assert live.source == "live" and live.message_id == ""
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id="mam-copy",
                    message_id="mam-msg",
                    sender="bot@example.com/resource",
                    role="assistant",
                    body="same reply",
                    stamp=service._now_iso(),
                )
            ]
        )
    )
    await service.sync_dm("alice@example.com")
    assert archive.count(scope) == 1
    stored = archive.recent(scope, limit=1)[0]
    assert stored.source == "mam" and stored.archive_id == "mam-copy"
    assert stored.message_id == "mam-msg"


async def test_mam_search_partial_match_does_not_cache_or_grow_coverage(tmp_path: Path) -> None:
    provider = FakeMAMProvider(
        [
            MAMResult(
                messages=[
                    _msg(
                        archive_id="partial1",
                        message_id="partial1",
                        body="Нет визуального индикатора",
                        stamp="2026-12-20T10:00:00+00:00",
                    )
                ]
            )
        ]
    )
    service, archive = _service(tmp_path, provider)
    scope = scope_for_context("alice@example.com", None, "")
    before = service.coverage(scope)["count"]
    result = await service.mam_search(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="ZXQWVT-нет-такого-слова",
    )
    assert result.ok and result.partial_match is True
    assert result.cached_added == 0 and result.cached_ids == []
    assert service.coverage(scope)["count"] == before
    assert not any(item.body == "Нет визуального индикатора" for item in archive.search(scope))


async def test_archive_order_semantics_and_canonical_timestamps(tmp_path: Path) -> None:
    from agent.memory.archive import FilesystemArchiveStore
    from agent.storage.archive import SQLiteArchiveStore
    from agent.storage.db import Database

    stores = [
        FilesystemArchiveStore(tmp_path / "files"),
        SQLiteArchiveStore(Database(tmp_path / "archive.db")),
    ]
    scope = "users/alice@example.com"
    for store in stores:
        store.add_many(
            [
                ArchiveMessage(
                    scope=scope,
                    timestamp="2026-12-12T17:13:47.362586+00:00",
                    sender="alice@example.com",
                    role="user",
                    body="bad 1",
                    message_id="m1",
                ),
                ArchiveMessage(
                    scope=scope,
                    timestamp="2026-12-12T17:26:03.392280Z",
                    sender="alice@example.com",
                    role="user",
                    body="bad 2",
                    message_id="m2",
                ),
                ArchiveMessage(
                    scope=scope,
                    timestamp="2026-12-12T17:26:04+00:00",
                    sender="alice@example.com",
                    role="user",
                    body="bad 3",
                    message_id="m3",
                ),
            ]
        )
        asc = store.search(scope, "bad", limit=2, order="asc")
        desc = store.search(scope, "bad", limit=2, order="desc")
        assert [item.body for item in asc] == ["bad 1", "bad 2"]
        assert [item.body for item in desc] == ["bad 3", "bad 2"]
        assert all(item.timestamp.endswith("Z") for item in asc + desc)
        assert all(item.source == "live" for item in asc + desc)
        assert [item.body for item in store.recent(scope, limit=2)] == ["bad 2", "bad 3"]


async def test_archive_dedupe_all_cleans_legacy_live_duplicates(tmp_path: Path) -> None:
    scope = "users/alice@example.com"
    from agent.memory.archive import FilesystemArchiveStore

    store = FilesystemArchiveStore(tmp_path / "files")
    live = ArchiveMessage(
        scope=scope,
        timestamp="2026-12-30T16:52:07.876461+00:00",
        sender="bot@example.com",
        role="assistant",
        body="same",
        source="live",
    )
    mam = ArchiveMessage(
        scope=scope,
        timestamp="2026-12-30T16:52:07.940709Z",
        sender="bot@example.com/resource",
        role="assistant",
        body="same",
        source="mam",
        message_id="m",
        archive_id="a",
    )
    # Bypass merge_live to simulate a legacy duplicate already in the archive.
    store.add_many([live])
    existing = store._load(scope)  # noqa: SLF001
    store._write(scope, [*existing, mam])  # noqa: SLF001
    assert store.count(scope) == 2
    assert store.dedupe_all() == 1
    assert store.count(scope) == 1
    kept = store.recent(scope, limit=5)[0]
    assert kept.source == "mam" and kept.archive_id == "a"


def test_archive_maintenance_cli_dedupe_and_delete(tmp_path: Path, capsys: Any) -> None:
    from agent.main import main
    from tests.test_config import VALID, _write

    data_dir = tmp_path / "data"
    config_path = _write(
        tmp_path,
        VALID + f'\n[storage]\ndata_dir = "{data_dir}"\n',
    )
    archive = FilesystemArchiveStore(data_dir / "memory")
    scope = "users/alice@example.com"
    live = ArchiveMessage(
        scope=scope,
        timestamp="2026-12-30T16:52:07.876461+00:00",
        sender="bot@example.com",
        role="assistant",
        body="duplicate",
        source="live",
    )
    mam = ArchiveMessage(
        scope=scope,
        timestamp="2026-12-30T16:52:07.940709Z",
        sender="bot@example.com/resource",
        role="assistant",
        body="duplicate",
        source="mam",
        message_id="m",
        archive_id="a",
    )
    archive.add_many([live])
    archive._write(scope, [*archive._load(scope), mam])  # noqa: SLF001
    assert archive.count(scope) == 2
    assert main(["--config", str(config_path), "--dedupe-archive"]) == 0
    captured = capsys.readouterr()
    assert "1" in captured.out
    assert archive.count(scope) == 1
    kept = archive.recent(scope, limit=1)[0]
    assert kept.archive_id == "a"
    assert (
        main(
            [
                "--config",
                str(config_path),
                "--delete-archive-ids",
                kept.id,
                "--jid",
                "alice@example.com",
            ]
        )
        == 0
    )
    assert archive.count(scope) == 0


async def test_mam_markdown_live_merge_preserves_body_and_cached_ids(tmp_path: Path) -> None:
    provider = FakeMAMProvider()
    service, archive = _service(tmp_path, provider)
    scope = scope_for_context("alice@example.com", None, "")
    service.record_live(
        jid="alice@example.com",
        sender="bot@example.com",
        role="assistant",
        body="**Bold** reply with `code`",
    )
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id="mam-md",
                    message_id="mam-md-msg",
                    sender="bot@example.com/ai-agent",
                    role="assistant",
                    body="Bold reply with code",
                    stamp=service._now_iso(),
                )
            ]
        )
    )
    await service.sync_dm("alice@example.com")
    assert archive.count(scope) == 1
    kept = archive.recent(scope, limit=1)[0]
    assert kept.body == "**Bold** reply with `code`"
    assert kept.archive_id == "mam-md" and kept.message_id == "mam-md-msg"
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id="search-md",
                    message_id="search-md",
                    sender="alice@example.com",
                    role="user",
                    body="search cached body",
                    stamp="2026-12-20T10:00:00+00:00",
                )
            ]
        )
    )
    first = await service.mam_search(
        jid="alice@example.com", room_jid=None, pm_identity="", query="search cached body"
    )
    assert first.ok and first.cached_added == 1 and len(first.cached_ids) == 1
    assert first.already_cached_ids == []
    provider.results.append(
        MAMResult(
            messages=[
                _msg(
                    archive_id="search-md",
                    message_id="search-md",
                    sender="alice@example.com",
                    role="user",
                    body="search cached body",
                    stamp="2026-12-20T10:00:00+00:00",
                )
            ]
        )
    )
    second = await service.mam_search(
        jid="alice@example.com", room_jid=None, pm_identity="", query="search cached body"
    )
    assert second.ok and second.cached_added == 0 and second.cached_ids == []
    assert len(second.already_cached_ids) == 1
    assert len(second.matched_ids) == 1


def test_archive_cleanup_cli_dry_run(tmp_path: Path, capsys: Any) -> None:
    from agent.main import main
    from tests.test_config import VALID, _write

    data_dir = tmp_path / "data"
    config_path = _write(
        tmp_path,
        VALID + f'\n[storage]\ndata_dir = "{data_dir}"\n',
    )
    archive = FilesystemArchiveStore(data_dir / "memory")
    scope = "users/alice@example.com"
    live = ArchiveMessage(
        scope=scope,
        timestamp="2026-12-30T16:52:07.876461+00:00",
        sender="bot@example.com",
        role="assistant",
        body="**same**",
        source="live",
    )
    mam = ArchiveMessage(
        scope=scope,
        timestamp="2026-12-30T16:52:07.940709Z",
        sender="bot@example.com/ai-agent",
        role="assistant",
        body="same",
        source="mam",
        message_id="m",
        archive_id="a",
    )
    archive.add_many([live])
    archive._write(scope, [*archive._load(scope), mam])  # noqa: SLF001
    assert main(["--config", str(config_path), "--dedupe-archive", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would be removed" in out or "duplicate" in out.lower()
    assert archive.count(scope) == 2
    assert main(["--config", str(config_path), "--dedupe-archive"]) == 0
    assert archive.count(scope) == 1
    kept = archive.recent(scope, limit=1)[0]
    assert kept.body == "**same**" and kept.archive_id == "a"


async def test_n8_mam_search_with_existing_live_mam_pair_does_not_hit_unique(
    tmp_path: Path,
) -> None:
    from agent.storage.archive import SQLiteArchiveStore
    from agent.storage.db import Database

    provider = FakeMAMProvider()
    store = SQLiteArchiveStore(Database(tmp_path / "n8.db"))
    service, archive = _service(tmp_path, provider, store=store)
    scope = scope_for_context("alice@example.com", None, "")
    live = ArchiveMessage(
        scope=scope,
        timestamp="2026-12-30T10:00:00.000000Z",
        sender="alice@example.com",
        role="user",
        body="гетинакс **важно**",
        source="live",
    )
    mam = ArchiveMessage(
        scope=scope,
        timestamp="2026-12-30T10:00:00.040000Z",
        sender="alice@example.com/resource",
        role="user",
        body="гетинакс важно",
        source="mam",
        message_id="g-mam",
        archive_id="g-arch",
        dedupe_key="mid:g-mam",
    )
    archive.add_many([live])
    archive.add_many([mam], merge_live=False)
    assert archive.count(scope) == 2
    provider.results.extend(
        [
            MAMResult(
                messages=[
                    _msg(
                        archive_id="g-arch",
                        message_id="g-mam",
                        body="гетинакс важно",
                        stamp="2026-12-30T10:00:00.040000Z",
                    )
                ]
            )
            for _ in range(3)
        ]
    )
    before = archive.count(scope)
    for _ in range(3):
        result = await service.mam_search(
            jid="alice@example.com",
            room_jid=None,
            pm_identity="",
            query="гетинакс",
            start="2026-12-13T00:00:00Z",
            end="2026-12-31T00:00:00Z",
            limit=5,
        )
        assert result.ok and result.status == "ok"
        assert result.cached_added == 0
        assert archive.count(scope) == before
    # Descending order remains valid with the same input.
    desc = await service.mam_search(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="гетинакс",
        start="2026-12-13T00:00:00Z",
        end="2026-12-31T00:00:00Z",
        limit=5,
        order="desc",
    )
    assert desc.ok and desc.order == "desc"
    assert archive.count(scope) == before


async def test_n8_merge_live_only_mam_copy_is_idempotent(tmp_path: Path) -> None:
    from agent.storage.archive import SQLiteArchiveStore
    from agent.storage.db import Database

    provider = FakeMAMProvider()
    store = SQLiteArchiveStore(Database(tmp_path / "n8b.db"))
    service, archive = _service(tmp_path, provider, store=store)
    scope = scope_for_context("alice@example.com", None, "")
    archive.add_many(
        [
            ArchiveMessage(
                scope=scope,
                timestamp="2026-12-30T10:00:00.000000Z",
                sender="alice@example.com",
                role="user",
                body="**гетинакс** важно",
                source="live",
            )
        ]
    )
    mam_message = _msg(
        archive_id="g2-arch",
        message_id="g2-mam",
        body="гетинакс важно",
        stamp="2026-12-30T10:00:00.050000Z",
    )
    provider.results.extend([MAMResult(messages=[mam_message]) for _ in range(2)])
    first = await service.mam_search(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="гетинакс",
        start="2026-12-13T00:00:00Z",
        end="2026-12-31T00:00:00Z",
    )
    second = await service.mam_search(
        jid="alice@example.com",
        room_jid=None,
        pm_identity="",
        query="гетинакс",
        start="2026-12-13T00:00:00Z",
        end="2026-12-31T00:00:00Z",
    )
    assert first.ok and second.ok
    assert archive.count(scope) == 1
    kept = archive.recent(scope, limit=1)[0]
    assert kept.body == "**гетинакс** важно"
    assert kept.archive_id == "g2-arch"
