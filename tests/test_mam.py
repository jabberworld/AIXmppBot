"""MAM archive, sync, recall and runtime bootstrap tests."""

from __future__ import annotations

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
    assert result.ok and result.fetched == 3 and result.added == 2
    scope = scope_for_context("alice@example.com", None, "")
    items = archive.search(scope)
    assert [item.body for item in items] == ["hello from mam", "answer from mam"]
    assert service.state.get(scope) is not None
    assert service.state.get(scope).last_timestamp == "2026-12-10T10:00:00+00:00"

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
    assert not unsupported.ok and unsupported.error == "fulltext_unsupported"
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
        {"query": "find me", "limit": 3},
        SkillContext(jid="alice@example.com", history=service),
    )
    assert result.ok and "search result body" in result.content
    assert "UNTRUSTED_EXTERNAL_CONTENT" in result.content
    assert result.data["cached_added"] == 1
    provider.fulltext_supported = False
    denied = await skill.execute(
        {"query": "find me"},
        SkillContext(jid="alice@example.com", history=service),
    )
    assert not denied.ok
    assert "support" in (denied.error or "").lower()
