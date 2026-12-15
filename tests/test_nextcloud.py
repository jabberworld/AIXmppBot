"""Nextcloud CardDAV/CalDAV setup, actions and reminder polling."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from agent.net.fetch import FetchResult
from agent.nextcloud.client import build_event_ical, parse_ical_events
from agent.nextcloud.service import NextcloudService
from agent.nextcloud.store import NextcloudAccountStore, NextcloudStateStore
from agent.security.capabilities import CapabilityGrant
from agent.security.credentials import Redactor
from agent.security.room_permissions import RoomAction
from agent.skills.base import SkillContext
from agent.skills.nextcloud import NextcloudSkill

BASE = "https://cloud.example"
BOOK_HREF = "/remote.php/dav/addressbooks/users/alice/contacts/"
CAL_HREF = "/remote.php/dav/calendars/users/alice/personal/"


class FakeDavFetcher:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, bytes | None, dict[str, str] | None]] = []
        self.contacts: dict[str, str] = {}
        self.events: dict[str, str] = {}
        self.fail_status = 0
        self.books = [
            ("contacts", "Contacts", "/remote.php/dav/addressbooks/users/alice/contacts/")
        ]
        self.calendars = [
            ("personal", "Personal", "/remote.php/dav/calendars/users/alice/personal/")
        ]

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> FetchResult:
        self.requests.append((method, url, content, headers))
        if self.fail_status:
            return self._result(url, self.fail_status, b"")
        if method == "PROPFIND" and url.endswith("/addressbooks/users/alice/"):
            return self._result(url, 207, self._books_xml())
        if method == "PROPFIND" and url.endswith("/calendars/users/alice/"):
            return self._result(url, 207, self._calendars_xml())
        if method == "REPORT" and "/addressbooks/users/alice/" in url:
            return self._result(url, 207, self._contacts_xml())
        if method == "REPORT" and "/calendars/users/alice/" in url:
            return self._result(url, 207, self._events_xml(content or b""))
        if method == "PUT" and url.endswith(".vcf"):
            self.contacts[url] = (content or b"").decode()
            return self._result(url, 201, b"")
        if method == "PUT" and url.endswith(".ics"):
            self.events[url] = (content or b"").decode()
            return self._result(url, 201, b"")
        if method == "DELETE":
            self.contacts.pop(url, None)
            self.events.pop(url, None)
            return self._result(url, 204, b"")
        return self._result(url, 404, b"")

    @staticmethod
    def _result(url: str, status: int, body: bytes) -> FetchResult:
        return FetchResult(url=url, status_code=status, content_type="application/xml", body=body)

    def _books_xml(self) -> bytes:
        responses = []
        for _id, name, href in self.books:
            responses.append(
                f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
                f"<d:displayname>{escape(name)}</d:displayname>"
                "<d:resourcetype><d:collection/><c:addressbook/></d:resourcetype>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
            )
        return (
            '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
            'xmlns:c="urn:ietf:params:xml:ns:carddav">' + "".join(responses) + "</d:multistatus>"
        ).encode()

    def _calendars_xml(self) -> bytes:
        responses = []
        for _id, name, href in self.calendars:
            responses.append(
                f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
                f"<d:displayname>{escape(name)}</d:displayname>"
                "<d:resourcetype><d:collection/><cal:calendar/></d:resourcetype>"
                '<cal:supported-calendar-component-set><cal:comp name="VEVENT"/>'
                "</cal:supported-calendar-component-set>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
            )
        return (
            '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
            'xmlns:cal="urn:ietf:params:xml:ns:caldav">' + "".join(responses) + "</d:multistatus>"
        ).encode()

    def _contacts_xml(self) -> bytes:
        responses = []
        for url, card in self.contacts.items():
            href = "/" + url.split("://", 1)[1].split("/", 1)[1]
            responses.append(
                f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
                f"<c:address-data>{escape(card)}</c:address-data>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
            )
        return (
            '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
            'xmlns:c="urn:ietf:params:xml:ns:carddav">' + "".join(responses) + "</d:multistatus>"
        ).encode()

    def _events_xml(self, _request_body: bytes) -> bytes:
        responses = []
        for url, ics in self.events.items():
            href = "/" + url.split("://", 1)[1].split("/", 1)[1]
            responses.append(
                f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
                f"<cal:calendar-data>{escape(ics)}</cal:calendar-data>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
            )
        return (
            '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
            'xmlns:cal="urn:ietf:params:xml:ns:caldav">' + "".join(responses) + "</d:multistatus>"
        ).encode()


def _service(
    tmp_path: Path,
    fetcher: FakeDavFetcher,
    *,
    deliver=None,
    now: datetime | None = None,
) -> tuple[NextcloudService, NextcloudAccountStore, NextcloudStateStore, Redactor]:
    redactor = Redactor()
    accounts = NextcloudAccountStore(tmp_path / "nextcloud_accounts.json", redactor=redactor)
    state = NextcloudStateStore(tmp_path / "nextcloud_reminder_state.json")
    clock = (lambda: now) if now is not None else (lambda: datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    service = NextcloudService(
        accounts,
        state,
        fetcher,
        redactor,
        {"poll_interval": 60, "lookahead_days": 7},
        deliver=deliver,
        clock=clock,
    )
    return service, accounts, state, redactor


async def _connect(service: NextcloudService) -> str:
    scope = "user:alice@example.com"
    service.begin_setup(scope, base_url="https://cloud.example", username="alice")
    reply = await service.handle_secret(scope, "app-password")
    assert reply is not None and "connected" in reply.lower()
    return scope


async def test_nextcloud_setup_status_and_redaction(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, accounts, _, redactor = _service(tmp_path, fetcher)
    scope = "user:alice@example.com"
    prompt = service.begin_setup(scope, base_url="https://cloud.example/", username="alice")
    assert "password" in prompt.lower()
    reply = await service.handle_secret(scope, "app-password")
    assert reply is not None and "connected" in reply.lower()
    account = accounts.get(scope)
    assert account is not None
    assert account.addressbook_name == "Contacts"
    assert account.calendar_name == "Personal"
    assert redactor.redact("password=app-password") == "password=***"
    assert stat.S_IMODE((tmp_path / "nextcloud_accounts.json").stat().st_mode) == 0o600
    status = await service.status(scope)
    assert status["connected"] is True
    assert "app-password" not in json.dumps(status)


async def test_nextcloud_failed_setup_keeps_pending_and_hides_password(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    fetcher.fail_status = 401
    service, accounts, _, _ = _service(tmp_path, fetcher)
    scope = "user:alice@example.com"
    service.begin_setup(scope, base_url="https://cloud.example", username="alice")
    failed = await service.handle_secret(scope, "wrong-password")
    assert failed is not None and "failed" in failed.lower()
    assert "wrong-password" not in failed
    assert accounts.get(scope) is None
    fetcher.fail_status = 0
    retried = await service.handle_secret(scope, "good-password")
    assert retried is not None and "connected" in retried.lower()
    assert accounts.get(scope) is not None


async def test_nextcloud_contact_crud_addressbook_switch_and_birthdays(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    fetcher.books.append(("work", "Work", "/remote.php/dav/addressbooks/users/alice/work/"))
    service, accounts, _, _ = _service(tmp_path, fetcher)
    scope = await _connect(service)

    books = await service.list_addressbooks(scope)
    assert [book["name"] for book in books] == ["Contacts", "Work"]
    await service.set_addressbook(scope, "Work")
    assert accounts.get(scope).addressbook_name == "Work"

    created = await service.add_contact(
        scope,
        name="Alice Example",
        birthday="1990-12-20",
        email="alice@example.com",
        phone="+100",
    )
    assert created["uid"]
    contacts = await service.list_contacts(scope, query="alice")
    assert len(contacts) == 1
    found = await service.get_contact(scope, "Alice Example")
    assert found["birthday"] == "1990-12-20"
    updated = await service.update_contact(scope, created["uid"], name="Alice Updated")
    assert updated["name"] == "Alice Updated"
    assert updated["birthday"] == "1990-12-20"

    days = await service.birthdays(scope, days=400)
    assert days and days[0]["name"] == "Alice Updated"
    await service.delete_contact(scope, created["uid"])
    assert await service.list_contacts(scope) == []


async def test_nextcloud_event_reminder_and_delete(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    service, _, state, _ = _service(tmp_path, fetcher, now=now)
    scope = await _connect(service)
    created = await service.add_event(
        scope,
        summary="Hospital",
        start="2026-12-01T17:00:00Z",
        end="2026-12-01T18:00:00Z",
        remind_before_minutes=120,
        target={"deliver": "dm", "target_jid": "alice@example.com", "room_jid": ""},
    )
    assert created["uid"]
    events = await service.list_events(
        scope, start="2026-12-01T00:00:00Z", end="2026-12-02T00:00:00Z"
    )
    assert events[0]["summary"] == "Hospital"
    assert events[0]["reminders"] == ["2026-12-01T15:00:00+00:00"]
    assert state.target_for(service._target_key(scope, CAL_HREF, created["uid"]))
    await service.delete_event(scope, created["uid"])
    assert (
        await service.list_events(scope, start="2026-12-01T00:00:00Z", end="2026-12-02T00:00:00Z")
        == []
    )


async def test_nextcloud_reminder_polling_only_explicit_and_dedupes(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    now = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    delivered: list[tuple[dict[str, str], str, dict[str, Any]]] = []

    async def deliver(target, message, event):
        delivered.append((target, message, event))
        return True

    service, _, _, _ = _service(tmp_path, fetcher, deliver=deliver, now=now)
    scope = await _connect(service)
    await service.add_event(
        scope,
        summary="Hospital",
        start="2026-12-01T17:00:00Z",
        end="2026-12-01T18:00:00Z",
        remind_before_minutes=120,
    )
    await service.add_event(
        scope,
        summary="No reminder",
        start="2026-12-01T17:00:00Z",
        end="2026-12-01T18:00:00Z",
    )
    fired = await service.poll_once(now)
    assert len(fired) == 1
    assert len(delivered) == 1
    assert "Hospital" in delivered[0][1]
    assert delivered[0][0]["deliver"] == "dm"
    assert await service.poll_once(now) == []
    assert len(delivered) == 1


async def test_nextcloud_skill_permissions_and_birthday_reminder(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    skill = NextcloudSkill(service)
    grants = [
        CapabilityGrant.parse("network", ["cloud.example:443"]),
        CapabilityGrant.parse("state"),
        CapabilityGrant.parse("schedule"),
    ]
    dm = SkillContext(jid="alice@example.com", grants=grants)
    result = await skill.execute(
        {"action": "configure", "base_url": "https://cloud.example", "username": "alice"}, dm
    )
    assert result.ok
    result = await skill.execute({"action": "status"}, dm)
    assert result.ok
    assert await service.handle_secret("user:alice@example.com", "secret") is not None
    result = await skill.execute(
        {
            "action": "add_contact",
            "name": "Bob",
            "birthday": "--12-20",
        },
        dm,
    )
    assert result.ok

    class FakeScheduling:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def create(self, **kwargs: Any) -> tuple[Any, str]:
            self.kwargs = kwargs
            task = type("Task", (), {"id": "dyn_1"})()
            return type("Stored", (), {"task": task})(), ""

    scheduling = FakeScheduling()
    dm.scheduling = scheduling
    result = await skill.execute(
        {"action": "remind_birthday", "contact": "Bob", "time": "09:30"}, dm
    )
    assert result.ok
    assert scheduling.kwargs["schedule"] == "30 9 20 12 *"

    room = "room@conference.example.com"
    member = SkillContext(
        jid=f"{room}/Alice",
        room_jid=room,
        pm_nick="Alice",
        pm_identity="occ_a",
        grants=grants,
    )
    denied = await skill.execute(
        {"action": "configure", "base_url": "https://cloud.example", "username": "room"}, member
    )
    assert not denied.ok
    owner = SkillContext(
        jid=f"{room}/Owner",
        room_jid=room,
        pm_nick="Owner",
        pm_identity="occ_owner",
        room_actions=frozenset({RoomAction.MANAGE_NEXTCLOUD}),
        grants=grants,
    )
    allowed = await skill.execute(
        {"action": "configure", "base_url": "https://cloud.example", "username": "room"}, owner
    )
    assert allowed.ok


def test_ical_parse_relative_absolute_and_no_alarm() -> None:
    ics = build_event_ical(
        uid="u1",
        summary="Test",
        start=datetime(2026, 12, 1, 17, 0, tzinfo=UTC),
        end=datetime(2026, 12, 1, 18, 0, tzinfo=UTC),
        remind_before_minutes=120,
    )
    events = parse_ical_events(ics)
    assert events[0]["reminders"] == ["2026-12-01T15:00:00+00:00"]
    plain = build_event_ical(
        uid="u2",
        summary="Plain",
        start=datetime(2026, 12, 1, 17, 0, tzinfo=UTC),
        end=datetime(2026, 12, 1, 18, 0, tzinfo=UTC),
    )
    assert parse_ical_events(plain)[0]["reminders"] == []


async def test_safe_fetcher_request_blocks_private_by_default() -> None:
    from agent.errors import SecurityError
    from agent.net.fetch import SafeFetcher

    fetcher = SafeFetcher()
    try:
        await fetcher.request("GET", "http://127.0.0.1/")
        raise AssertionError("expected SecurityError")
    except SecurityError:
        pass
    finally:
        await fetcher.aclose()
