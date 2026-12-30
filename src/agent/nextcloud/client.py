"""Minimal CardDAV and CalDAV client for Nextcloud."""

from __future__ import annotations

import base64
import json
import logging
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta
from datetime import timezone as _timezone
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urljoin, urlsplit, urlunsplit

from agent.errors import SecurityError
from agent.net.fetch import FetchResult
from agent.nextcloud.errors import NextcloudError
from agent.nextcloud.recurrence import zone_from_name

log = logging.getLogger(__name__)

_DAV = "DAV:"
_CARD = "urn:ietf:params:xml:ns:carddav"
_CAL = "urn:ietf:params:xml:ns:caldav"
_PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav" '
    b'xmlns:cal="urn:ietf:params:xml:ns:caldav">'
    b"<d:prop><d:displayname/><d:resourcetype/>"
    b"<cal:supported-calendar-component-set/></d:prop></d:propfind>"
)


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


def _display_path(url: str) -> str:
    """Return a safe path-only label for diagnostics (never query or userinfo)."""
    try:
        path = urlsplit(url).path or "/"
    except ValueError:
        return "/"
    return path[:300]


def _http_reason(status: int, body: bytes = b"") -> str:
    if status == 401 and b"CSRF check not passed" in body:
        return "csrf_rejected"
    if status == 401:
        return "auth_rejected"
    if status in {404, 405}:
        return "path_or_method"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "server_error"
    return "http_error"


def _http_error_message(
    method: str, path: str, status: int, auth_present: bool, reason: str = ""
) -> str:
    auth = "yes" if auth_present else "no"
    detail = (
        f"Nextcloud {method.upper()} {path} returned HTTP {status} "
        f"(Authorization header present: {auth})."
    )
    if reason == "csrf_rejected":
        detail += (
            " CSRF check not passed: the server treated this request as a "
            "browser session (a cookie was likely sent)."
        )
    elif status == 401:
        detail += (
            " The server rejected the credentials or requires re-authentication for this endpoint."
        )
    elif status in {404, 405}:
        detail += " The endpoint path or HTTP method may be wrong."
    elif status == 429:
        detail += " The server is rate limiting requests."
    elif status >= 500:
        detail += " The Nextcloud server reported an internal endpoint error."
    return detail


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


def _parse_datetime_info(value: str, params: dict[str, str]) -> dict[str, Any] | None:
    raw = value.strip()
    if not raw:
        return None
    fmt = "%Y%m%dT%H%M%S"
    tzid = params.get("TZID", "")
    try:
        if len(raw) == 8 and raw.isdigit():
            parsed_date = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
            tz = zone_from_name(tzid) if tzid else UTC
            local = datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=tz)
            return {
                "dt": local.astimezone(UTC),
                "local": local.strftime("%Y-%m-%dT%H:%M:%S"),
                "tzid": tzid or "UTC",
                "is_date": True,
                "date": parsed_date.isoformat(),
            }
        if raw.endswith("Z"):
            parsed = datetime.strptime(raw[:-1], fmt).replace(tzinfo=UTC)
            return {
                "dt": parsed,
                "local": parsed.strftime("%Y-%m-%dT%H:%M:%S"),
                "tzid": "UTC",
                "is_date": False,
                "date": parsed.date().isoformat(),
            }
        match = re.fullmatch(r"(\d{8}T\d{6})([+-])(\d{2})(\d{2})", raw)
        if match:
            sign = 1 if match.group(2) == "+" else -1
            offset = timedelta(hours=int(match.group(3)), minutes=int(match.group(4))) * sign
            parsed = datetime.strptime(match.group(1), fmt).replace(tzinfo=_timezone(offset))
            return {
                "dt": parsed.astimezone(UTC),
                "local": parsed.isoformat(),
                "tzid": "",
                "is_date": False,
                "date": parsed.date().isoformat(),
            }
        tz = zone_from_name(tzid) if tzid else UTC
        parsed = datetime.strptime(raw, fmt).replace(tzinfo=tz)
        return {
            "dt": parsed.astimezone(UTC),
            "local": parsed.strftime("%Y-%m-%dT%H:%M:%S") if tzid else parsed.isoformat(),
            "tzid": tzid or "UTC",
            "is_date": False,
            "date": parsed.date().isoformat(),
        }
    except (ValueError, NextcloudError):
        return None


def _parse_ical_datetime(value: str, params: dict[str, str]) -> datetime | None:
    info = _parse_datetime_info(value, params)
    return info["dt"] if info else None


def _date_only_anchor_local(value: str, params: dict[str, str], hour: int = 9) -> datetime | None:
    raw = value.strip()
    if len(raw) != 8 or not raw.isdigit():
        return None
    tzid = params.get("TZID", "")
    try:
        tz = zone_from_name(tzid) if tzid else UTC
        return datetime(int(raw[:4]), int(raw[4:6]), int(raw[6:8]), hour, 0, 0, tzinfo=tz)
    except (ValueError, NextcloudError):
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


def _parse_trigger(
    raw: str, anchor: datetime, params: dict[str, str] | None = None
) -> datetime | None:
    value = raw.strip()
    if not value:
        return None
    delta = _parse_duration(value)
    if delta is not None:
        return anchor + delta
    return _parse_ical_datetime(value, params or {})


def _parse_ical_components(text: str, component: str) -> list[dict[str, Any]]:
    components: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    alarm: dict[str, Any] | None = None
    in_alarm = False
    for line in _unfold(text):
        name, params, value = _split_prop(line)
        if name == "BEGIN" and value.upper() == component:
            current = {
                "uid": "",
                "summary": "",
                "description": "",
                "dtstart": "",
                "start_params": {},
                "dtend": "",
                "end_params": {},
                "due": "",
                "due_params": {},
                "status": "",
                "percent_complete": None,
                "completed": "",
                "priority": None,
                "rrule": "",
                "exdates": [],
                "rdates": [],
                "recurrence_id": "",
                "recurrence_id_params": {},
                "fallback_tzid": "",
                "alarms": [],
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
        if name == "END" and value.upper() == component:
            if current is not None:
                components.append(_finalize_component(current, component))
            current = None
            continue
        if current is None:
            continue
        if in_alarm and alarm is not None:
            if name == "TRIGGER":
                alarm["trigger"] = value.strip()
                alarm["params"] = params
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
        elif name == "DUE":
            current["due"] = value.strip()
            current["due_params"] = params
        elif name == "STATUS":
            current["status"] = value.strip().upper()
        elif name == "PERCENT-COMPLETE":
            try:
                current["percent_complete"] = int(value.strip())
            except ValueError:
                current["percent_complete"] = None
        elif name == "COMPLETED":
            current["completed"] = value.strip()
        elif name == "PRIORITY":
            try:
                current["priority"] = int(value.strip())
            except ValueError:
                current["priority"] = None
        elif name == "RRULE":
            current["rrule"] = value.strip()
        elif name in {"EXDATE", "RDATE"}:
            key = "exdates" if name == "EXDATE" else "rdates"
            for item in value.split(","):
                if item.strip():
                    current[key].append((item.strip(), params))
        elif name == "RECURRENCE-ID":
            current["recurrence_id"] = value.strip()
            current["recurrence_id_params"] = params
        elif name == "X-AIXMPPBOT-TZID":
            current["fallback_tzid"] = value.strip()
    return components


def _finalize_component(raw: dict[str, Any], component: str) -> dict[str, Any]:
    start_info = _parse_datetime_info(str(raw.get("dtstart", "")), raw.get("start_params", {}))
    due_params = dict(raw.get("due_params", {}))
    fallback_tzid = str(raw.get("fallback_tzid", "") or "")
    if fallback_tzid and "TZID" not in due_params:
        due_params["TZID"] = fallback_tzid
    due_info = _parse_datetime_info(str(raw.get("due", "")), due_params)
    due_anchor: datetime | None = None
    if due_info:
        if due_info["is_date"]:
            anchor = _date_only_anchor_local(str(raw.get("due", "")), due_params)
            due_anchor = anchor.astimezone(UTC) if anchor else due_info["dt"]
        else:
            due_anchor = due_info["dt"]
    start_dt = start_info["dt"] if start_info else None
    if component == "VTODO" and start_dt is None and due_anchor is not None:
        start_dt = due_anchor
        if due_info and due_info["is_date"]:
            anchor = _date_only_anchor_local(str(raw.get("due", "")), due_params)
            if anchor:
                start_info = {
                    "dt": anchor.astimezone(UTC),
                    "local": anchor.strftime("%Y-%m-%dT%H:%M:%S"),
                    "tzid": due_info["tzid"],
                    "is_date": True,
                    "date": due_info["date"],
                }
        elif due_info:
            start_info = {**due_info}
    if start_dt is None:
        start_dt = datetime.now(UTC)
    if component == "VEVENT":
        end_dt = _parse_ical_datetime(str(raw.get("dtend", "")), raw.get("end_params", {}))
        if end_dt is None:
            end_dt = start_dt + timedelta(hours=1)
    else:
        end_dt = due_anchor or start_dt + timedelta(hours=1)
    if due_anchor is None:
        due_anchor = start_dt
    if not start_info:
        start_info = {
            "dt": start_dt,
            "local": start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
            "tzid": "UTC",
            "is_date": False,
            "date": start_dt.date().isoformat(),
        }
    anchor = due_anchor if component == "VTODO" else start_dt
    reminders: list[str] = []
    for alarm in raw.get("alarms", []):
        trigger = _parse_trigger(str(alarm.get("trigger", "")), anchor, alarm.get("params", {}))
        if trigger is not None:
            reminders.append(trigger.isoformat())
    exdates: list[str] = []
    exdate_dates: list[str] = []
    for item_value, item_params in raw.get("exdates", []):
        info = _parse_datetime_info(item_value, item_params)
        if info:
            if info["is_date"]:
                exdate_dates.append(str(info["date"]))
            else:
                exdates.append(info["dt"].isoformat())
    rdates: list[str] = []
    for item_value, item_params in raw.get("rdates", []):
        info = _parse_datetime_info(item_value, item_params)
        if info:
            rdates.append(info["dt"].isoformat())
    recurrence_id = ""
    if raw.get("recurrence_id"):
        rec_info = _parse_datetime_info(
            str(raw["recurrence_id"]), raw.get("recurrence_id_params", {})
        )
        if rec_info:
            recurrence_id = rec_info["dt"].isoformat()
    result: dict[str, Any] = {
        "component": component,
        "uid": str(raw.get("uid", "") or uuid.uuid4().hex),
        "summary": str(raw.get("summary", "")),
        "description": str(raw.get("description", "")),
        "start": start_dt.isoformat(),
        "start_local": str(start_info["local"]),
        "start_tzid": str(start_info["tzid"]),
        "start_is_date": bool(start_info["is_date"]),
        "end": end_dt.isoformat(),
        "due": str(
            due_info["date"]
            if due_info and due_info["is_date"]
            else (due_info["dt"].isoformat() if due_info else "")
        ),
        "due_anchor": due_anchor.isoformat(),
        "due_local": str(due_info["local"]) if due_info else "",
        "due_tzid": str(due_info["tzid"]) if due_info else "",
        "due_is_date": bool(due_info and due_info["is_date"]),
        "reminders": reminders,
        "alarms": raw.get("alarms", []),
        "recurring": bool(raw.get("rrule")),
        "rrule": str(raw.get("rrule", "")),
        "exdates": exdates,
        "exdate_dates": exdate_dates,
        "rdates": rdates,
        "recurrence_id": recurrence_id,
        "status": str(raw.get("status", "")),
        "percent_complete": raw.get("percent_complete"),
        "completed": str(raw.get("completed", "")),
        "priority": raw.get("priority"),
    }
    return result


def compute_reminder_times(alarms: list[dict[str, Any]], anchor: datetime) -> list[str]:
    reminders: list[str] = []
    for alarm in alarms:
        trigger = _parse_trigger(str(alarm.get("trigger", "")), anchor, alarm.get("params", {}))
        if trigger is not None:
            reminders.append(trigger.isoformat())
    return reminders


def parse_ical_events(text: str) -> list[dict[str, Any]]:
    return _parse_ical_components(text, "VEVENT")


def parse_ical_todos(text: str) -> list[dict[str, Any]]:
    return _parse_ical_components(text, "VTODO")


def _format_dt_property(name: str, value: datetime, timezone_name: str) -> str:
    if timezone_name:
        zone = zone_from_name(timezone_name)
        local = value.astimezone(zone)
        return f"{name};TZID={timezone_name}:{local.strftime('%Y%m%dT%H%M%S')}"
    return f"{name}:{_ical_dt(value)}"


def build_event_ical(
    *,
    uid: str,
    summary: str,
    start: datetime,
    end: datetime,
    description: str = "",
    remind_before_minutes: int | None = None,
    rrule: str = "",
    timezone: str = "",
) -> str:
    now = datetime.now(UTC)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//AIXmppBot//Nextcloud//EN",
        "BEGIN:VEVENT",
        f"UID:{_escape_text(uid)}",
        f"DTSTAMP:{_ical_dt(now)}",
        _format_dt_property("DTSTART", start, timezone),
        _format_dt_property("DTEND", end, timezone),
        f"SUMMARY:{_escape_text(summary)}",
    ]
    if description:
        lines.append(f"DESCRIPTION:{_escape_text(description)}")
    if rrule:
        lines.append(f"RRULE:{rrule}")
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


def build_task_ical(
    *,
    uid: str,
    summary: str,
    due: datetime | date,
    description: str = "",
    priority: int | None = None,
    remind_before_minutes: int | None = None,
    alarm_trigger: str | None = None,
    status: str = "",
    percent_complete: int | None = None,
    completed: datetime | None = None,
    rrule: str = "",
    timezone: str = "",
    due_is_date: bool = False,
) -> str:
    now = datetime.now(UTC)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//AIXmppBot//Nextcloud//EN",
        "BEGIN:VTODO",
        f"UID:{_escape_text(uid)}",
        f"DTSTAMP:{_ical_dt(now)}",
        f"SUMMARY:{_escape_text(summary)}",
    ]
    if isinstance(due, date) and not isinstance(due, datetime) or due_is_date:
        due_date = due if isinstance(due, date) and not isinstance(due, datetime) else due.date()
        lines.append(f"DUE;VALUE=DATE:{due_date.strftime('%Y%m%d')}")
        if timezone:
            lines.append(f"X-AIXMPPBOT-TZID:{timezone}")
    else:
        assert isinstance(due, datetime)
        lines.append(_format_dt_property("DUE", due, timezone))
    if description:
        lines.append(f"DESCRIPTION:{_escape_text(description)}")
    if priority is not None:
        lines.append(f"PRIORITY:{max(0, min(9, priority))}")
    if status:
        lines.append(f"STATUS:{status.upper()}")
    if percent_complete is not None:
        lines.append(f"PERCENT-COMPLETE:{max(0, min(100, percent_complete))}")
    if completed is not None:
        lines.append(f"COMPLETED:{_ical_dt(completed)}")
    if rrule:
        lines.append(f"RRULE:{rrule}")
    trigger = alarm_trigger
    if trigger is None and remind_before_minutes is not None and remind_before_minutes > 0:
        trigger = f"-PT{remind_before_minutes}M"
    if trigger and status.upper() != "COMPLETED":
        lines.extend(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                "DESCRIPTION:Reminder",
                f"TRIGGER:{trigger}",
                "END:VALARM",
            ]
        )
    lines.extend(["END:VTODO", "END:VCALENDAR"])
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
        return self._dav_url(f"calendars/{quote(self.username, safe='')}/")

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

    def _request_headers(self, extra: dict[str, str] | None = None) -> tuple[dict[str, str], bool]:
        request_headers = self._headers(extra)
        auth_present = any(
            key.lower() == "authorization" and bool(value) for key, value in request_headers.items()
        )
        return request_headers, auth_present

    async def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> FetchResult:
        path = _display_path(url)
        request_headers, auth_present = self._request_headers(headers)
        try:
            result = await self.fetcher.request(method, url, headers=request_headers, content=body)
        except SecurityError as exc:
            log.debug(
                "Nextcloud %s %s blocked (auth_header_present=%s)",
                method.upper(),
                path,
                auth_present,
            )
            raise NextcloudError(
                f"Nextcloud {method.upper()} {path} request blocked: {exc}",
                method=method.upper(),
                path=path,
                auth_header_present=auth_present,
                http_diagnostic=True,
            ) from exc
        except Exception as exc:  # noqa: BLE001 - transport failures
            log.debug(
                "Nextcloud %s %s failed (auth_header_present=%s): %s",
                method.upper(),
                path,
                auth_present,
                type(exc).__name__,
            )
            raise NextcloudError(
                f"Nextcloud {method.upper()} {path} request failed: {type(exc).__name__}",
                method=method.upper(),
                path=path,
                auth_header_present=auth_present,
                http_diagnostic=True,
            ) from exc
        log.debug(
            "Nextcloud %s %s -> HTTP %s (auth_header_present=%s)",
            method.upper(),
            path,
            result.status_code,
            auth_present,
        )
        if result.status_code >= 400:
            reason = _http_reason(result.status_code, result.body)
            raise NextcloudError(
                _http_error_message(method, path, result.status_code, auth_present, reason),
                status_code=result.status_code,
                method=method.upper(),
                path=path,
                auth_header_present=auth_present,
                reason=reason,
                http_diagnostic=True,
            )
        return result

    async def _probe(
        self,
        layer: str,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        path = _display_path(url)
        request_headers, auth_present = self._request_headers(headers)
        try:
            result = await self.fetcher.request(method, url, headers=request_headers, content=body)
        except SecurityError as exc:
            log.debug(
                "Nextcloud doctor %s %s %s blocked (auth_header_present=%s)",
                layer,
                method.upper(),
                path,
                auth_present,
            )
            return {
                "layer": layer,
                "method": method.upper(),
                "path": path,
                "status": 0,
                "ok": False,
                "auth_header_present": auth_present,
                "error": f"request blocked: {type(exc).__name__}",
            }
        except Exception as exc:  # noqa: BLE001 - probe must not abort other layers
            log.debug(
                "Nextcloud doctor %s %s %s failed (auth_header_present=%s): %s",
                layer,
                method.upper(),
                path,
                auth_present,
                type(exc).__name__,
            )
            return {
                "layer": layer,
                "method": method.upper(),
                "path": path,
                "status": 0,
                "ok": False,
                "auth_header_present": auth_present,
                "error": f"request failed: {type(exc).__name__}",
            }
        ok = 200 <= result.status_code < 300
        log.debug(
            "Nextcloud doctor %s %s %s -> HTTP %s (auth_header_present=%s)",
            layer,
            method.upper(),
            path,
            result.status_code,
            auth_present,
        )
        entry: dict[str, Any] = {
            "layer": layer,
            "method": method.upper(),
            "path": path,
            "status": result.status_code,
            "ok": ok,
            "auth_header_present": auth_present,
        }
        if not ok:
            reason = _http_reason(result.status_code, result.body)
            entry["reason"] = reason
            entry["error"] = _http_error_message(
                method, path, result.status_code, auth_present, reason
            )
        return entry

    def _ocs_url(self, path: str) -> str:
        return f"{self.base_url}/ocs/v2.php/{path.lstrip('/')}"

    async def check_credentials(self) -> dict[str, Any]:
        """Stateless credential probe through the OCS cloud/user endpoint."""
        url = self._ocs_url("cloud/user?format=json")
        headers = {"Accept": "application/json", "OCS-APIRequest": "true"}
        try:
            result = await self._request("GET", url, headers=headers)
        except NextcloudError as exc:
            if exc.status_code in {404, 405}:
                # Older/non-standard installations may lack OCS; fall back to DAV discovery.
                return {"ok": True, "skipped": True}
            raise
        if result.body.strip():
            try:
                payload = json.loads(result.body.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                ocs_value = payload.get("ocs")
                ocs: dict[str, Any] = ocs_value if isinstance(ocs_value, dict) else {}
                meta_value = ocs.get("meta")
                meta: dict[str, Any] = meta_value if isinstance(meta_value, dict) else {}
                code = meta.get("statuscode")
                if code is not None and int(code) not in {100, 200}:
                    raise NextcloudError(
                        "Nextcloud OCS user endpoint rejected the credentials.",
                        status_code=401,
                        method="GET",
                        path=_display_path(url),
                        auth_header_present=True,
                        reason="auth_rejected",
                        http_diagnostic=True,
                    )
        return {"ok": True}

    async def doctor_checks(self) -> list[dict[str, Any]]:
        """Probe each Nextcloud layer independently without raising."""
        user = quote(self.username, safe="")
        dav_xml = {"Depth": "0", "Content-Type": "application/xml"}
        collections = {"Depth": "1", "Content-Type": "application/xml"}
        return [
            await self._probe("status.php", "GET", f"{self.base_url}/status.php"),
            await self._probe(
                "ocs_user",
                "GET",
                self._ocs_url("cloud/user?format=json"),
                headers={"Accept": "application/json", "OCS-APIRequest": "true"},
            ),
            await self._probe(
                "notes",
                "GET",
                self._notes_url("notes") + "?exclude=content&chunkSize=1",
            ),
            await self._probe(
                "dav_principals",
                "PROPFIND",
                self._dav_url(f"principals/users/{user}/"),
                body=_PROPFIND_BODY,
                headers=dav_xml,
            ),
            await self._probe(
                "carddav",
                "PROPFIND",
                self._addressbook_home(),
                body=_PROPFIND_BODY,
                headers=collections,
            ),
            await self._probe(
                "caldav",
                "PROPFIND",
                self._calendar_home(),
                body=_PROPFIND_BODY,
                headers=collections,
            ),
        ]

    async def probe_notes(self) -> dict[str, Any]:
        return await self._probe(
            "notes",
            "GET",
            self._notes_url("notes") + "?exclude=content&chunkSize=1",
        )

    async def _propfind(self, url: str) -> ET.Element:
        result = await self._request(
            "PROPFIND",
            url,
            body=_PROPFIND_BODY,
            headers={"Depth": "1", "Content-Type": "application/xml"},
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

    async def list_calendars(self) -> list[dict[str, Any]]:
        root = await self._propfind(self._calendar_home())
        calendars: list[dict[str, Any]] = []
        for href, prop in self._responses(root):
            resourcetype = prop.find(f"{{{_DAV}}}resourcetype")
            if resourcetype is None or resourcetype.find(f"{{{_CAL}}}calendar") is None:
                continue
            components = prop.find(f"{{{_CAL}}}supported-calendar-component-set")
            names: set[str] = set()
            if components is not None:
                names = {str(elem.get("name", "")).upper() for elem in components}
            if not names:
                names = {"VEVENT"}
            name = (prop.findtext(f"{{{_DAV}}}displayname") or "").strip()
            if not name:
                name = href.rstrip("/").rsplit("/", 1)[-1]
            calendars.append(
                {
                    "href": href,
                    "url": self._resolve_href(href),
                    "name": name,
                    "components": sorted(names),
                }
            )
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
        rrule: str = "",
        timezone: str = "",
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
            rrule=rrule,
            timezone=timezone,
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

    async def list_tasks(self, calendar_url: str) -> list[dict[str, Any]]:
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
            '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VTODO"/>'
            "</c:comp-filter></c:filter></c:calendar-query>"
        )
        root = await self._report(calendar_url, body)
        tasks: list[dict[str, Any]] = []
        for href, prop in self._responses(root):
            data_element = prop.find(f"{{{_CAL}}}calendar-data")
            if data_element is None:
                continue
            data = "".join(data_element.itertext())
            for task in parse_ical_todos(data):
                task["href"] = href
                task["url"] = self._resolve_href(href)
                task["calendar"] = calendar_url
                tasks.append(task)
        return tasks

    async def add_task(
        self,
        calendar_url: str,
        *,
        summary: str,
        due: datetime | date,
        description: str = "",
        priority: int | None = None,
        remind_before_minutes: int | None = None,
        rrule: str = "",
        timezone: str = "",
        due_is_date: bool = False,
    ) -> dict[str, str]:
        uid = uuid.uuid4().hex
        href = calendar_url.rstrip("/") + "/" + quote(f"{uid}.ics")
        body = build_task_ical(
            uid=uid,
            summary=summary,
            due=due,
            description=description,
            priority=priority,
            remind_before_minutes=remind_before_minutes,
            rrule=rrule,
            timezone=timezone,
            due_is_date=due_is_date,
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

    async def put_calendar_ics(self, url: str, ics: str) -> None:
        result = await self._request(
            "PUT",
            url,
            body=ics.encode("utf-8"),
            headers={"Content-Type": "text/calendar; charset=utf-8"},
        )
        if result.status_code not in {200, 201, 204}:
            raise NextcloudError(f"Nextcloud returned HTTP {result.status_code}.")

    async def delete_task(self, calendar_url: str, uid: str) -> None:
        tasks = await self.list_tasks(calendar_url)
        match = next((task for task in tasks if str(task.get("uid", "")) == uid), None)
        if match is None:
            raise NextcloudError(f"Nextcloud task not found: {uid}")
        await self.delete_href(str(match["url"]))

    # -- Nextcloud Notes REST API (v1) ------------------------------------

    def _notes_url(self, path: str = "") -> str:
        return f"{self.base_url}/index.php/apps/notes/api/v1/{path.lstrip('/')}"

    async def _notes_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[Any, dict[str, str]]:
        request_headers = {"Accept": "application/json", **(headers or {})}
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        result = await self._request(
            method, self._notes_url(path), body=body, headers=request_headers
        )
        if not result.body.strip():
            return None, {key.lower(): value for key, value in result.headers.items()}
        try:
            data = json.loads(result.body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise NextcloudError("Nextcloud Notes returned invalid JSON.") from exc
        return data, {key.lower(): value for key, value in result.headers.items()}

    async def list_notes(
        self,
        *,
        category: str = "",
        exclude_content: bool = True,
        chunk_size: int = 0,
        chunk_cursor: str = "",
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        params: list[tuple[str, str]] = []
        if category:
            params.append(("category", category))
        if exclude_content:
            params.append(("exclude", "content"))
        if chunk_size > 0:
            params.append(("chunkSize", str(chunk_size)))
        if chunk_cursor:
            params.append(("chunkCursor", chunk_cursor))
        path = "notes"
        if params:
            path += "?" + urlencode(params)
        data, headers = await self._notes_json("GET", path)
        if not isinstance(data, list):
            raise NextcloudError("Nextcloud Notes returned an invalid list.")
        notes = [item for item in data if isinstance(item, dict)]
        return notes, headers

    async def get_note(self, note_id: int) -> dict[str, Any]:
        data, _ = await self._notes_json("GET", f"notes/{note_id}")
        if not isinstance(data, dict):
            raise NextcloudError("Nextcloud Notes returned an invalid note.")
        return data

    async def create_note(self, fields: dict[str, Any]) -> dict[str, Any]:
        data, _ = await self._notes_json("POST", "notes", payload=fields)
        if not isinstance(data, dict):
            raise NextcloudError("Nextcloud Notes returned an invalid note.")
        return data

    async def update_note(
        self, note_id: int, fields: dict[str, Any], *, etag: str = ""
    ) -> dict[str, Any]:
        headers = {"If-Match": etag} if etag else None
        data, _ = await self._notes_json("PUT", f"notes/{note_id}", payload=fields, headers=headers)
        if not isinstance(data, dict):
            raise NextcloudError("Nextcloud Notes returned an invalid note.")
        return data

    async def delete_note(self, note_id: int) -> None:
        await self._notes_json("DELETE", f"notes/{note_id}")
