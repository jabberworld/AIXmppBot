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
    NextcloudError,
    birthday_text,
    normalize_base_url,
    parse_birthday,
)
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
        return str(tr.t("nextcloud.setup.password_prompt"))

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
                "Nextcloud setup failed for %s at %s: %s",
                scope,
                pending.base_url,
                exc,
            )
            return str(tr.t("nextcloud.setup.failed", error=exc))
        except Exception as exc:  # noqa: BLE001 - setup must not crash the handler
            log.warning("Nextcloud setup failed for %s: %s", scope, exc)
            return str(tr.t("nextcloud.setup.failed", error="could not save connection"))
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
        await self._save_and_test(
            scope,
            base_url=base,
            username=user,
            password=account.password,
            created_at=account.created_at,
        )
        return str(tr.t("nextcloud.updated", username=user, url=base))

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
        books = await client.list_addressbooks()
        if not books:
            raise NextcloudError("No CardDAV address book found for this account.")
        calendars = await client.list_calendars()
        if not calendars:
            raise NextcloudError("No CalDAV calendar with events found for this account.")
        now = self.clock().isoformat()
        account = NextcloudAccount(
            scope=scope,
            base_url=base_url,
            username=username,
            password=password,
            addressbook_href=books[0]["href"],
            addressbook_name=books[0]["name"],
            calendar_href=calendars[0]["href"],
            calendar_name=calendars[0]["name"],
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
        }
        try:
            client = self._client(scope)
            books = await client.list_addressbooks()
            calendars = await client.list_calendars()
            result["connected"] = True
            result["addressbooks"] = [book["name"] for book in books]
            result["calendars"] = [calendar["name"] for calendar in calendars]
        except NextcloudError as exc:
            result["error"] = str(exc)
        return result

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
    def _pick(items: list[dict[str, str]], selector: str, label: str) -> dict[str, str]:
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

    async def list_calendars(self, scope: str) -> list[dict[str, str]]:
        return await self._client(scope).list_calendars()

    async def set_calendar(self, scope: str, selector: str) -> dict[str, str]:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        calendars = await self._client(scope).list_calendars()
        calendar = self._pick(calendars, selector, "calendar")
        updated = replace(
            account,
            calendar_href=calendar["href"],
            calendar_name=calendar["name"],
            updated_at=self.clock().isoformat(),
        )
        self.accounts.set(updated)
        return {"calendar": calendar["name"], "href": calendar["href"]}

    async def _calendar(self, scope: str, selector: str = "") -> dict[str, str]:
        account = self.accounts.get(scope)
        if account is None:
            raise NextcloudError("Nextcloud is not configured for this scope.")
        calendars = await self._client(scope).list_calendars()
        if selector.strip():
            return self._pick(calendars, selector, "calendar")
        selected = next((item for item in calendars if item["href"] == account.calendar_href), None)
        if selected is None:
            selected = calendars[0] if calendars else None
        if selected is None:
            raise NextcloudError("No CalDAV calendar found.")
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
        return await self._client(scope).list_events(cal["url"], start=from_dt, end=to_dt)

    async def add_event(
        self,
        scope: str,
        *,
        summary: str,
        start: str,
        end: str,
        description: str = "",
        remind_before_minutes: int | None = None,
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
        cal = await self._calendar(scope, calendar)
        created = await self._client(scope).add_event(
            cal["url"],
            summary=summary.strip(),
            start=start_dt,
            end=end_dt,
            description=description.strip(),
            remind_before_minutes=remind_before_minutes,
        )
        result = {
            **created,
            "summary": summary.strip(),
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "remind_before_minutes": remind_before_minutes,
        }
        if remind_before_minutes is not None and target is not None:
            self.state.set_target(self._target_key(scope, cal["href"], created["uid"]), target)
        return result

    async def delete_event(self, scope: str, uid: str, *, calendar: str = "") -> str:
        cal = await self._calendar(scope, calendar)
        await self._client(scope).delete_event(cal["url"], uid.strip())
        self.state.targets.pop(self._target_key(scope, cal["href"], uid.strip()), None)
        return uid.strip()

    @staticmethod
    def _target_key(scope: str, calendar: str, uid: str) -> str:
        return f"{scope}|{calendar}|{uid}"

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
        selected = next(
            (item for item in calendars if item["href"] == account.calendar_href),
            calendars[0] if calendars else None,
        )
        if selected is None:
            return
        events = await client.list_events(
            selected["url"], start=now, end=now + timedelta(days=self.lookahead_days)
        )
        for event in events:
            if event.get("recurring"):
                continue
            uid = str(event.get("uid", ""))
            if not uid:
                continue
            for reminder in event.get("reminders", []) or []:
                try:
                    trigger = datetime.fromisoformat(str(reminder))
                except ValueError:
                    continue
                if trigger.tzinfo is None:
                    trigger = trigger.replace(tzinfo=UTC)
                delay = (now - trigger).total_seconds()
                if delay < 0 or delay > self.reminder_grace_seconds:
                    continue
                key = f"{account.scope}|{selected['href']}|{uid}|{trigger.isoformat()}"
                if self.state.is_notified(key):
                    continue
                target = self.state.target_for(
                    self._target_key(account.scope, selected["href"], uid)
                ) or self.default_target(account.scope)
                tr = get_translator()
                message = tr.t(
                    "nextcloud.reminder",
                    summary=str(event.get("summary", "") or "Nextcloud event"),
                    start=str(event.get("start", "")),
                )
                delivered = await self.deliver(target, message, event) if self.deliver else False
                if delivered:
                    self.state.mark_notified(key, now.isoformat())
                    fired.append(key)
        self.state._flush()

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
    if room_jid and pm_identity:
        return room_scope(room_jid)
    if room_jid:
        return ""
    return user_scope(bare_jid(jid))
