"""Minimal CardDAV and CalDAV client for Nextcloud."""

from __future__ import annotations

import base64
import logging
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta
from datetime import timezone as _timezone
from typing import Any, Protocol
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.errors import SecurityError
from agent.net.fetch import FetchResult

log = logging.getLogger(__name__)

_DAV = "DAV:"
_CARD = "urn:ietf:params:xml:ns:carddav"
_CAL = "urn:ietf:params:xml:ns:caldav"


class NextcloudError(Exception):
    """Safe, user-facing Nextcloud error."""


class DavFetcher(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> FetchResult: ...


def normalize_base_url(value: str) -> str:
    raw = value.strip()
    if not raw:
        raise NextcloudError("Nextcloud URL is empty.")
    parsed = urlsplit(raw if "://" in raw else f"https://{raw}")
    if parsed.scheme not in {"http", "https"}:
        raise NextcloudError("Nextcloud URL must use http or https.")
    if not parsed.hostname:
        raise NextcloudError("Nextcloud URL has no host.")
    if parsed.username or parsed.password:
        raise NextcloudError("Credentials must not be embedded in the Nextcloud URL.")
    if parsed.query or parsed.fragment:
        raise NextcloudError("Nextcloud URL must not contain query or fragment.")
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def parse_iso_datetime(value: str) -> datetime:
    text = value.strip()
    if not text:
        raise NextcloudError("Date/time is empty.")
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise NextcloudError(f"Invalid ISO 8601 date/time: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _ical_dt(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _escape_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _fold(line: str) -> str:
    if len(line) <= 75:
        return line
    chunks: list[str] = []
    current = line
    while len(current) > 75:
        chunks.append(current[:75])
        current = " " + current[75:]
    chunks.append(current)
    return "\r\n".join(chunks)


def _unfold(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for line in normalized.split("\n"):
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    return lines


def _split_prop(line: str) -> tuple[str, dict[str, str], str]:
    head, sep, value = line.partition(":")
    if not sep:
        return "", {}, ""
    parts = head.split(";")
    name = parts[0].upper()
    params: dict[str, str] = {}
    for part in parts[1:]:
        key, _, val = part.partition("=")
        params[key.upper()] = val.strip('"')
    return name, params, value


def _unescape_text(value: str) -> str:
    return (
        value.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def parse_birthday(value: str) -> dict[str, int | None] | None:
    raw = value.strip()
    if not raw:
        return None
    raw = raw.split("T", 1)[0]
    year: int | None = None
    month = day = 0
    match = re.fullmatch(r"(\d{4})-?(\d{2})-?(\d{2})", raw)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    else:
        match = re.fullmatch(r"--(\d{2})-?(\d{2})", raw)
        if match:
            month, day = int(match.group(1)), int(match.group(2))
        else:
            match = re.fullmatch(r"(\d{2})-(\d{2})", raw)
            if match:
                month, day = int(match.group(1)), int(match.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    if year is not None and not (1 <= year <= 9999):
        return None
    return {"year": year, "month": month, "day": day}


def birthday_text(bday: dict[str, int | None] | None) -> str:
    if not bday:
        return ""
    year = bday.get("year")
    month = bday.get("month")
    day = bday.get("day")
    if month is None or day is None:
        return ""
    if year:
        return f"{year:04d}-{int(month):02d}-{int(day):02d}"
    return f"--{int(month):02d}-{int(day):02d}"


def parse_vcard(text: str) -> dict[str, Any]:
    bday = ""
    fields: dict[str, Any] = {
        "uid": "",
        "name": "",
        "first_name": "",
        "last_name": "",
        "birthday": "",
        "birthday_parsed": None,
        "emails": [],
        "phones": [],
        "notes": [],
        "extra": [],
    }
    for line in _unfold(text):
        name, params, value = _split_prop(line)
        if name in {"BEGIN", "END", "VERSION", "UID", "FN", "N", "BDAY", "EMAIL", "TEL", "NOTE"}:
            if name == "UID":
                fields["uid"] = value.strip()
            elif name == "FN":
                fields["name"] = _unescape_text(value.strip())
            elif name == "N":
                parts = [_unescape_text(p) for p in value.split(";")]
                fields["last_name"] = parts[0] if parts else ""
                fields["first_name"] = parts[1] if len(parts) > 1 else ""
            elif name == "BDAY":
                bday = value.strip()
                fields["birthday"] = bday
                fields["birthday_parsed"] = parse_birthday(bday)
            elif name == "EMAIL":
                fields["emails"].append(value.strip())
            elif name == "TEL":
                fields["phones"].append(value.strip())
            elif name == "NOTE":
                fields["notes"].append(_unescape_text(value))
            continue
        if line.strip() and name not in {"PRODID", "REV"}:
            fields["extra"].append(line)
    if not fields["uid"]:
        fields["uid"] = uuid.uuid4().hex
    if not fields["name"]:
        full = " ".join(p for p in (fields["first_name"], fields["last_name"]) if p)
        fields["name"] = full or "Unnamed contact"
    return fields


def contact_to_vcard(contact: dict[str, Any]) -> str:
    uid = str(contact.get("uid") or uuid.uuid4().hex)
    full_name = str(contact.get("name", "") or "")
    first = str(contact.get("first_name", "") or "")
    last = str(contact.get("last_name", "") or "")
    if not full_name:
        full_name = " ".join(p for p in (first, last) if p) or "Unnamed contact"
    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"UID:{_escape_text(uid)}",
        f"FN:{_escape_text(full_name)}",
        f"N:{_escape_text(last)};{_escape_text(first)};;;",
    ]
    bday = str(contact.get("birthday", "") or "")
    if bday:
        lines.append(f"BDAY:{_escape_text(bday)}")
    for email in contact.get("emails", []) or []:
        if str(email).strip():
            lines.append(f"EMAIL;TYPE=INTERNET:{_escape_text(str(email).strip())}")
    for phone in contact.get("phones", []) or []:
        if str(phone).strip():
            lines.append(f"TEL;TYPE=CELL:{_escape_text(str(phone).strip())}")
    for note in contact.get("notes", []) or []:
        if str(note).strip():
            lines.append(f"NOTE:{_escape_text(str(note))}")
    for extra in contact.get("extra", []) or []:
        lines.append(str(extra))
    lines.append("END:VCARD")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def _parse_ical_datetime(value: str, params: dict[str, str]) -> datetime | None:
    raw = value.strip()
    if not raw:
        return None
    fmt = "%Y%m%dT%H%M%S"
    try:
        if len(raw) == 8 and raw.isdigit():
            parsed_date = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
            tz: Any = UTC
            tzid = params.get("TZID", "")
            if tzid:
                try:
                    tz = ZoneInfo(tzid)
                except ZoneInfoNotFoundError:
                    tz = UTC
            return datetime(
                parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=tz
            ).astimezone(UTC)
        if raw.endswith("Z"):
            return datetime.strptime(raw[:-1], fmt).replace(tzinfo=UTC)
        match = re.fullmatch(r"(\d{8}T\d{6})([+-])(\d{2})(\d{2})", raw)
        if match:
            sign = 1 if match.group(2) == "+" else -1
            offset = timedelta(hours=int(match.group(3)), minutes=int(match.group(4))) * sign
            return (
                datetime.strptime(match.group(1), fmt)
                .replace(tzinfo=_timezone(offset))
                .astimezone(UTC)
            )
        tzid = params.get("TZID", "")
        tz = UTC
        if tzid:
            try:
                tz = ZoneInfo(tzid)
            except ZoneInfoNotFoundError:
                log.warning("Unknown iCalendar TZID %s; falling back to UTC", tzid)
                tz = UTC
        return datetime.strptime(raw, fmt).replace(tzinfo=tz).astimezone(UTC)
    except ValueError:
        return None


def _parse_duration(raw: str) -> timedelta | None:
    match = re.fullmatch(
        r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", raw.strip()
    )
    if not match:
        return None
    sign = -1 if match.group(1) == "-" else 1
    weeks, days, hours, minutes, seconds = (int(value or 0) for value in match.groups()[1:])
    delta = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    return delta * sign


def _parse_trigger(raw: str, start: datetime) -> datetime | None:
    value = raw.strip()
    if not value:
        return None
    delta = _parse_duration(value)
    if delta is not None:
        return start + delta
    return _parse_ical_datetime(value, {})


def parse_ical_events(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    alarm: dict[str, str] | None = None
    in_alarm = False
    for line in _unfold(text):
        name, params, value = _split_prop(line)
        if name == "BEGIN" and value.upper() == "VEVENT":
            current = {
                "uid": "",
                "summary": "",
                "description": "",
                "dtstart": "",
                "dtend": "",
                "start_params": {},
                "end_params": {},
                "alarms": [],
                "recurring": False,
            }
            continue
        if name == "BEGIN" and value.upper() == "VALARM":
            in_alarm = True
            alarm = {}
            continue
        if name == "END" and value.upper() == "VALARM":
            if current is not None and alarm is not None:
                current["alarms"].append(alarm)
            in_alarm = False
            alarm = None
            continue
        if name == "END" and value.upper() == "VEVENT":
            if current is not None:
                events.append(_finalize_event(current))
            current = None
            continue
        if current is None:
            continue
        if in_alarm and alarm is not None:
            if name == "TRIGGER":
                alarm["trigger"] = value.strip()
            continue
        if name == "UID":
            current["uid"] = value.strip()
        elif name == "SUMMARY":
            current["summary"] = _unescape_text(value.strip())
        elif name == "DESCRIPTION":
            current["description"] = _unescape_text(value.strip())
        elif name == "DTSTART":
            current["dtstart"] = value.strip()
            current["start_params"] = params
        elif name == "DTEND":
            current["dtend"] = value.strip()
            current["end_params"] = params
        elif name == "RRULE":
            current["recurring"] = True
    return events


def _finalize_event(raw: dict[str, Any]) -> dict[str, Any]:
    start = _parse_ical_datetime(str(raw.get("dtstart", "")), raw.get("start_params", {}))
    end = _parse_ical_datetime(str(raw.get("dtend", "")), raw.get("end_params", {}))
    if start is None:
        start = datetime.now(UTC)
    if end is None:
        end = start + timedelta(hours=1)
    reminders: list[str] = []
    for alarm in raw.get("alarms", []):
        trigger = _parse_trigger(str(alarm.get("trigger", "")), start)
        if trigger is not None:
            reminders.append(trigger.isoformat())
    return {
        "uid": str(raw.get("uid", "") or uuid.uuid4().hex),
        "summary": str(raw.get("summary", "")),
        "description": str(raw.get("description", "")),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "reminders": reminders,
        "recurring": bool(raw.get("recurring", False)),
    }


def build_event_ical(
    *,
    uid: str,
    summary: str,
    start: datetime,
    end: datetime,
    description: str = "",
    remind_before_minutes: int | None = None,
) -> str:
    now = datetime.now(UTC)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//AIXmppBot//Nextcloud//EN",
        "BEGIN:VEVENT",
        f"UID:{_escape_text(uid)}",
        f"DTSTAMP:{_ical_dt(now)}",
        f"DTSTART:{_ical_dt(start)}",
        f"DTEND:{_ical_dt(end)}",
        f"SUMMARY:{_escape_text(summary)}",
    ]
    if description:
        lines.append(f"DESCRIPTION:{_escape_text(description)}")
    if remind_before_minutes is not None and remind_before_minutes > 0:
        lines.extend(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                "DESCRIPTION:Reminder",
                f"TRIGGER:-PT{remind_before_minutes}M",
                "END:VALARM",
            ]
        )
    lines.extend(["END:VEVENT", "END:VCALENDAR"])
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


class NextcloudClient:
    def __init__(
        self,
        fetcher: DavFetcher,
        *,
        base_url: str,
        username: str,
        password: str,
    ) -> None:
        self.fetcher = fetcher
        self.base_url = normalize_base_url(base_url)
        self.username = username
        self.password = password
        parsed = urlsplit(self.base_url)
        self._origin = f"{parsed.scheme}://{parsed.netloc}"
        token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        self._auth = f"Basic {token}"

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": self._auth,
            "Accept": "application/xml, text/calendar, text/vcard",
        }
        if extra:
            headers.update(extra)
        return headers

    def _dav_url(self, path: str) -> str:
        return f"{self.base_url}/remote.php/dav/{path.lstrip('/')}"

    def _addressbook_home(self) -> str:
        return self._dav_url(f"addressbooks/users/{quote(self.username, safe='')}/")

    def _calendar_home(self) -> str:
        return self._dav_url(f"calendars/users/{quote(self.username, safe='')}/")

    def _resolve_href(self, href: str) -> str:
        if href.startswith(("http://", "https://")):
            resolved = href
        elif href.startswith("/"):
            resolved = f"{self._origin}{href}"
        else:
            resolved = urljoin(self.base_url + "/", href)
        parsed = urlsplit(resolved)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin != self._origin or parsed.username or parsed.password:
            raise NextcloudError("Nextcloud returned a resource outside the configured server.")
        return resolved

    async def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> FetchResult:
        try:
            result = await self.fetcher.request(
                method, url, headers=self._headers(headers), content=body
            )
        except SecurityError as exc:
            raise NextcloudError(f"Nextcloud request blocked: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - transport failures
            raise NextcloudError(f"Nextcloud request failed: {exc}") from exc
        if result.status_code >= 400:
            raise NextcloudError(f"Nextcloud returned HTTP {result.status_code}.")
        return result

    async def _propfind(self, url: str) -> ET.Element:
        body = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav" '
            b'xmlns:cal="urn:ietf:params:xml:ns:caldav">'
            b"<d:prop><d:displayname/><d:resourcetype/>"
            b"<cal:supported-calendar-component-set/></d:prop></d:propfind>"
        )
        result = await self._request(
            "PROPFIND", url, body=body, headers={"Depth": "1", "Content-Type": "application/xml"}
        )
        try:
            return ET.fromstring(result.body)
        except ET.ParseError as exc:
            raise NextcloudError("Nextcloud returned invalid WebDAV XML.") from exc

    async def _report(self, url: str, body: str) -> ET.Element:
        result = await self._request(
            "REPORT",
            url,
            body=body.encode(),
            headers={"Depth": "1", "Content-Type": "application/xml"},
        )
        try:
            return ET.fromstring(result.body)
        except ET.ParseError as exc:
            raise NextcloudError("Nextcloud returned invalid WebDAV XML.") from exc

    @staticmethod
    def _responses(root: ET.Element) -> list[tuple[str, ET.Element]]:
        result: list[tuple[str, ET.Element]] = []
        for response in root.findall(f"{{{_DAV}}}response"):
            href = response.findtext(f"{{{_DAV}}}href") or ""
            prop = response.find(f"{{{_DAV}}}propstat/{{{_DAV}}}prop")
            if prop is None:
                prop = response.find(f"{{{_DAV}}}prop")
            if prop is not None:
                result.append((href, prop))
        return result

    async def list_addressbooks(self) -> list[dict[str, str]]:
        root = await self._propfind(self._addressbook_home())
        books: list[dict[str, str]] = []
        for href, prop in self._responses(root):
            resourcetype = prop.find(f"{{{_DAV}}}resourcetype")
            if resourcetype is None or resourcetype.find(f"{{{_CARD}}}addressbook") is None:
                continue
            name = (prop.findtext(f"{{{_DAV}}}displayname") or "").strip()
            if not name:
                name = href.rstrip("/").rsplit("/", 1)[-1]
            books.append({"href": href, "url": self._resolve_href(href), "name": name})
        return books

    async def list_calendars(self) -> list[dict[str, str]]:
        root = await self._propfind(self._calendar_home())
        calendars: list[dict[str, str]] = []
        for href, prop in self._responses(root):
            resourcetype = prop.find(f"{{{_DAV}}}resourcetype")
            if resourcetype is None or resourcetype.find(f"{{{_CAL}}}calendar") is None:
                continue
            components = prop.find(f"{{{_CAL}}}supported-calendar-component-set")
            if components is not None:
                names = {str(elem.get("name", "")).upper() for elem in components}
                if "VEVENT" not in names:
                    continue
            name = (prop.findtext(f"{{{_DAV}}}displayname") or "").strip()
            if not name:
                name = href.rstrip("/").rsplit("/", 1)[-1]
            calendars.append({"href": href, "url": self._resolve_href(href), "name": name})
        return calendars

    async def list_contacts(self, addressbook_url: str) -> list[dict[str, Any]]:
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<c:addressbook-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
            "<d:prop><d:getetag/><c:address-data/></d:prop></c:addressbook-query>"
        )
        root = await self._report(addressbook_url, body)
        contacts: list[dict[str, Any]] = []
        for href, prop in self._responses(root):
            data_element = prop.find(f"{{{_CARD}}}address-data")
            if data_element is None:
                continue
            data = "".join(data_element.itertext())
            if "BEGIN:VCARD" not in data:
                continue
            contact = parse_vcard(data)
            contact["href"] = href
            contact["url"] = self._resolve_href(href)
            contacts.append(contact)
        return contacts

    async def put_contact(
        self, addressbook_url: str, contact: dict[str, Any], *, href: str | None = None
    ) -> str:
        uid = str(contact.get("uid") or uuid.uuid4().hex)
        contact["uid"] = uid
        if not href:
            href = addressbook_url.rstrip("/") + "/" + quote(f"{uid}.vcf")
        result = await self._request(
            "PUT",
            self._resolve_href(href),
            body=contact_to_vcard(contact).encode("utf-8"),
            headers={"Content-Type": "text/vcard; charset=utf-8"},
        )
        if result.status_code not in {200, 201, 204}:
            raise NextcloudError(f"Nextcloud returned HTTP {result.status_code}.")
        return href

    async def delete_href(self, url: str) -> None:
        result = await self._request("DELETE", url)
        if result.status_code not in {200, 204, 404}:
            raise NextcloudError(f"Nextcloud returned HTTP {result.status_code}.")

    async def list_events(
        self,
        calendar_url: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        time_range = ""
        if start is not None and end is not None:
            time_range = f'<c:time-range start="{_ical_dt(start)}" end="{_ical_dt(end)}"/>'
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
            f'<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f"{time_range}</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>"
        )
        root = await self._report(calendar_url, body)
        events: list[dict[str, Any]] = []
        for href, prop in self._responses(root):
            data_element = prop.find(f"{{{_CAL}}}calendar-data")
            if data_element is None:
                continue
            data = "".join(data_element.itertext())
            for event in parse_ical_events(data):
                event["href"] = href
                event["url"] = self._resolve_href(href)
                event["calendar"] = calendar_url
                events.append(event)
        return events

    async def add_event(
        self,
        calendar_url: str,
        *,
        summary: str,
        start: datetime,
        end: datetime,
        description: str = "",
        remind_before_minutes: int | None = None,
    ) -> dict[str, str]:
        uid = uuid.uuid4().hex
        href = calendar_url.rstrip("/") + "/" + quote(f"{uid}.ics")
        body = build_event_ical(
            uid=uid,
            summary=summary,
            start=start,
            end=end,
            description=description,
            remind_before_minutes=remind_before_minutes,
        )
        result = await self._request(
            "PUT",
            href,
            body=body.encode("utf-8"),
            headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"},
        )
        if result.status_code not in {200, 201, 204}:
            raise NextcloudError(f"Nextcloud returned HTTP {result.status_code}.")
        return {"uid": uid, "href": href, "calendar": calendar_url}

    async def delete_event(self, calendar_url: str, uid: str) -> None:
        events = await self.list_events(calendar_url)
        match = next((event for event in events if str(event.get("uid", "")) == uid), None)
        if match is None:
            raise NextcloudError(f"Nextcloud event not found: {uid}")
        await self.delete_href(str(match["url"]))
