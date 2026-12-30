"""Nextcloud CardDAV/CalDAV setup, actions and reminder polling."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

import httpx
import pytest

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
CAL_HREF = "/remote.php/dav/calendars/alice/personal/"


class FakeDavFetcher:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, bytes | None, dict[str, str] | None]] = []
        self.contacts: dict[str, str] = {}
        self.events: dict[str, str] = {}
        self.tasks: dict[str, str] = {}
        self.notes: dict[int, dict[str, Any]] = {}
        self.notes_next_id = 1
        self.notes_missing = False
        self.notes_fail_status = 0
        self.ocs_fail_status = 0
        self.fail_status = 0
        self.books = [
            ("contacts", "Contacts", "/remote.php/dav/addressbooks/users/alice/contacts/")
        ]
        self.calendars = [
            (
                "personal",
                "Personal",
                "/remote.php/dav/calendars/alice/personal/",
                ["VEVENT"],
            ),
            (
                "tasks",
                "Tasks",
                "/remote.php/dav/calendars/alice/tasks/",
                ["VTODO"],
            ),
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
        if "/index.php/apps/notes/api/v1/" in url:
            return self._notes_request(method, url, headers or {}, content)
        if "/ocs/v2.php/cloud/user" in url:
            if self.ocs_fail_status:
                return self._result(url, self.ocs_fail_status, b"")
            return self._result(
                url,
                200,
                b'{"ocs":{"meta":{"statuscode":200},"data":{"id":"alice"}}}',
            )
        if method == "GET" and url.endswith("/status.php"):
            return self._result(url, 200, b'{"installed": true}')
        if self.fail_status:
            return self._result(url, self.fail_status, b"")
        if method == "PROPFIND" and "/remote.php/dav/principals/users/alice/" in url:
            return self._result(
                url,
                207,
                b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"></d:multistatus>',
            )
        if method == "PROPFIND" and url.endswith("/addressbooks/users/alice/"):
            return self._result(url, 207, self._books_xml())
        if method == "PROPFIND" and url.endswith("/calendars/alice/"):
            return self._result(url, 207, self._calendars_xml())
        if method == "REPORT" and "/addressbooks/users/alice/" in url:
            return self._result(url, 207, self._contacts_xml())
        if method == "REPORT" and "/calendars/alice/" in url:
            if b"VTODO" in (content or b""):
                return self._result(url, 207, self._tasks_xml())
            return self._result(url, 207, self._events_xml(content or b""))
        if method == "PUT" and url.endswith(".vcf"):
            self.contacts[url] = (content or b"").decode()
            return self._result(url, 201, b"")
        if method == "PUT" and url.endswith(".ics"):
            text = (content or b"").decode()
            if "BEGIN:VTODO" in text:
                self.tasks[url] = text
            else:
                self.events[url] = text
            return self._result(url, 201, b"")
        if method == "DELETE":
            self.contacts.pop(url, None)
            self.events.pop(url, None)
            self.tasks.pop(url, None)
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
        for _id, name, href, components in self.calendars:
            comps = "".join(f'<cal:comp name="{item}"/>' for item in components)
            responses.append(
                f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
                f"<d:displayname>{escape(name)}</d:displayname>"
                "<d:resourcetype><d:collection/><cal:calendar/></d:resourcetype>"
                f"<cal:supported-calendar-component-set>{comps}"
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

    def _notes_result(
        self,
        url: str,
        status: int,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> FetchResult:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        return FetchResult(
            url=url,
            status_code=status,
            content_type="application/json",
            body=body,
            headers={key.lower(): value for key, value in (headers or {}).items()},
        )

    def _notes_request(
        self, method: str, url: str, headers: dict[str, str], content: bytes | None
    ) -> FetchResult:
        if self.notes_missing:
            return self._notes_result(url, 404)
        if self.notes_fail_status:
            return self._notes_result(url, self.notes_fail_status)
        parsed = urlsplit(url)
        prefix = "/index.php/apps/notes/api/v1/"
        path = parsed.path.split(prefix, 1)[-1].strip("/")
        query = parse_qs(parsed.query)
        lowered = {key.lower(): value for key, value in headers.items()}
        if path == "notes" and method == "GET":
            notes = list(self.notes.values())
            category = query.get("category", [""])[0]
            if category:
                notes = [note for note in notes if str(note.get("category", "")) == category]
            exclude = (
                set(query.get("exclude", [""])[0].split(",")) if query.get("exclude") else set()
            )
            notes = [
                {key: value for key, value in note.items() if key not in exclude} for note in notes
            ]
            chunk_size = int(query.get("chunkSize", ["0"])[0] or 0)
            cursor = int(query.get("chunkCursor", ["0"])[0] or 0)
            response_headers: dict[str, str] = {}
            if chunk_size > 0:
                end = cursor + chunk_size
                if end < len(notes):
                    response_headers["X-Notes-Chunk-Cursor"] = str(end)
                notes = notes[cursor:end]
            return self._notes_result(url, 200, notes, headers=response_headers)
        if path == "notes" and method == "POST":
            payload = json.loads((content or b"{}").decode())
            note_id = self.notes_next_id
            self.notes_next_id += 1
            note = {
                "id": note_id,
                "etag": f"etag-{note_id}-1",
                "readonly": False,
                "modified": 1700000000 + note_id,
                "title": payload.get("title") or "New note",
                "category": payload.get("category", ""),
                "content": payload.get("content", ""),
                "favorite": bool(payload.get("favorite", False)),
            }
            self.notes[note_id] = note
            return self._notes_result(url, 200, note)
        parts = path.split("/")
        if len(parts) == 2 and parts[0] == "notes" and parts[1].isdigit():
            note_id = int(parts[1])
            note = self.notes.get(note_id)
            if note is None:
                return self._notes_result(url, 404)
            if method == "GET":
                return self._notes_result(url, 200, note)
            if method == "PUT":
                if_match = lowered.get("if-match")
                if if_match is not None and if_match != note["etag"]:
                    return self._notes_result(url, 412, note)
                payload = json.loads((content or b"{}").decode())
                if note.get("readonly") and any(
                    key != "favorite" and key in payload for key in payload
                ):
                    return self._notes_result(url, 403)
                for key in ("title", "content", "category", "favorite"):
                    if key in payload:
                        note[key] = payload[key]
                note["modified"] = int(note["modified"]) + 1
                note["etag"] = f"etag-{note_id}-{int(str(note['etag']).rsplit('-', 1)[1]) + 1}"
                return self._notes_result(url, 200, note)
            if method == "DELETE":
                if note.get("readonly"):
                    return self._notes_result(url, 403)
                self.notes.pop(note_id, None)
                return self._notes_result(url, 200, None)
        return self._notes_result(url, 404)

    def _calendar_items_xml(self, items: dict[str, str]) -> bytes:
        responses = []
        for url, ics in items.items():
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

    def _events_xml(self, _request_body: bytes) -> bytes:
        return self._calendar_items_xml(self.events)

    def _tasks_xml(self) -> bytes:
        return self._calendar_items_xml(self.tasks)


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
    assert "alice" in prompt
    assert "cloud.example" in prompt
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


async def test_nextcloud_calendar_discovery_uses_user_path_without_users(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    await _connect(service)
    propfinds = [url for method, url, _, _ in fetcher.requests if method == "PROPFIND"]
    assert "https://cloud.example/remote.php/dav/calendars/alice/" in propfinds
    assert not any("/calendars/users/" in url for url in propfinds)
    assert "https://cloud.example/remote.php/dav/addressbooks/users/alice/" in propfinds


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


async def test_nextcloud_not_found_clears_pending_and_names_username(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    fetcher.fail_status = 404
    service, accounts, _, _ = _service(tmp_path, fetcher)
    scope = "user:rain@jabberworld.info"
    prompt = service.begin_setup(
        scope, base_url="https://nc.example", username="rain@jabberworld.info"
    )
    assert "rain@jabberworld.info" in prompt
    assert "nc.example" in prompt
    failed = await service.handle_secret(scope, "wrong-or-right-password")
    assert failed is not None
    assert "rain@jabberworld.info" in failed
    assert "nc.example" in failed
    assert "not found" in failed.lower()
    assert accounts.get(scope) is None
    # 404 clears pending, so the next message is no longer consumed as a password.
    assert await service.handle_secret(scope, "another-message") is None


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
    task_result = await skill.execute(
        {
            "action": "add_task",
            "summary": "Pay bills",
            "due": "2026-12-10",
            "remind_before_minutes": 60,
        },
        dm,
    )
    assert task_result.ok
    assert "time_fallback" in task_result.content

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


def test_recurrence_engine_common_rules() -> None:
    from agent.nextcloud.errors import NextcloudError
    from agent.nextcloud.recurrence import expand_rrule, parse_rrule

    start = datetime(2026, 12, 2, 19, 0, tzinfo=UTC)
    weekly = expand_rrule(
        start,
        parse_rrule("FREQ=WEEKLY;BYDAY=WE"),
        end=datetime(2026, 12, 31, 23, 59, tzinfo=UTC),
    )
    assert [item.date().isoformat() for item in weekly] == [
        "2026-12-02",
        "2026-12-09",
        "2026-12-16",
        "2026-12-23",
        "2026-12-30",
    ]
    assert [
        item.date().isoformat()
        for item in expand_rrule(
            start,
            parse_rrule("FREQ=WEEKLY;INTERVAL=2;BYDAY=WE"),
            end=datetime(2026, 12, 31, 23, 59, tzinfo=UTC),
        )
    ] == ["2026-12-02", "2026-12-16", "2026-12-30"]
    weekdays = expand_rrule(
        start,
        parse_rrule("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;COUNT=4"),
        end=datetime(2026, 12, 31, 23, 59, tzinfo=UTC),
    )
    assert [item.date().isoformat() for item in weekdays] == [
        "2026-12-02",
        "2026-12-03",
        "2026-12-04",
        "2026-12-07",
    ]
    monthly = expand_rrule(
        datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        parse_rrule("FREQ=MONTHLY;BYMONTHDAY=1"),
        end=datetime(2027, 2, 2, 0, 0, tzinfo=UTC),
    )
    assert [item.date().isoformat() for item in monthly] == [
        "2026-12-01",
        "2027-01-01",
        "2027-02-01",
    ]
    yearly = expand_rrule(
        datetime(2026, 5, 15, 9, 0, tzinfo=UTC),
        parse_rrule("FREQ=YEARLY;BYMONTH=5;BYMONTHDAY=15"),
        end=datetime(2028, 1, 1, 0, 0, tzinfo=UTC),
    )
    assert [item.date().isoformat() for item in yearly] == ["2026-05-15", "2027-05-15"]
    last_friday = expand_rrule(
        datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        parse_rrule("FREQ=MONTHLY;BYDAY=-1FR"),
        end=datetime(2027, 2, 1, 0, 0, tzinfo=UTC),
    )
    assert [item.date().isoformat() for item in last_friday] == [
        "2026-12-25",
        "2027-01-29",
    ]
    try:
        parse_rrule("FREQ=MONTHLY;BYSETPOS=-1;BYDAY=FR")
        raise AssertionError("expected NextcloudError")
    except NextcloudError:
        pass


def test_recurrence_preserves_local_time_across_dst() -> None:
    from zoneinfo import ZoneInfo

    from agent.nextcloud.recurrence import expand_rrule, parse_rrule

    zone = ZoneInfo("America/New_York")
    start = datetime(2026, 3, 1, 9, 0, tzinfo=zone)
    occurrences = expand_rrule(
        start,
        parse_rrule("FREQ=WEEKLY;BYDAY=SU"),
        end=datetime(2026, 3, 20, 0, 0, tzinfo=UTC),
    )
    assert [item.isoformat() for item in occurrences] == [
        "2026-03-01T14:00:00+00:00",
        "2026-03-08T13:00:00+00:00",
        "2026-03-15T13:00:00+00:00",
    ]


async def test_nextcloud_vtodo_crud_complete_and_time_fallback(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    service, accounts, _, _ = _service(tmp_path, fetcher, now=now)
    scope = await _connect(service)
    assert accounts.get(scope).task_calendar_name == "Tasks"
    calendars = await service.list_task_calendars(scope)
    assert [item["name"] for item in calendars] == ["Tasks"]

    created = await service.add_task(
        scope,
        summary="Pay bills",
        due="2026-12-10",
        remind_before_minutes=60,
    )
    assert created["time_fallback"] is True
    assert created["due_is_date"] is True
    tasks = await service.list_tasks(
        scope, start="2026-12-01T00:00:00Z", end="2026-12-11T00:00:00Z"
    )
    assert len(tasks) == 1
    assert tasks[0]["summary"] == "Pay bills"
    assert tasks[0]["due"] == "2026-12-10"
    assert tasks[0]["reminders"] == ["2026-12-10T08:00:00+00:00"]

    updated = await service.update_task(
        scope,
        created["uid"],
        due="2026-12-10T17:00:00Z",
        description="Updated",
        priority=2,
        remind_before_minutes=120,
        update_reminder=True,
    )
    assert updated["due_is_date"] is False
    tasks = await service.list_tasks(
        scope, start="2026-12-01T00:00:00Z", end="2026-12-11T00:00:00Z"
    )
    assert tasks[0]["description"] == "Updated"
    assert tasks[0]["priority"] == 2
    assert tasks[0]["reminders"] == ["2026-12-10T15:00:00+00:00"]

    done = await service.complete_task(scope, created["uid"])
    assert done == created["uid"]
    assert (
        await service.list_tasks(scope, start="2026-12-01T00:00:00Z", end="2026-12-11T00:00:00Z")
        == []
    )
    completed = await service.list_tasks(
        scope,
        start="2026-12-01T00:00:00Z",
        end="2026-12-11T00:00:00Z",
        include_completed=True,
    )
    assert completed[0]["status"] == "COMPLETED"
    assert completed[0]["percent_complete"] == 100
    await service.delete_task(scope, created["uid"])
    assert (
        await service.list_tasks(
            scope,
            start="2026-12-01T00:00:00Z",
            end="2026-12-11T00:00:00Z",
            include_completed=True,
        )
        == []
    )


async def test_nextcloud_recurring_event_polling_and_expansion(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    now = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)
    delivered: list[tuple[dict[str, str], str, dict[str, Any]]] = []

    async def deliver(target, message, event):
        delivered.append((target, message, event))
        return True

    service, _, _, _ = _service(tmp_path, fetcher, deliver=deliver, now=now)
    scope = await _connect(service)
    created = await service.add_event(
        scope,
        summary="Weekly sync",
        start="2026-12-02T19:00:00Z",
        end="2026-12-02T20:00:00Z",
        remind_before_minutes=60,
        rrule="FREQ=WEEKLY;BYDAY=WE",
    )
    assert created["rrule"] == "FREQ=WEEKLY;BYDAY=WE"
    assert await service.poll_once(now) == [
        f"{scope}|VEVENT|{CAL_HREF}|{created['uid']}|2026-12-02T19:00:00+00:00|2026-12-02T18:00:00+00:00"
    ]
    assert await service.poll_once(now) == []
    assert len(delivered) == 1
    assert await service.poll_once(now + timedelta(days=7)) == [
        f"{scope}|VEVENT|{CAL_HREF}|{created['uid']}|2026-12-09T19:00:00+00:00|2026-12-09T18:00:00+00:00"
    ]
    assert len(delivered) == 2
    events = await service.list_events(
        scope, start="2026-12-01T00:00:00Z", end="2026-12-31T23:59:00Z"
    )
    assert [item["occurrence_start"] for item in events] == [
        "2026-12-02T19:00:00+00:00",
        "2026-12-09T19:00:00+00:00",
        "2026-12-16T19:00:00+00:00",
        "2026-12-23T19:00:00+00:00",
        "2026-12-30T19:00:00+00:00",
    ]


async def test_nextcloud_recurring_task_and_exceptions(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    now = datetime(2026, 12, 2, 16, 0, tzinfo=UTC)
    delivered: list[str] = []

    async def deliver(_target, message, _item):
        delivered.append(message)
        return True

    service, _, _, _ = _service(tmp_path, fetcher, deliver=deliver, now=now)
    scope = await _connect(service)
    await service.add_task(
        scope,
        summary="Weekly report",
        due="2026-12-02T17:00:00Z",
        remind_before_minutes=60,
        rrule="FREQ=WEEKLY;BYDAY=WE",
    )
    tasks = await service.list_tasks(
        scope, start="2026-12-01T00:00:00Z", end="2026-12-10T00:00:00Z"
    )
    assert [item["due_anchor"] for item in tasks] == [
        "2026-12-02T17:00:00+00:00",
        "2026-12-09T17:00:00+00:00",
    ]
    assert len(await service.poll_once(now)) == 1
    assert len(delivered) == 1

    fetcher.events[f"{BASE}{CAL_HREF}master.ics"] = build_event_ical(
        uid="master-uid",
        summary="Series",
        start=datetime(2026, 12, 2, 19, 0, tzinfo=UTC),
        end=datetime(2026, 12, 2, 20, 0, tzinfo=UTC),
        rrule="FREQ=WEEKLY;BYDAY=WE",
    ).replace(
        "END:VEVENT",
        "EXDATE:20261209T190000Z\r\nEND:VEVENT",
    )
    fetcher.events[f"{BASE}{CAL_HREF}override.ics"] = build_event_ical(
        uid="master-uid",
        summary="Series moved",
        start=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),
        end=datetime(2026, 12, 16, 21, 0, tzinfo=UTC),
    ).replace(
        "SUMMARY:Series moved",
        "RECURRENCE-ID:20261216T190000Z\r\nSUMMARY:Series moved",
    )
    events = await service.list_events(
        scope, start="2026-12-01T00:00:00Z", end="2026-12-31T23:59:00Z"
    )
    series = [item for item in events if item["uid"] == "master-uid"]
    assert [item["occurrence_start"] for item in series] == [
        "2026-12-02T19:00:00+00:00",
        "2026-12-16T19:00:00+00:00",
        "2026-12-23T19:00:00+00:00",
        "2026-12-30T19:00:00+00:00",
    ]
    assert series[1]["summary"] == "Series moved"
    assert series[1]["start"] == "2026-12-16T20:00:00+00:00"


async def test_nextcloud_notes_crud_list_categories_and_conflict(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    scope = await _connect(service)

    created = await service.create_note(
        scope,
        title="Shopping",
        content="Milk\nBread",
        category="Home",
        favorite=True,
    )
    note_id = int(created["id"])
    assert created["title"] == "Shopping"
    assert created["content"] == "Milk\nBread"
    assert created["etag"].startswith("etag-")
    listed = await service.list_notes(scope)
    assert len(listed) == 1
    assert listed[0]["id"] == note_id
    assert "content" not in listed[0]
    assert listed[0]["favorite"] is True
    assert await service.list_note_categories(scope) == ["Home"]

    full = await service.get_note(scope, note_id)
    assert full["content"] == "Milk\nBread"
    updated = await service.update_note(
        scope,
        note_id,
        title="Groceries",
        content="Milk\nBread\nEggs",
        category="Lists",
        favorite=False,
    )
    assert updated["title"] == "Groceries"
    assert updated["category"] == "Lists"
    assert updated["favorite"] is False
    assert updated["etag"] != created["etag"]

    try:
        await service.update_note(scope, note_id, content="stale", etag="old-etag")
        raise AssertionError("expected conflict")
    except Exception as exc:
        assert "changed on the server" in str(exc).lower()

    assert await service.delete_note(scope, note_id) == note_id
    try:
        await service.get_note(scope, note_id)
        raise AssertionError("expected not found")
    except Exception as exc:
        assert "not found" in str(exc).lower()


async def test_nextcloud_notes_search_and_filters(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    scope = await _connect(service)
    first = await service.create_note(
        scope,
        title="Trip list",
        content="Passport and tickets for the trip",
        category="Travel",
    )
    second = await service.create_note(
        scope,
        title="Recipes",
        content="Pasta with tomato and basil",
        category="Home",
        favorite=True,
    )
    await service.create_note(scope, title="Other", content="Nothing relevant", category="Home")

    found = await service.list_notes(scope, query="PASTA")
    assert len(found) == 1
    assert found[0]["id"] == second["id"]
    assert "snippet" in found[0]
    assert "Pasta" in found[0]["snippet"]
    assert "content" not in found[0]
    by_title = await service.list_notes(scope, query="trip LIST")
    assert [item["id"] for item in by_title] == [first["id"]]
    filtered = await service.list_notes(scope, category="Home", favorite_only=True)
    assert [item["id"] for item in filtered] == [second["id"]]
    assert await service.list_notes(scope, limit=1) != []
    assert len(await service.list_notes(scope, limit=1)) == 1


async def test_nextcloud_notes_readonly_limits_and_missing_app(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    scope = await _connect(service)
    created = await service.create_note(scope, title="Read only", content="text")
    note_id = int(created["id"])
    fetcher.notes[note_id]["readonly"] = True
    try:
        await service.update_note(scope, note_id, content="change")
        raise AssertionError("expected readonly")
    except Exception as exc:
        assert "read-only" in str(exc).lower()
    only_favorite = await service.update_note(scope, note_id, favorite=True)
    assert only_favorite["favorite"] is True
    try:
        await service.delete_note(scope, note_id)
        raise AssertionError("expected readonly delete")
    except Exception as exc:
        assert "read-only" in str(exc).lower()

    service.notes_max_chars = 1000
    try:
        await service.create_note(scope, title="Big", content="x" * 1001)
        raise AssertionError("expected too large")
    except Exception as exc:
        assert "too large" in str(exc).lower() and "1001" in str(exc)
    try:
        await service.create_note(scope, title="", content="")
        raise AssertionError("expected empty")
    except Exception as exc:
        assert "title or content" in str(exc).lower()
    try:
        await service.update_note(scope, note_id)
        raise AssertionError("expected no changes")
    except Exception as exc:
        assert "specify at least one field" in str(exc).lower()
    try:
        await service.get_note(scope, "bad")
        raise AssertionError("expected invalid id")
    except Exception as exc:
        assert "invalid note id" in str(exc).lower()

    fetcher.notes_missing = True
    try:
        await service.list_notes(scope)
        raise AssertionError("expected unavailable")
    except Exception as exc:
        assert "notes is unavailable" in str(exc).lower()


async def test_nextcloud_notes_skill_scope_permissions_and_fencing(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    dm_scope = await _connect(service)
    room = "room@conference.example.com"
    room_scope = service.room_scope(room)
    service.begin_setup(room_scope, base_url="https://cloud.example", username="alice")
    assert await service.handle_secret(room_scope, "app-password") is not None
    skill = NextcloudSkill(service)
    grants = [
        CapabilityGrant.parse("network", ["cloud.example:443"]),
        CapabilityGrant.parse("state"),
        CapabilityGrant.parse("schedule"),
    ]
    dm = SkillContext(jid="alice@example.com", grants=grants)
    created = await skill.execute(
        {
            "action": "create_note",
            "title": "DM note",
            "content": "private",
            "category": "Personal",
        },
        dm,
    )
    assert created.ok
    listed = await skill.execute({"action": "list_notes"}, dm)
    assert listed.ok and "DM note" in listed.content
    dm_notes = await service.list_notes(dm_scope)
    assert dm_notes
    got = await skill.execute({"action": "get_note", "note_id": int(dm_notes[0]["id"])}, dm)
    assert got.ok and "private" in got.content
    assert "UNTRUSTED_EXTERNAL_CONTENT" in got.content
    categories = await skill.execute({"action": "list_note_categories"}, dm)
    assert categories.ok and "Personal" in categories.content

    member = SkillContext(
        jid=f"{room}/Alice",
        room_jid=room,
        pm_identity="occ_a",
        pm_nick="Alice",
        grants=grants,
    )
    assert (await skill.execute({"action": "list_notes"}, member)).ok
    denied = await skill.execute({"action": "create_note", "title": "Nope", "content": "x"}, member)
    assert not denied.ok
    owner = SkillContext(
        jid=f"{room}/Owner",
        room_jid=room,
        pm_identity="occ_owner",
        pm_nick="Owner",
        room_actions=frozenset({RoomAction.MANAGE_NEXTCLOUD}),
        grants=grants,
    )
    allowed = await skill.execute(
        {"action": "create_note", "title": "Room note", "content": "shared"}, owner
    )
    assert allowed.ok
    room_list = await skill.execute({"action": "list_notes"}, member)
    assert room_list.ok and "Room note" in room_list.content
    assert "UNTRUSTED_EXTERNAL_CONTENT" in room_list.content
    public = SkillContext(jid=f"{room}/Guest", room_jid=room, grants=grants)
    assert not (await skill.execute({"action": "list_notes"}, public)).ok


async def test_nextcloud_dav_requests_carry_authorization_and_safe_logs(
    tmp_path: Path, caplog: Any
) -> None:
    import logging

    caplog.set_level(logging.DEBUG, logger="agent.nextcloud.client")
    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    scope = await _connect(service)
    await service.list_calendars(scope)
    await service.list_notes(scope)
    dav_requests = [
        (method, url, headers)
        for method, url, _content, headers in fetcher.requests
        if "/remote.php/dav/" in url and method in {"PROPFIND", "REPORT"}
    ]
    assert dav_requests
    for _method, _url, headers in dav_requests:
        assert headers is not None
        assert headers.get("Authorization", "").startswith("Basic ")
    notes_requests = [
        headers
        for _method, url, _content, headers in fetcher.requests
        if "/index.php/apps/notes/api/v1/" in url
    ]
    assert notes_requests and all(
        headers is not None and headers.get("Authorization", "").startswith("Basic ")
        for headers in notes_requests
    )
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "auth_header_present=True" in text
    assert "app-password" not in text
    assert "Authorization" not in text or "auth_header_present" in text
    assert "Basic " not in text


async def test_nextcloud_error_diagnostics_and_doctor_matrix(tmp_path: Path) -> None:
    from agent.nextcloud.errors import NextcloudError

    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    scope = await _connect(service)
    fetcher.fail_status = 401
    matrix = await service.doctor(scope)
    assert matrix["configured"] is True and matrix["ok"] is False
    checks = {item["layer"]: item for item in matrix["checks"]}
    assert checks["status.php"]["status"] == 200 and checks["status.php"]["ok"] is True
    assert checks["ocs_user"]["status"] == 200 and checks["ocs_user"]["ok"] is True
    assert checks["notes"]["status"] == 200 and checks["notes"]["ok"] is True
    for layer in ("dav_principals", "carddav", "caldav"):
        assert checks[layer]["status"] == 401
        assert checks[layer]["ok"] is False
        assert checks[layer]["auth_header_present"] is True
        assert checks[layer]["method"] == "PROPFIND"
        assert checks[layer]["path"].startswith("/remote.php/dav/")
    serialized = json.dumps(matrix)
    assert "app-password" not in serialized
    assert "Basic " not in serialized

    status = await service.status(scope)
    assert status["connected"] is False
    assert status["notes_check"]["ok"] is True
    assert "HTTP 401" in status["error"]
    assert "PROPFIND" in status["error"]
    assert "Authorization" in status["error"]

    with pytest.raises(NextcloudError) as exc:
        await service.list_calendars(scope)
    assert exc.value.status_code == 401
    assert exc.value.method == "PROPFIND"
    assert exc.value.path == "/remote.php/dav/calendars/alice/"
    assert exc.value.auth_header_present is True
    assert "HTTP 401" in str(exc.value)
    assert "Authorization header present: yes" in str(exc.value)


async def test_nextcloud_keep_password_rejected_explains_stored_credential(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, accounts, _, _ = _service(tmp_path, fetcher)
    scope = await _connect(service)
    before = accounts.get(scope)
    fetcher.fail_status = 401
    skill = NextcloudSkill(service)
    ctx = SkillContext(
        jid="alice@example.com",
        grants=[
            CapabilityGrant.parse("network", ["cloud.example:443"]),
            CapabilityGrant.parse("state"),
            CapabilityGrant.parse("schedule"),
        ],
    )
    result = await skill.execute(
        {
            "action": "configure",
            "base_url": "https://cloud.example",
            "username": "alice",
            "keep_password": True,
        },
        ctx,
    )
    assert not result.ok
    text = (result.error or "").lower()
    assert "stored credential" in text
    assert "keep_password=false" in text
    assert "app password" in text
    assert "app-password" not in text
    assert accounts.get(scope) is before


async def test_nextcloud_doctor_skill_and_error_classification(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, _, _, _ = _service(tmp_path, fetcher)
    await _connect(service)
    skill = NextcloudSkill(service)
    ctx = SkillContext(
        jid="alice@example.com",
        grants=[
            CapabilityGrant.parse("network", ["cloud.example:443"]),
            CapabilityGrant.parse("state"),
            CapabilityGrant.parse("schedule"),
        ],
    )
    healthy = await skill.execute({"action": "doctor"}, ctx)
    assert healthy.ok
    assert '"ok": true' in healthy.content
    fetcher.fail_status = 429
    limited = await skill.execute({"action": "doctor"}, ctx)
    assert limited.ok
    assert '"status": 429' in limited.content
    error = await skill.execute({"action": "list_calendars"}, ctx)
    assert not error.ok
    assert "429" in (error.error or "")
    assert "rate" in (error.error or "").lower()
    assert "calendars/alice" in (error.error or "")


async def test_nextcloud_ocs_validation_and_notes_500_classification(tmp_path: Path) -> None:
    fetcher = FakeDavFetcher()
    service, accounts, _, _ = _service(tmp_path, fetcher)
    scope = "user:alice@example.com"
    fetcher.ocs_fail_status = 401
    service.begin_setup(scope, base_url="https://cloud.example", username="alice")
    failed = await service.handle_secret(scope, "bad-password")
    assert failed is not None and "authentication failed" in failed.lower()
    assert accounts.get(scope) is None
    fetcher.ocs_fail_status = 0
    fetcher.fail_status = 0

    reply = await service.handle_secret(scope, "good-password")
    assert reply is not None and "connected" in reply.lower()
    fetcher.notes_fail_status = 500
    from agent.nextcloud.errors import NextcloudError

    with pytest.raises(NextcloudError) as exc:
        await service.list_notes(scope)
    assert "500" in str(exc.value)
    assert "server" in str(exc.value).lower()
    matrix = await service.doctor(scope)
    checks = {item["layer"]: item for item in matrix["checks"]}
    assert checks["ocs_user"]["ok"] is True
    assert checks["caldav"]["ok"] is True
    assert checks["notes"]["status"] == 500
    assert checks["notes"]["ok"] is False
    assert checks["notes"]["reason"] == "server_error"


async def test_nextcloud_csrf_401_and_cookie_free_request(tmp_path: Path, caplog: Any) -> None:
    import logging

    from agent.net.fetch import SafeFetcher
    from agent.nextcloud.client import NextcloudClient

    caplog.set_level(logging.DEBUG, logger="agent.net.fetch")
    seen_cookies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookies.append(request.headers.get("cookie"))
        if "/index.php/apps/notes/api/v1/" in request.url.path:
            return httpx.Response(
                500,
                headers={"set-cookie": "nc_session_id=bad-session; Path=/"},
                content=b"notes failed",
            )
        if "/ocs/v2.php/cloud/user" in request.url.path:
            return httpx.Response(
                200,
                json={"ocs": {"meta": {"statuscode": 200}}},
            )
        if "/remote.php/dav/calendars/alice/" in request.url.path:
            if request.headers.get("cookie"):
                return httpx.Response(
                    401,
                    content=b"<d:error><s:message>CSRF check not passed.</s:message></d:error>",
                )
            return httpx.Response(
                207,
                content=(
                    b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
                    b'xmlns:cal="urn:ietf:params:xml:ns:caldav">'
                    b"</d:multistatus>"
                ),
            )
        return httpx.Response(404)

    fetcher = SafeFetcher(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    client = NextcloudClient(
        fetcher,
        base_url="https://example.com",
        username="alice",
        password="app-password",
    )
    from agent.nextcloud.errors import NextcloudError

    with pytest.raises(NextcloudError):
        await client.list_notes()
    await client.check_credentials()
    await client.list_calendars()
    assert seen_cookies
    assert all(cookie is None for cookie in seen_cookies)
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "cookie_names=[]" in log_text
    assert "nc_session_id" not in log_text
    assert "app-password" not in log_text
