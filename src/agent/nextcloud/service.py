"""Nextcloud account management, CardDAV contacts and CalDAV events."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any

from agent.i18n import get_translator
from agent.nextcloud.client import (
    DavFetcher,
    NextcloudClient,
    birthday_text,
    build_task_ical,
    compute_reminder_times,
    normalize_base_url,
    parse_birthday,
)
from agent.nextcloud.errors import NextcloudError
from agent.nextcloud.recurrence import expand_rrule, parse_rrule, zone_from_name
from agent.nextcloud.store import (
    NextcloudAccount,
    NextcloudAccountStore,
    NextcloudStateStore,
    room_account_scope,
    user_account_scope,
)
from agent.security.authorization import bare_jid
from agent.security.credentials import Redactor

log = logging.getLogger(__name__)

ReminderDelivery = Callable[[dict[str, str], str, dict[str, Any]], Awaitable[bool]]


@dataclass
class _PendingSetup:
    base_url: str
    username: str
    expires_at: datetime


class NextcloudService:
    def __init__(
        self,
        account_store: NextcloudAccountStore,
        state_store: NextcloudStateStore,
        fetcher: DavFetcher,
        redactor: Redactor,
        config: dict[str, Any] | None = None,
        *,
        deliver: ReminderDelivery | None = None,
        clock: Callable[[], datetime] | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        self.accounts = account_store
        self.state = state_store
        self.fetcher = fetcher
        self.redactor = redactor
        self.config = config or {}
        self.deliver = deliver
        self.clock = clock or (lambda: datetime.now(UTC))
        self.timezone = timezone or UTC
        self._clients: dict[str, NextcloudClient] = {}
        self._pending: dict[str, _PendingSetup] = {}
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        self.poll_interval = max(15, int(self.config.get("poll_interval", 60) or 60))
        self.lookahead_days = max(1, int(self.config.get("lookahead_days", 7) or 7))
        self.reminder_grace_seconds = max(
            60, int(self.config.get("reminder_grace_seconds", 3600) or 3600)
        )
        self.notes_max_chars = max(
            1000, min(1_000_000, int(self.config.get("max_note_chars", 200000) or 200000))
        )
        self.notes_search_max = max(
            10, min(2000, int(self.config.get("search_max_notes", 500) or 500))
        )

    # -- setup / status -------------------------------------------------

    def begin_setup(self, scope: str, *, base_url: str, username: str) -> str:
        tr = get_translator()
        base = normalize_base_url(base_url)
        user = username.strip()
        if not user:
            raise NextcloudError("Nextcloud username is required.")
        self._pending[scope] = _PendingSetup(
            base_url=base,
            username=user,
            expires_at=self.clock() + timedelta(minutes=10),
        )
        log.info("Nextcloud setup started for %s at %s as %s", scope, base, user)
        return str(
            tr.t(
                "nextcloud.setup.password_prompt",
                username=user,
                url=base,
            )
        )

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
            return str(tr.t("nextcloud.setup.cancel"))
        if stripped.startswith("/"):
            return None
        if pending.expires_at <= self.clock():
            self._pending.pop(scope, None)
            return str(tr.t("nextcloud.setup.expired"))
        password = text.strip()
        if not password:
            return str(tr.t("nextcloud.setup.password_repeat"))
        try:
            await self._save_and_test(
                scope,
                base_url=pending.base_url,
                username=pending.username,
                password=password,
            )
        except NextcloudError as exc:
            log.warning(
                "Nextcloud setup failed for %s at %s as %s: %s",
                scope,
                pending.base_url,
                pending.username,
                exc,
            )
            if exc.status_code == 404:
                self._pending.pop(scope, None)
                return str(
                    tr.t(
                        "nextcloud.setup.not_found",
                        username=pending.username,
                        url=pending.base_url,
                        error=self.format_error(exc),
                    )
                )
            if exc.status_code == 401:
                return str(
                    tr.t(
                        "nextcloud.setup.auth_failed",
                        username=pending.username,
                        url=pending.base_url,
                        error=self.format_error(exc),
                    )
                )
            return str(
                tr.t(
                    "nextcloud.setup.failed",
                    username=pending.username,
                    url=pending.base_url,
                    error=self.format_error(exc),
                )
            )
        except Exception as exc:  # noqa: BLE001 - setup must not crash the handler
            log.warning("Nextcloud setup failed for %s as %s: %s", scope, pending.username, exc)
            return str(
                tr.t(
                    "nextcloud.setup.failed",
                    username=pending.username,
                    url=pending.base_url,
                    error="could not save connection",
                )
            )
        self._pending.pop(scope, None)
        return str(
            tr.t(
                "nextcloud.setup.connected",
                username=pending.username,
                url=pending.base_url,
            )
        )

    async def update_nonsecret(self, scope: str, *, base_url: str, username: str) -> str:
        tr = get_translator()
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        base = normalize_base_url(base_url)
        user = username.strip()
        if not user:
            raise NextcloudError("Nextcloud username is required.")
        try:
            await self._save_and_test(
                scope,
                base_url=base,
                username=user,
                password=account.password,
                created_at=account.created_at,
            )
        except NextcloudError as exc:
            if exc.status_code == 401:
                raise NextcloudError(
                    str(
                        tr.t(
                            "nextcloud.setup.stored_credential_rejected",
                            username=user,
                            url=base,
                        )
                    ),
                    status_code=exc.status_code,
                    method=exc.method,
                    path=exc.path,
                    auth_header_present=exc.auth_header_present,
                    reason=exc.reason,
                    http_diagnostic=False,
                ) from exc
            raise
        return str(tr.t("nextcloud.updated", username=user, url=base))

    def format_error(self, exc: NextcloudError) -> str:
        """Format a Nextcloud failure with safe HTTP diagnostics."""
        tr = get_translator()
        if not exc.status_code or not exc.http_diagnostic:
            return str(exc)
        auth = tr.t(
            "nextcloud.http.auth_yes" if exc.auth_header_present else "nextcloud.http.auth_no"
        )
        detail = str(
            tr.t(
                "nextcloud.http.error",
                method=exc.method or "?",
                path=exc.path or "?",
                status=exc.status_code,
                auth=auth,
            )
        )
        if exc.reason == "csrf_rejected":
            detail += " " + str(tr.t("nextcloud.http.csrf"))
        elif exc.status_code == 401:
            detail += " " + str(tr.t("nextcloud.http.401"))
        elif exc.status_code in {404, 405}:
            detail += " " + str(tr.t("nextcloud.http.path"))
        elif exc.status_code == 429:
            detail += " " + str(tr.t("nextcloud.http.rate"))
        return detail

    async def provision_secret(
        self,
        scope: str,
        *,
        base_url: str,
        username: str,
        password: str,
    ) -> tuple[bool, str]:
        """Programmatic setup/rotation used by the CLI stdin/file command."""
        before = self.accounts.get(scope)
        self.begin_setup(scope, base_url=base_url, username=username)
        reply = await self.handle_secret(scope, password)
        after = self.accounts.get(scope)
        return after is not None and after is not before, str(reply or "")

    async def _save_and_test(
        self,
        scope: str,
        *,
        base_url: str,
        username: str,
        password: str,
        created_at: str = "",
    ) -> None:
        client = NextcloudClient(
            self.fetcher,
            base_url=base_url,
            username=username,
            password=password,
        )
        await client.check_credentials()
        books = await client.list_addressbooks()
        if not books:
            raise NextcloudError("No CardDAV address book found for this account.")
        all_calendars = await client.list_calendars()
        event_calendars = _calendars_for(all_calendars, "VEVENT")
        if not event_calendars:
            raise NextcloudError("No CalDAV calendar with events found for this account.")
        task_calendars = _calendars_for(all_calendars, "VTODO")
        now = self.clock().isoformat()
        account = NextcloudAccount(
            scope=scope,
            base_url=base_url,
            username=username,
            password=password,
            addressbook_href=books[0]["href"],
            addressbook_name=books[0]["name"],
            calendar_href=event_calendars[0]["href"],
            calendar_name=event_calendars[0]["name"],
            task_calendar_href=task_calendars[0]["href"] if task_calendars else "",
            task_calendar_name=task_calendars[0]["name"] if task_calendars else "",
            created_at=created_at or now,
            updated_at=now,
        )
        self.accounts.set(account)
        self._clients[scope] = client

    def remove_account(self, scope: str) -> bool:
        self._pending.pop(scope, None)
        self._clients.pop(scope, None)
        removed = self.accounts.remove(scope)
        prefix = f"{scope}|"
        for key in list(self.state.targets):
            if key.startswith(prefix):
                self.state.targets.pop(key, None)
        for key in list(self.state.notified):
            if key.startswith(prefix):
                self.state.notified.pop(key, None)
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
            "addressbook": account.addressbook_name,
            "calendar": account.calendar_name,
            "task_calendar": account.task_calendar_name,
        }
        try:
            client = self._client(scope)
            books = await client.list_addressbooks()
            calendars = await client.list_calendars()
            result["connected"] = True
            result["addressbooks"] = [book["name"] for book in books]
            result["calendars"] = [item["name"] for item in _calendars_for(calendars, "VEVENT")]
            result["task_calendars"] = [item["name"] for item in _calendars_for(calendars, "VTODO")]
        except NextcloudError as exc:
            result["error"] = self.format_error(exc)
            if exc.status_code:
                result["status_code"] = exc.status_code
                result["method"] = exc.method
                result["path"] = exc.path
                result["auth_header_present"] = exc.auth_header_present
            result["hint"] = str(get_translator().t("nextcloud.status.run_doctor"))
            try:
                result["notes_check"] = await self._client(scope).probe_notes()
            except Exception:  # noqa: BLE001 - status must stay available
                log.debug("Could not probe Notes during status", exc_info=True)
        return result

    async def doctor(self, scope: str) -> dict[str, Any]:
        """Run independent endpoint checks and return a diagnostic matrix."""
        account = self.accounts.get(scope)
        if account is None:
            return {"configured": False, "ok": False, "checks": []}
        client = self._client(scope)
        checks = await client.doctor_checks()
        return {
            "configured": True,
            "ok": all(bool(item.get("ok")) for item in checks),
            "base_url": account.base_url,
            "username": account.username,
            "checks": checks,
        }

    def _client(self, scope: str) -> NextcloudClient:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        client = self._clients.get(scope)
        if client is None:
            client = NextcloudClient(
                self.fetcher,
                base_url=account.base_url,
                username=account.username,
                password=account.password,
            )
            self._clients[scope] = client
        return client

    def account_for(self, scope: str) -> NextcloudAccount | None:
        return self.accounts.get(scope)

    @staticmethod
    def user_scope(jid: str) -> str:
        return user_account_scope(jid)

    @staticmethod
    def room_scope(room_jid: str) -> str:
        return room_account_scope(room_jid)

    # -- address books and contacts ------------------------------------

    async def list_addressbooks(self, scope: str) -> list[dict[str, str]]:
        return await self._client(scope).list_addressbooks()

    async def set_addressbook(self, scope: str, selector: str) -> dict[str, str]:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        books = await self._client(scope).list_addressbooks()
        book = self._pick(books, selector, "address book")
        updated = replace(
            account,
            addressbook_href=book["href"],
            addressbook_name=book["name"],
            updated_at=self.clock().isoformat(),
        )
        self.accounts.set(updated)
        return {"addressbook": book["name"], "href": book["href"]}

    async def _addressbook(self, scope: str, selector: str = "") -> dict[str, str]:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        books = await self._client(scope).list_addressbooks()
        if selector.strip():
            return self._pick(books, selector, "address book")
        selected = next((book for book in books if book["href"] == account.addressbook_href), None)
        if selected is None:
            selected = books[0] if books else None
        if selected is None:
            raise NextcloudError("No CardDAV address book found.")
        return selected

    @staticmethod
    def _pick(items: list[dict[str, Any]], selector: str, label: str) -> dict[str, Any]:
        query = selector.strip().casefold()
        matches = [
            item
            for item in items
            if query
            in {
                str(item.get("name", "")).casefold(),
                str(item.get("href", "")).casefold(),
                str(item.get("href", "")).rstrip("/").rsplit("/", 1)[-1].casefold(),
            }
        ]
        if not matches:
            raise NextcloudError(f"Nextcloud {label} not found: {selector}")
        if len(matches) > 1:
            names = ", ".join(item["name"] for item in matches)
            raise NextcloudError(f"Multiple Nextcloud {label}s match {selector!r}: {names}")
        return matches[0]

    async def list_contacts(
        self, scope: str, *, addressbook: str = "", query: str = ""
    ) -> list[dict[str, Any]]:
        book = await self._addressbook(scope, addressbook)
        contacts = await self._client(scope).list_contacts(book["url"])
        q = query.strip().casefold()
        if q:
            contacts = [
                contact
                for contact in contacts
                if q
                in " ".join(
                    [
                        str(contact.get("name", "")),
                        str(contact.get("uid", "")),
                        " ".join(str(item) for item in contact.get("emails", [])),
                        " ".join(str(item) for item in contact.get("phones", [])),
                    ]
                ).casefold()
            ]
        return contacts

    async def get_contact(
        self, scope: str, selector: str, *, addressbook: str = ""
    ) -> dict[str, Any]:
        contacts = await self.list_contacts(scope, addressbook=addressbook)
        key = selector.strip().casefold()
        matches = [
            contact
            for contact in contacts
            if key
            in {
                str(contact.get("uid", "")).casefold(),
                str(contact.get("name", "")).casefold(),
            }
        ]
        if not matches:
            raise NextcloudError(f"Nextcloud contact not found: {selector}")
        if len(matches) > 1:
            raise NextcloudError(f"Multiple Nextcloud contacts match {selector!r}; use the UID.")
        return matches[0]

    async def add_contact(
        self,
        scope: str,
        *,
        name: str,
        first_name: str = "",
        last_name: str = "",
        birthday: str = "",
        email: str = "",
        phone: str = "",
        note: str = "",
        addressbook: str = "",
    ) -> dict[str, Any]:
        book = await self._addressbook(scope, addressbook)
        bday = ""
        if birthday.strip():
            parsed = parse_birthday(birthday)
            if parsed is None:
                raise NextcloudError("Invalid birthday; use YYYY-MM-DD or --MM-DD.")
            bday = birthday_text(parsed)
        contact: dict[str, Any] = {
            "uid": uuid.uuid4().hex,
            "name": name.strip(),
            "first_name": first_name.strip(),
            "last_name": last_name.strip(),
            "birthday": bday,
            "birthday_parsed": parse_birthday(bday) if bday else None,
            "emails": [email.strip()] if email.strip() else [],
            "phones": [phone.strip()] if phone.strip() else [],
            "notes": [note] if note.strip() else [],
            "extra": [],
        }
        if not contact["name"]:
            contact["name"] = " ".join(
                part for part in (contact["first_name"], contact["last_name"]) if part
            )
        if not contact["name"]:
            raise NextcloudError("Contact name is required.")
        href = await self._client(scope).put_contact(book["url"], contact)
        contact["href"] = href
        return contact

    async def update_contact(
        self,
        scope: str,
        selector: str,
        *,
        addressbook: str = "",
        name: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        birthday: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        book = await self._addressbook(scope, addressbook)
        contact = await self.get_contact(scope, selector, addressbook=addressbook)
        if name is not None:
            contact["name"] = name.strip()
        if first_name is not None:
            contact["first_name"] = first_name.strip()
        if last_name is not None:
            contact["last_name"] = last_name.strip()
        if birthday is not None:
            if birthday.strip():
                parsed = parse_birthday(birthday)
                if parsed is None:
                    raise NextcloudError("Invalid birthday; use YYYY-MM-DD or --MM-DD.")
                contact["birthday"] = birthday_text(parsed)
                contact["birthday_parsed"] = parsed
            else:
                contact["birthday"] = ""
                contact["birthday_parsed"] = None
        if email is not None:
            contact["emails"] = [email.strip()] if email.strip() else []
        if phone is not None:
            contact["phones"] = [phone.strip()] if phone.strip() else []
        if note is not None:
            contact["notes"] = [note] if note.strip() else []
        href = await self._client(scope).put_contact(
            book["url"], contact, href=str(contact.get("href", "") or "") or None
        )
        contact["href"] = href
        return contact

    async def delete_contact(self, scope: str, selector: str, *, addressbook: str = "") -> str:
        contact = await self.get_contact(scope, selector, addressbook=addressbook)
        url = str(contact.get("url", ""))
        if not url:
            raise NextcloudError("Contact URL is missing.")
        await self._client(scope).delete_href(url)
        return str(contact.get("uid", selector))

    async def birthdays(self, scope: str, *, days: int = 30) -> list[dict[str, Any]]:
        contacts = await self.list_contacts(scope)
        today = self.clock().astimezone(self.timezone).date()
        result: list[dict[str, Any]] = []
        for contact in contacts:
            parsed = contact.get("birthday_parsed")
            if not isinstance(parsed, dict):
                parsed = parse_birthday(str(contact.get("birthday", "")))
            if not parsed:
                continue
            month = int(str(parsed["month"]))
            day = int(str(parsed["day"]))
            next_date = _next_birthday(month, day, today)
            days_left = (next_date - today).days
            if days_left > days:
                continue
            year = parsed.get("year")
            age = next_date.year - int(year) if year and next_date.year >= int(year) else None
            result.append(
                {
                    "uid": contact.get("uid", ""),
                    "name": contact.get("name", ""),
                    "birthday": contact.get("birthday", ""),
                    "date": next_date.isoformat(),
                    "days_left": days_left,
                    "age": age,
                }
            )
        result.sort(key=lambda item: (int(item["days_left"]), str(item["name"]).casefold()))
        return result

    # -- calendars and events ------------------------------------------

    async def list_calendars(self, scope: str) -> list[dict[str, Any]]:
        return _calendars_for(await self._client(scope).list_calendars(), "VEVENT")

    async def list_task_calendars(self, scope: str) -> list[dict[str, Any]]:
        return _calendars_for(await self._client(scope).list_calendars(), "VTODO")

    async def set_calendar(self, scope: str, selector: str) -> dict[str, str]:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        calendars = _calendars_for(await self._client(scope).list_calendars(), "VEVENT")
        calendar = self._pick(calendars, selector, "calendar")
        updated = replace(
            account,
            calendar_href=str(calendar["href"]),
            calendar_name=str(calendar["name"]),
            updated_at=self.clock().isoformat(),
        )
        self.accounts.set(updated)
        return {"calendar": str(calendar["name"]), "href": str(calendar["href"])}

    async def set_task_calendar(self, scope: str, selector: str) -> dict[str, str]:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        calendars = _calendars_for(await self._client(scope).list_calendars(), "VTODO")
        calendar = self._pick(calendars, selector, "task calendar")
        updated = replace(
            account,
            task_calendar_href=str(calendar["href"]),
            task_calendar_name=str(calendar["name"]),
            updated_at=self.clock().isoformat(),
        )
        self.accounts.set(updated)
        return {"calendar": str(calendar["name"]), "href": str(calendar["href"])}

    async def _calendar(self, scope: str, selector: str = "") -> dict[str, Any]:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        calendars = _calendars_for(await self._client(scope).list_calendars(), "VEVENT")
        if selector.strip():
            return self._pick(calendars, selector, "calendar")
        selected = next((item for item in calendars if item["href"] == account.calendar_href), None)
        if selected is None:
            selected = calendars[0] if calendars else None
        if selected is None:
            raise NextcloudError("No CalDAV calendar found.")
        return selected

    async def _task_calendar(self, scope: str, selector: str = "") -> dict[str, Any]:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        calendars = _calendars_for(await self._client(scope).list_calendars(), "VTODO")
        if selector.strip():
            return self._pick(calendars, selector, "task calendar")
        selected = next(
            (item for item in calendars if item["href"] == account.task_calendar_href), None
        )
        if selected is None:
            selected = calendars[0] if calendars else None
        if selected is None:
            raise NextcloudError("No VTODO task calendar found.")
        return selected

    def _parse_dt(self, value: str) -> datetime:
        text = value.strip()
        if not text:
            raise NextcloudError("Date/time is required.")
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise NextcloudError(f"Invalid ISO 8601 date/time: {value!r}") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=self.timezone)
        return parsed.astimezone(UTC)

    def _zone_name(self, timezone: str = "") -> str:
        text = timezone.strip()
        if text:
            zone_from_name(text)
            return text
        key = getattr(self.timezone, "key", None)
        return str(key) if key else ""

    def _parse_due(self, value: str) -> tuple[date | datetime, bool]:
        text = value.strip()
        if not text:
            raise NextcloudError("Task due date/time is required.")
        if len(text) == 10:
            try:
                return date.fromisoformat(text), True
            except ValueError as exc:
                raise NextcloudError(f"Invalid due date: {value!r}") from exc
        return self._parse_dt(text), False

    def _parse_rrule_arg(self, value: str) -> str:
        text = value.strip()
        if not text:
            return ""
        parse_rrule(text)
        return text if not text.upper().startswith("RRULE:") else text[6:].strip()

    async def list_events(
        self,
        scope: str,
        *,
        calendar: str = "",
        start: str = "",
        end: str = "",
    ) -> list[dict[str, Any]]:
        cal = await self._calendar(scope, calendar)
        now = self.clock()
        from_dt = self._parse_dt(start) if start.strip() else now
        to_dt = self._parse_dt(end) if end.strip() else from_dt + timedelta(days=30)
        if to_dt <= from_dt:
            raise NextcloudError("'to' must be later than 'from'.")
        raw = await self._client(scope).list_events(cal["url"], start=from_dt, end=to_dt)
        return self._expand_components(raw, "VEVENT", from_dt, to_dt)

    async def add_event(
        self,
        scope: str,
        *,
        summary: str,
        start: str,
        end: str,
        description: str = "",
        remind_before_minutes: int | None = None,
        rrule: str = "",
        timezone: str = "",
        calendar: str = "",
        target: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not summary.strip():
            raise NextcloudError("Event summary is required.")
        start_dt = self._parse_dt(start)
        end_dt = self._parse_dt(end) if end.strip() else start_dt + timedelta(hours=1)
        if end_dt <= start_dt:
            raise NextcloudError("Event end must be later than start.")
        if remind_before_minutes is not None and remind_before_minutes <= 0:
            raise NextcloudError("remind_before_minutes must be positive.")
        tz_name = self._zone_name(timezone)
        rule_text = self._parse_rrule_arg(rrule)
        cal = await self._calendar(scope, calendar)
        created = await self._client(scope).add_event(
            cal["url"],
            summary=summary.strip(),
            start=start_dt,
            end=end_dt,
            description=description.strip(),
            remind_before_minutes=remind_before_minutes,
            rrule=rule_text,
            timezone=tz_name,
        )
        result = {
            **created,
            "summary": summary.strip(),
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "rrule": rule_text,
            "remind_before_minutes": remind_before_minutes,
        }
        if (remind_before_minutes is not None or rule_text) and target is not None:
            self.state.set_target(
                self._target_key(scope, str(cal["href"]), created["uid"], "VEVENT"), target
            )
        return result

    async def delete_event(self, scope: str, uid: str, *, calendar: str = "") -> str:
        cal = await self._calendar(scope, calendar)
        await self._client(scope).delete_event(cal["url"], uid.strip())
        self.state.targets.pop(
            self._target_key(scope, str(cal["href"]), uid.strip(), "VEVENT"), None
        )
        return uid.strip()

    async def list_tasks(
        self,
        scope: str,
        *,
        calendar: str = "",
        start: str = "",
        end: str = "",
        include_completed: bool = False,
    ) -> list[dict[str, Any]]:
        cal = await self._task_calendar(scope, calendar)
        raw = await self._client(scope).list_tasks(cal["url"])
        if not include_completed:
            raw = [item for item in raw if not _is_completed(item)]
        now = self.clock()
        from_dt = self._parse_dt(start) if start.strip() else now
        to_dt = self._parse_dt(end) if end.strip() else from_dt + timedelta(days=30)
        if to_dt <= from_dt:
            raise NextcloudError("'to' must be later than 'from'.")
        return self._expand_components(
            raw, "VTODO", from_dt, to_dt, include_completed=include_completed
        )

    async def add_task(
        self,
        scope: str,
        *,
        summary: str,
        due: str,
        description: str = "",
        priority: int | None = None,
        remind_before_minutes: int | None = None,
        rrule: str = "",
        timezone: str = "",
        calendar: str = "",
        target: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not summary.strip():
            raise NextcloudError("Task summary is required.")
        due_value, due_is_date = self._parse_due(due)
        if remind_before_minutes is not None and remind_before_minutes <= 0:
            raise NextcloudError("remind_before_minutes must be positive.")
        tz_name = self._zone_name(timezone)
        rule_text = self._parse_rrule_arg(rrule)
        cal = await self._task_calendar(scope, calendar)
        created = await self._client(scope).add_task(
            cal["url"],
            summary=summary.strip(),
            due=due_value,
            description=description.strip(),
            priority=priority,
            remind_before_minutes=remind_before_minutes,
            rrule=rule_text,
            timezone=tz_name,
            due_is_date=due_is_date,
        )
        time_fallback = due_is_date and remind_before_minutes is not None
        result = {
            **created,
            "summary": summary.strip(),
            "due": due_value.isoformat()
            if isinstance(due_value, date) and not isinstance(due_value, datetime)
            else due_value.isoformat(),
            "due_is_date": due_is_date,
            "rrule": rule_text,
            "remind_before_minutes": remind_before_minutes,
            "time_fallback": time_fallback,
        }
        if (remind_before_minutes is not None or rule_text) and target is not None:
            self.state.set_target(
                self._target_key(scope, str(cal["href"]), created["uid"], "VTODO"), target
            )
        return result

    async def update_task(
        self,
        scope: str,
        uid: str,
        *,
        calendar: str = "",
        summary: str | None = None,
        due: str | None = None,
        description: str | None = None,
        priority: int | None = None,
        remind_before_minutes: int | None = None,
        update_reminder: bool = False,
        rrule: str | None = None,
        timezone: str = "",
    ) -> dict[str, Any]:
        cal = await self._task_calendar(scope, calendar)
        task = await self._find_task(scope, cal["url"], uid.strip())
        summary_value = summary.strip() if summary is not None else str(task.get("summary", ""))
        if not summary_value:
            raise NextcloudError("Task summary is required.")
        if due is not None:
            due_value, due_is_date = self._parse_due(due)
        else:
            due_value, due_is_date = _task_due_value(task)
        description_value = (
            description.strip() if description is not None else str(task.get("description", ""))
        )
        priority_value = priority if priority is not None else task.get("priority")
        rule_text = (
            self._parse_rrule_arg(rrule) if rrule is not None else str(task.get("rrule", ""))
        )
        tz_name = self._zone_name(timezone or str(task.get("due_tzid", "")))
        alarm_trigger: str | None = None
        if update_reminder:
            if remind_before_minutes is not None and remind_before_minutes > 0:
                alarm_trigger = f"-PT{remind_before_minutes}M"
        else:
            alarms = task.get("alarms", []) or []
            if alarms and not _is_completed(task):
                alarm_trigger = str(alarms[0].get("trigger", "")) or None
        completed = _parse_completed(task)
        status = str(task.get("status", ""))
        percent = task.get("percent_complete")
        ics = build_task_ical(
            uid=uid.strip(),
            summary=summary_value,
            due=due_value,
            description=description_value,
            priority=int(priority_value) if priority_value is not None else None,
            alarm_trigger=alarm_trigger,
            status=status,
            percent_complete=int(percent) if percent is not None else None,
            completed=completed,
            rrule=rule_text,
            timezone=tz_name,
            due_is_date=due_is_date,
        )
        await self._client(scope).put_calendar_ics(str(task["url"]), ics)
        if update_reminder and (remind_before_minutes or 0) <= 0:
            self.state.targets.pop(
                self._target_key(scope, str(cal["href"]), uid.strip(), "VTODO"), None
            )
        return {
            "uid": uid.strip(),
            "summary": summary_value,
            "due": due_value.isoformat(),
            "due_is_date": due_is_date,
            "rrule": rule_text,
            "remind_before_minutes": remind_before_minutes,
            "time_fallback": due_is_date
            and (
                alarm_trigger is not None or (update_reminder and remind_before_minutes is not None)
            ),
        }

    async def complete_task(self, scope: str, uid: str, *, calendar: str = "") -> str:
        cal = await self._task_calendar(scope, calendar)
        task = await self._find_task(scope, cal["url"], uid.strip())
        due_value, due_is_date = _task_due_value(task)
        ics = build_task_ical(
            uid=uid.strip(),
            summary=str(task.get("summary", "")),
            due=due_value,
            description=str(task.get("description", "")),
            priority=int(task["priority"]) if task.get("priority") is not None else None,
            alarm_trigger=None,
            status="COMPLETED",
            percent_complete=100,
            completed=self.clock(),
            rrule=str(task.get("rrule", "")),
            timezone=self._zone_name(str(task.get("due_tzid", ""))),
            due_is_date=due_is_date,
        )
        await self._client(scope).put_calendar_ics(str(task["url"]), ics)
        self.state.targets.pop(
            self._target_key(scope, str(cal["href"]), uid.strip(), "VTODO"), None
        )
        return uid.strip()

    async def delete_task(self, scope: str, uid: str, *, calendar: str = "") -> str:
        cal = await self._task_calendar(scope, calendar)
        await self._client(scope).delete_task(cal["url"], uid.strip())
        self.state.targets.pop(
            self._target_key(scope, str(cal["href"]), uid.strip(), "VTODO"), None
        )
        return uid.strip()

    async def _find_task(self, scope: str, calendar_url: str, uid: str) -> dict[str, Any]:
        tasks = await self._client(scope).list_tasks(calendar_url)
        match = next((item for item in tasks if str(item.get("uid", "")) == uid), None)
        if match is None:
            raise NextcloudError(f"Nextcloud task not found: {uid}")
        return match

    @staticmethod
    def _target_key(scope: str, calendar: str, uid: str, component: str = "VEVENT") -> str:
        return f"{scope}|{component}|{calendar}|{uid}"

    def default_target(self, scope: str) -> dict[str, str]:
        if scope.startswith("room:"):
            return {
                "deliver": "room",
                "room_jid": scope[len("room:") :],
                "target_jid": "",
                "target_nick": "",
                "target_identity": "",
            }
        return {
            "deliver": "dm",
            "room_jid": "",
            "target_jid": scope[len("user:") :] if scope.startswith("user:") else "",
            "target_nick": "",
            "target_identity": "",
        }

    # -- recurrence expansion and polling ------------------------------

    def _expand_components(
        self,
        components: list[dict[str, Any]],
        component: str,
        from_dt: datetime,
        to_dt: datetime,
        *,
        include_completed: bool = False,
    ) -> list[dict[str, Any]]:
        overrides = {
            str(item.get("recurrence_id")): item for item in components if item.get("recurrence_id")
        }
        used_overrides: set[str] = set()
        expanded: list[dict[str, Any]] = []
        for master in components:
            if master.get("recurrence_id"):
                continue
            if not master.get("rrule"):
                item = dict(master)
                item.setdefault("occurrence_start", item.get("start", ""))
                if component == "VTODO" and _is_completed(item) and not include_completed:
                    continue
                if self._in_range(item, component, from_dt, to_dt):
                    expanded.append(item)
                continue
            local_start = _local_start(master)
            rule = parse_rrule(str(master["rrule"]))
            start_dt = _parse_iso(str(master["start"]))
            end_dt = _parse_iso(str(master.get("end", master["start"])))
            duration = end_dt - start_dt
            occurrences = expand_rrule(local_start, rule, end=to_dt + duration, from_dt=from_dt)
            occurrence_map = {occurrence.astimezone(UTC): occurrence for occurrence in occurrences}
            for rdate in master.get("rdates", []) or []:
                try:
                    occurrence_map.setdefault(_parse_iso(str(rdate)), _parse_iso(str(rdate)))
                except NextcloudError:
                    continue
            exdates = {str(item) for item in master.get("exdates", []) or []}
            exdate_dates = {str(item) for item in master.get("exdate_dates", []) or []}
            zone = local_start.tzinfo or UTC
            for occ in sorted(occurrence_map):
                occ_iso = occ.isoformat()
                if occ_iso in exdates:
                    continue
                if occ.astimezone(zone).date().isoformat() in exdate_dates:
                    continue
                override = overrides.get(occ_iso)
                if override is not None:
                    used_overrides.add(occ_iso)
                    item = dict(override)
                    item["occurrence_start"] = occ_iso
                    item["recurrence_id"] = occ_iso
                    item["recurring"] = True
                    if component == "VTODO" and _is_completed(item) and not include_completed:
                        continue
                    if self._in_range(item, component, from_dt, to_dt):
                        expanded.append(item)
                    continue
                item = self._occurrence_copy(master, occ, component, duration)
                if component == "VTODO" and _is_completed(item) and not include_completed:
                    continue
                if self._in_range(item, component, from_dt, to_dt):
                    expanded.append(item)
        for key, override in overrides.items():
            if key in used_overrides:
                continue
            item = dict(override)
            item["occurrence_start"] = str(item.get("recurrence_id", ""))
            item["recurring"] = True
            if component == "VTODO" and _is_completed(item) and not include_completed:
                continue
            if self._in_range(item, component, from_dt, to_dt):
                expanded.append(item)
        expanded.sort(key=lambda item: str(item.get("occurrence_start") or item.get("start")))
        return expanded

    def _occurrence_copy(
        self,
        master: dict[str, Any],
        occurrence: datetime,
        component: str,
        duration: timedelta,
    ) -> dict[str, Any]:
        item = dict(master)
        start_dt = _parse_iso(str(master["start"]))
        delta = occurrence - start_dt
        item["occurrence_start"] = occurrence.isoformat()
        item["recurrence_id"] = occurrence.isoformat()
        item["recurring"] = True
        item["start"] = occurrence.isoformat()
        item["end"] = (occurrence + duration).isoformat()
        if component == "VTODO":
            due_anchor = _parse_iso(str(master.get("due_anchor", master["start"]))) + delta
            item["due_anchor"] = due_anchor.isoformat()
            if master.get("due_is_date"):
                tzid = str(master.get("due_tzid", "")) or "UTC"
                zone = zone_from_name(tzid)
                item["due"] = due_anchor.astimezone(zone).date().isoformat()
            else:
                item["due"] = due_anchor.isoformat()
            anchor = due_anchor
        else:
            anchor = occurrence
        item["reminders"] = compute_reminder_times(master.get("alarms", []) or [], anchor)
        return item

    @staticmethod
    def _in_range(item: dict[str, Any], component: str, from_dt: datetime, to_dt: datetime) -> bool:
        if component == "VTODO":
            anchor = _parse_iso(str(item.get("due_anchor") or item.get("start") or ""))
            return from_dt <= anchor < to_dt
        start = _parse_iso(str(item.get("start", "")))
        end = _parse_iso(str(item.get("end", item.get("start", ""))))
        return start < to_dt and end > from_dt

    # -- Nextcloud Notes ------------------------------------------------

    def _notes_error(
        self,
        exc: NextcloudError,
        *,
        unavailable: bool = False,
        read_only: bool = False,
        note_id: int | None = None,
    ) -> NextcloudError:
        tr = get_translator()
        status = exc.status_code

        def wrap(key: str, *, http_diagnostic: bool | None = None, **params: Any) -> NextcloudError:
            return NextcloudError(
                str(tr.t(key, **params)),
                status_code=exc.status_code,
                method=exc.method,
                path=exc.path,
                auth_header_present=exc.auth_header_present,
                reason=exc.reason,
                http_diagnostic=(
                    exc.http_diagnostic if http_diagnostic is None else http_diagnostic
                ),
            )

        if status == 404:
            key = (
                "nextcloud.notes.not_found"
                if note_id is not None
                else "nextcloud.notes.unavailable"
            )
            return wrap(key, id=note_id if note_id is not None else "")
        if status == 401:
            return wrap("nextcloud.notes.auth")
        if status == 403:
            key = "nextcloud.notes.readonly" if read_only else "nextcloud.notes.forbidden"
            return wrap(key)
        if status == 405:
            return wrap("nextcloud.notes.unavailable")
        if status == 412:
            return wrap("nextcloud.notes.conflict")
        if status == 507:
            return wrap("nextcloud.notes.storage")
        if status == 400:
            return wrap("nextcloud.notes.bad_request")
        if status >= 500:
            return wrap("nextcloud.notes.server", status=status, http_diagnostic=False)
        detail = str(exc).lower()
        if "invalid json" in detail or "invalid note" in detail or "invalid list" in detail:
            return wrap("nextcloud.notes.invalid_response")
        return wrap("nextcloud.notes.network")

    def _note_id(self, value: object) -> int:
        tr = get_translator()
        if isinstance(value, bool):
            raise NextcloudError(str(tr.t("nextcloud.notes.invalid_id")))
        try:
            note_id = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise NextcloudError(str(tr.t("nextcloud.notes.invalid_id"))) from exc
        if note_id <= 0:
            raise NextcloudError(str(tr.t("nextcloud.notes.invalid_id")))
        return note_id

    def _note_text(self, value: object, *, field: str, max_chars: int) -> str:
        tr = get_translator()
        text = str(value if value is not None else "").strip()
        if not text:
            raise NextcloudError(str(tr.t("nextcloud.notes.title_required", field=field)))
        if len(text) > max_chars or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise NextcloudError(str(tr.t("nextcloud.notes.invalid_field", field=field)))
        return text

    def _note_category(self, value: object) -> str:
        tr = get_translator()
        text = str(value if value is not None else "").strip()
        if len(text) > 255 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise NextcloudError(str(tr.t("nextcloud.notes.invalid_field", field="category")))
        return text

    def _note_content(self, value: object) -> str:
        tr = get_translator()
        text = str(value if value is not None else "")
        if len(text) > self.notes_max_chars:
            raise NextcloudError(
                str(
                    tr.t(
                        "nextcloud.notes.content_too_large",
                        size=len(text),
                        limit=self.notes_max_chars,
                    )
                )
            )
        if "\x00" in text:
            raise NextcloudError(str(tr.t("nextcloud.notes.invalid_field", field="content")))
        return text

    @staticmethod
    def _public_note(
        note: dict[str, Any],
        *,
        include_content: bool = False,
        snippet: str = "",
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in ("id", "etag", "title", "category", "favorite", "modified", "readonly"):
            if key in note:
                result[key] = note[key]
        if note.get("error"):
            result["error"] = True
        if include_content:
            result["content"] = str(note.get("content", ""))
        if snippet:
            result["snippet"] = snippet
        return result

    @staticmethod
    def _note_snippet(content: str, query: str, *, limit: int = 200) -> str:
        q = query.casefold()
        text = content
        lowered = text.casefold()
        index = lowered.find(q)
        if index < 0:
            return text[:limit] + ("…" if len(text) > limit else "")
        start = max(0, index - 80)
        end = min(len(text), start + limit)
        prefix = "… " if start > 0 else ""
        suffix = " …" if end < len(text) else ""
        return prefix + text[start:end] + suffix

    async def _collect_notes(
        self,
        scope: str,
        *,
        category: str,
        include_content: bool,
        max_notes: int,
    ) -> list[dict[str, Any]]:
        client = self._client(scope)
        notes: list[dict[str, Any]] = []
        cursor = ""
        try:
            while len(notes) < max_notes:
                page, headers = await client.list_notes(
                    category=category,
                    exclude_content=not include_content,
                    chunk_size=min(100, max_notes - len(notes)),
                    chunk_cursor=cursor,
                )
                if not page:
                    break
                notes.extend(page[: max_notes - len(notes)])
                next_cursor = headers.get("x-notes-chunk-cursor", "").strip()
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
        except NextcloudError as exc:
            raise self._notes_error(exc, unavailable=True) from exc
        return notes

    async def list_notes(
        self,
        scope: str,
        *,
        category: str = "",
        query: str = "",
        limit: int = 20,
        favorite_only: bool = False,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(100, int(limit)))
        category_value = self._note_category(category) if category.strip() else ""
        search = query.strip()
        notes = await self._collect_notes(
            scope,
            category=category_value,
            include_content=bool(search),
            max_notes=self.notes_search_max,
        )
        if category_value:
            notes = [note for note in notes if str(note.get("category", "")) == category_value]
        if favorite_only:
            notes = [note for note in notes if bool(note.get("favorite", False))]
        if not search:
            notes.sort(key=lambda note: int(note.get("modified", 0) or 0), reverse=True)
            return [self._public_note(note) for note in notes[:limit]]
        needle = search.casefold()
        ranked: list[tuple[int, int, dict[str, Any]]] = []
        for note in notes:
            title = str(note.get("title", ""))
            content = str(note.get("content", ""))
            title_hit = needle in title.casefold()
            content_hit = needle in content.casefold()
            if not title_hit and not content_hit:
                continue
            snippet = self._note_snippet(content, search) if content_hit else ""
            public = self._public_note(note, snippet=snippet)
            ranked.append((0 if title_hit else 1, -int(note.get("modified", 0) or 0), public))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in ranked[:limit]]

    async def get_note(self, scope: str, note_id: object) -> dict[str, Any]:
        parsed = self._note_id(note_id)
        try:
            note = await self._client(scope).get_note(parsed)
        except NextcloudError as exc:
            raise self._notes_error(exc, note_id=parsed) from exc
        if note.get("error"):
            raise NextcloudError(str(get_translator().t("nextcloud.notes.read_failed")))
        return self._public_note(note, include_content=True)

    async def create_note(
        self,
        scope: str,
        *,
        title: str = "",
        content: str = "",
        category: str = "",
        favorite: bool = False,
    ) -> dict[str, Any]:
        tr = get_translator()
        title_value = title.strip()
        content_value = str(content if content is not None else "")
        category_value = self._note_category(category) if category.strip() else ""
        if not title_value and not content_value.strip():
            raise NextcloudError(str(tr.t("nextcloud.notes.empty")))
        fields: dict[str, Any] = {}
        if title_value:
            fields["title"] = self._note_text(title_value, field="title", max_chars=255)
        if content_value or not title_value:
            fields["content"] = self._note_content(content_value)
        if category_value:
            fields["category"] = category_value
        fields["favorite"] = bool(favorite)
        try:
            note = await self._client(scope).create_note(fields)
        except NextcloudError as exc:
            raise self._notes_error(exc, unavailable=True) from exc
        return self._public_note(note, include_content=True)

    async def update_note(
        self,
        scope: str,
        note_id: object,
        *,
        title: str | None = None,
        content: str | None = None,
        category: str | None = None,
        favorite: bool | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        tr = get_translator()
        parsed = self._note_id(note_id)
        fields: dict[str, Any] = {}
        if title is not None:
            fields["title"] = self._note_text(title, field="title", max_chars=255)
        if content is not None:
            fields["content"] = self._note_content(content)
        if category is not None:
            fields["category"] = self._note_category(category)
        if favorite is not None:
            if not isinstance(favorite, bool):
                raise NextcloudError(str(tr.t("nextcloud.notes.invalid_field", field="favorite")))
            fields["favorite"] = favorite
        if not fields:
            raise NextcloudError(str(tr.t("nextcloud.notes.no_changes")))
        client = self._client(scope)
        expected = str(etag or "").strip()
        if expected and (
            len(expected) > 256 or any(ord(ch) < 32 or ord(ch) == 127 for ch in expected)
        ):
            raise NextcloudError(str(tr.t("nextcloud.notes.invalid_field", field="etag")))
        try:
            if not expected:
                current = await client.get_note(parsed)
                if current.get("readonly") and any(key != "favorite" for key in fields):
                    raise NextcloudError(str(tr.t("nextcloud.notes.readonly")))
                expected = str(current.get("etag", "") or "")
            updated = await client.update_note(parsed, fields, etag=expected)
        except NextcloudError as exc:
            if str(exc) == str(tr.t("nextcloud.notes.readonly")):
                raise
            raise self._notes_error(exc, note_id=parsed, read_only=True) from exc
        return self._public_note(updated, include_content=True)

    async def delete_note(self, scope: str, note_id: object) -> int:
        parsed = self._note_id(note_id)
        try:
            await self._client(scope).delete_note(parsed)
        except NextcloudError as exc:
            raise self._notes_error(exc, note_id=parsed, read_only=True) from exc
        return parsed

    async def list_note_categories(self, scope: str) -> list[str]:
        notes = await self._collect_notes(
            scope, category="", include_content=False, max_notes=self.notes_search_max
        )
        return sorted(
            {
                str(note.get("category", "")).strip()
                for note in notes
                if str(note.get("category", "")).strip()
            }
        )

    async def poll_once(self, now: datetime | None = None) -> list[str]:
        current = now or self.clock()
        fired: list[str] = []
        for _scope, account in list(self.accounts.accounts.items()):
            try:
                await self._poll_account(account, current, fired)
            except NextcloudError as exc:
                log.warning("Nextcloud poll failed for %s: %s", account.scope, exc)
            except Exception:  # noqa: BLE001 - one account must not stop others
                log.exception("Nextcloud poll raised for %s", account.scope)
        return fired

    async def _poll_account(
        self, account: NextcloudAccount, now: datetime, fired: list[str]
    ) -> None:
        client = self._client(account.scope)
        calendars = await client.list_calendars()
        event_calendars = _calendars_for(calendars, "VEVENT")
        selected_event = next(
            (item for item in event_calendars if item["href"] == account.calendar_href),
            event_calendars[0] if event_calendars else None,
        )
        if selected_event is not None:
            raw_events = await client.list_events(
                str(selected_event["url"]),
                start=now,
                end=now + timedelta(days=self.lookahead_days),
            )
            events = self._expand_components(
                raw_events, "VEVENT", now, now + timedelta(days=self.lookahead_days)
            )
            await self._demand_reminders(account, selected_event, events, "VEVENT", now, fired)
        task_calendars = _calendars_for(calendars, "VTODO")
        selected_task = next(
            (item for item in task_calendars if item["href"] == account.task_calendar_href),
            task_calendars[0] if task_calendars else None,
        )
        if selected_task is not None:
            raw_tasks = await client.list_tasks(str(selected_task["url"]))
            tasks = self._expand_components(
                raw_tasks, "VTODO", now, now + timedelta(days=self.lookahead_days)
            )
            await self._demand_reminders(account, selected_task, tasks, "VTODO", now, fired)
        self.state._flush()

    async def _demand_reminders(
        self,
        account: NextcloudAccount,
        calendar: dict[str, Any],
        items: list[dict[str, Any]],
        component: str,
        now: datetime,
        fired: list[str],
    ) -> None:
        for item in items:
            uid = str(item.get("uid", ""))
            if not uid:
                continue
            occurrence = str(item.get("occurrence_start") or item.get("start") or "")
            for reminder in item.get("reminders", []) or []:
                try:
                    trigger = datetime.fromisoformat(str(reminder))
                except ValueError:
                    continue
                if trigger.tzinfo is None:
                    trigger = trigger.replace(tzinfo=UTC)
                delay = (now - trigger).total_seconds()
                if delay < 0 or delay > self.reminder_grace_seconds:
                    continue
                key = (
                    f"{account.scope}|{component}|{calendar['href']}|{uid}|"
                    f"{occurrence}|{trigger.isoformat()}"
                )
                if self.state.is_notified(key):
                    continue
                target = self.state.target_for(
                    self._target_key(account.scope, str(calendar["href"]), uid, component)
                ) or self.default_target(account.scope)
                tr = get_translator()
                summary = str(item.get("summary", "") or "Nextcloud event")
                if component == "VTODO":
                    message = tr.t(
                        "nextcloud.task_reminder",
                        summary=summary,
                        due=str(item.get("due", item.get("due_anchor", ""))),
                    )
                else:
                    message = tr.t(
                        "nextcloud.reminder",
                        summary=summary,
                        start=str(item.get("start", "")),
                    )
                delivered = await self.deliver(target, message, item) if self.deliver else False
                if delivered:
                    self.state.mark_notified(key, now.isoformat())
                    fired.append(key)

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
                log.exception("Nextcloud reminder loop failed")
            await asyncio.sleep(self.poll_interval)


def _is_completed(task: dict[str, Any]) -> bool:
    if str(task.get("status", "")).upper() == "COMPLETED":
        return True
    percent = task.get("percent_complete")
    return percent is not None and int(percent) >= 100


def _parse_iso(value: str) -> datetime:
    text = value.strip()
    if not text:
        raise NextcloudError("Date/time is empty.")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise NextcloudError(f"Invalid date/time: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _local_start(item: dict[str, Any]) -> datetime:
    local_text = str(item.get("start_local") or item.get("start") or "")
    if not local_text:
        raise NextcloudError("Recurring item has no start.")
    tzid = str(item.get("start_tzid", "") or "UTC")
    try:
        parsed = datetime.fromisoformat(local_text)
    except ValueError as exc:
        raise NextcloudError(f"Invalid recurrence start: {local_text!r}") from exc
    if parsed.tzinfo is not None:
        return parsed
    return parsed.replace(tzinfo=zone_from_name(tzid))


def _task_due_value(task: dict[str, Any]) -> tuple[date | datetime, bool]:
    if task.get("due_is_date"):
        due_text = str(task.get("due", "")).strip()
        try:
            return date.fromisoformat(due_text), True
        except ValueError as exc:
            raise NextcloudError(f"Invalid task due date: {due_text!r}") from exc
    due_text = str(task.get("due", "")).strip()
    if not due_text:
        due_text = str(task.get("due_anchor", "") or task.get("start", "")).strip()
    return _parse_iso(due_text), False


def _parse_completed(task: dict[str, Any]) -> datetime | None:
    raw = str(task.get("completed", "")).strip()
    if not raw:
        return None
    try:
        return _parse_iso(raw)
    except NextcloudError:
        return None


def _calendars_for(calendars: list[dict[str, Any]], component: str) -> list[dict[str, Any]]:
    return [
        calendar
        for calendar in calendars
        if component.upper() in {str(item).upper() for item in calendar.get("components", [])}
    ]


def _next_birthday(month: int, day: int, today: date) -> date:
    year = today.year
    try:
        candidate = date(year, month, day)
    except ValueError:
        candidate = date(year, 2, 28)
    if candidate < today:
        year += 1
        try:
            candidate = date(year, month, day)
        except ValueError:
            candidate = date(year, 2, 28)
    return candidate


def user_scope(jid: str) -> str:
    return user_account_scope(jid)


def room_scope(room_jid: str) -> str:
    return room_account_scope(room_jid)


def scope_for_context(jid: str, room_jid: str | None, pm_identity: str) -> str:
    if room_jid:
        return room_scope(room_jid)
    return user_scope(bare_jid(jid))
