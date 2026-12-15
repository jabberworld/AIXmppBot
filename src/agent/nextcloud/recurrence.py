"""Small RFC 5545 recurrence engine for Nextcloud events and tasks."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.nextcloud.errors import NextcloudError

_WEEKDAYS = {
    "MO": 0,
    "TU": 1,
    "WE": 2,
    "TH": 3,
    "FR": 4,
    "SA": 5,
    "SU": 6,
}
_BYDAY_RE = re.compile(r"^([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)$")


@dataclass(frozen=True)
class RecurrenceRule:
    freq: str
    interval: int = 1
    count: int | None = None
    until: datetime | None = None
    byday: tuple[tuple[int | None, int], ...] = ()
    bymonthday: tuple[int, ...] = ()
    bymonth: tuple[int, ...] = ()
    wkst: int = 0


def _parse_int(value: str, label: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise NextcloudError(f"Invalid RRULE {label}: {value!r}") from exc


def parse_rrule(value: str) -> RecurrenceRule:
    text = value.strip()
    if text.upper().startswith("RRULE:"):
        text = text[6:]
    if not text:
        raise NextcloudError("RRULE is empty.")
    parts: dict[str, str] = {}
    for chunk in text.split(";"):
        if not chunk.strip():
            continue
        key, sep, val = chunk.partition("=")
        if not sep:
            raise NextcloudError(f"Invalid RRULE part: {chunk!r}")
        key = key.strip().upper()
        if key in parts:
            raise NextcloudError(f"Duplicate RRULE part: {key}")
        parts[key] = val.strip().upper()
    allowed = {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "BYMONTHDAY", "BYMONTH", "WKST"}
    unknown = set(parts) - allowed
    if unknown:
        raise NextcloudError(f"Unsupported RRULE part(s): {', '.join(sorted(unknown))}")
    freq = parts.get("FREQ", "")
    if freq not in {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}:
        raise NextcloudError("RRULE FREQ must be DAILY, WEEKLY, MONTHLY or YEARLY.")
    interval = _parse_int(parts.get("INTERVAL", "1") or "1", "INTERVAL")
    if interval < 1:
        raise NextcloudError("RRULE INTERVAL must be positive.")
    count = None
    if "COUNT" in parts:
        count = _parse_int(parts["COUNT"], "COUNT")
        if count < 1:
            raise NextcloudError("RRULE COUNT must be positive.")
    until = None
    if "UNTIL" in parts:
        until = _parse_until(parts["UNTIL"])
    if count is not None and until is not None:
        raise NextcloudError("RRULE cannot contain both COUNT and UNTIL.")
    byday: list[tuple[int | None, int]] = []
    if "BYDAY" in parts:
        for token in parts["BYDAY"].split(","):
            match = _BYDAY_RE.fullmatch(token.strip())
            if not match:
                raise NextcloudError(f"Invalid RRULE BYDAY token: {token!r}")
            ordinal_text, weekday = match.groups()
            ordinal = int(ordinal_text) if ordinal_text else None
            if ordinal == 0 or (ordinal is not None and abs(ordinal) > 53):
                raise NextcloudError(f"Invalid RRULE BYDAY ordinal: {token!r}")
            if ordinal is not None and freq not in {"MONTHLY", "YEARLY"}:
                raise NextcloudError("Ordinal BYDAY is only supported with MONTHLY or YEARLY.")
            byday.append((ordinal, _WEEKDAYS[weekday]))
    bymonthday: list[int] = []
    if "BYMONTHDAY" in parts:
        for token in parts["BYMONTHDAY"].split(","):
            try:
                day = int(token)
            except ValueError as exc:
                raise NextcloudError(f"Invalid RRULE BYMONTHDAY: {token!r}") from exc
            if day == 0 or not (-31 <= day <= 31):
                raise NextcloudError("RRULE BYMONTHDAY must be between -31 and 31, not zero.")
            bymonthday.append(day)
    bymonth: list[int] = []
    if "BYMONTH" in parts:
        for token in parts["BYMONTH"].split(","):
            try:
                month = int(token)
            except ValueError as exc:
                raise NextcloudError(f"Invalid RRULE BYMONTH: {token!r}") from exc
            if not (1 <= month <= 12):
                raise NextcloudError("RRULE BYMONTH must be between 1 and 12.")
            bymonth.append(month)
    wkst_text = parts.get("WKST", "MO")
    if wkst_text not in _WEEKDAYS:
        raise NextcloudError(f"Invalid RRULE WKST: {wkst_text!r}")
    return RecurrenceRule(
        freq=freq,
        interval=interval,
        count=count,
        until=until,
        byday=tuple(byday),
        bymonthday=tuple(bymonthday),
        bymonth=tuple(bymonth),
        wkst=_WEEKDAYS[wkst_text],
    )


def _parse_until(value: str) -> datetime:
    raw = value.strip()
    if not raw:
        raise NextcloudError("RRULE UNTIL is empty.")
    try:
        if re.fullmatch(r"\d{8}", raw):
            parsed_date = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
            return datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC)
        if re.fullmatch(r"\d{8}T\d{6}Z", raw):
            return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        if raw.endswith("Z"):
            return datetime.fromisoformat(raw[:-1] + "+00:00").astimezone(UTC)
        parsed = datetime.fromisoformat(raw)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except ValueError as exc:
        raise NextcloudError(f"Invalid RRULE UNTIL: {value!r}") from exc


def zone_from_name(name: str) -> tzinfo:
    text = name.strip()
    if not text or text.upper() == "UTC":
        return UTC
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise NextcloudError(f"Unknown timezone: {name!r}") from exc


def expand_rrule(
    start: datetime,
    rule: RecurrenceRule,
    *,
    end: datetime,
    from_dt: datetime | None = None,
    max_occurrences: int = 1000,
) -> list[datetime]:
    """Expand RRULE occurrences in [start, end], keeping start's timezone."""
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    from_utc = None
    if from_dt is not None:
        from_utc = (
            from_dt.replace(tzinfo=UTC) if from_dt.tzinfo is None else from_dt.astimezone(UTC)
        )
    tz = start.tzinfo
    assert tz is not None
    local_start = start.astimezone(tz)
    results: list[datetime] = []
    count = 0

    def consider(candidate: datetime) -> bool:
        nonlocal count
        aware = candidate.replace(tzinfo=tz)
        aware_utc = aware.astimezone(UTC)
        if aware_utc < local_start.astimezone(UTC):
            return True
        if rule.until is not None and aware_utc > rule.until:
            return False
        if from_utc is not None and aware_utc < from_utc:
            if rule.count is not None:
                count += 1
                if count >= rule.count:
                    return False
            return True
        if rule.count is not None and count >= rule.count:
            return False
        if aware_utc > end:
            return False
        if rule.bymonth and aware.month not in rule.bymonth:
            return True
        if rule.bymonthday and not _matches_monthday(aware, rule.bymonthday):
            return True
        if rule.byday and not _matches_byday(aware, rule.byday, rule.freq):
            return True
        results.append(aware_utc)
        count += 1
        return len(results) < max_occurrences

    if rule.freq == "DAILY":
        current = local_start
        while True:
            if not consider(current):
                break
            current = current + timedelta(days=rule.interval)
            if current.astimezone(UTC) > end or (
                rule.until is not None and current.astimezone(UTC) > rule.until
            ):
                break
    elif rule.freq == "WEEKLY":
        weekdays = [weekday for _ordinal, weekday in rule.byday] or [local_start.weekday()]
        current_week = local_start.date() - timedelta(days=(local_start.weekday() - rule.wkst) % 7)
        while True:
            for offset in range(7):
                day = current_week + timedelta(days=offset)
                if day.weekday() not in weekdays:
                    continue
                candidate = datetime(
                    day.year,
                    day.month,
                    day.day,
                    local_start.hour,
                    local_start.minute,
                    local_start.second,
                )
                if not consider(candidate):
                    return results
            current_week = current_week + timedelta(weeks=rule.interval)
            probe = datetime(
                current_week.year, current_week.month, current_week.day, tzinfo=tz
            ).astimezone(UTC)
            if probe > end or (rule.until is not None and probe > rule.until):
                break
    elif rule.freq == "MONTHLY":
        year, month = local_start.year, local_start.month
        while True:
            candidates = _month_candidates(
                year, month, local_start, rule.byday, rule.bymonthday, rule.bymonth
            )
            for candidate in candidates:
                if not consider(candidate):
                    return results
            month += rule.interval
            year += (month - 1) // 12
            month = (month - 1) % 12 + 1
            if datetime(year, month, 1, tzinfo=tz).astimezone(UTC) > end:
                break
            if (
                rule.until is not None
                and datetime(year, month, 1, tzinfo=tz).astimezone(UTC) > rule.until
            ):
                break
    else:  # YEARLY
        year = local_start.year
        while True:
            months = rule.bymonth or (local_start.month,)
            for month in months:
                candidates = _month_candidates(
                    year, month, local_start, rule.byday, rule.bymonthday, ()
                )
                for candidate in candidates:
                    if not consider(candidate):
                        return results
            year += rule.interval
            if datetime(year, 1, 1, tzinfo=tz).astimezone(UTC) > end:
                break
            if (
                rule.until is not None
                and datetime(year, 1, 1, tzinfo=tz).astimezone(UTC) > rule.until
            ):
                break
    return results


def _matches_monthday(value: datetime, days: tuple[int, ...]) -> bool:
    last = calendar.monthrange(value.year, value.month)[1]
    for day in days:
        resolved = day if day > 0 else last + day + 1
        if value.day == resolved:
            return True
    return False


def _matches_byday(value: datetime, byday: tuple[tuple[int | None, int], ...], freq: str) -> bool:
    for ordinal, weekday in byday:
        if value.weekday() != weekday:
            continue
        if ordinal is None:
            return True
        if freq == "MONTHLY":
            days = _weekday_days_in_month(value.year, value.month, weekday)
            if ordinal > 0 and value.day == days[ordinal - 1]:
                return True
            if ordinal < 0 and value.day == days[ordinal]:
                return True
        elif freq == "YEARLY":
            if value.day == _month_ordinal_day(value.year, value.month, weekday, ordinal):
                return True
    return False


def _weekday_days_in_month(year: int, month: int, weekday: int) -> list[int]:
    days: list[int] = []
    for day in range(1, calendar.monthrange(year, month)[1] + 1):
        if date(year, month, day).weekday() == weekday:
            days.append(day)
    return days


def _month_ordinal_day(year: int, month: int, weekday: int, ordinal: int) -> int | None:
    days = _weekday_days_in_month(year, month, weekday)
    try:
        return days[ordinal - 1] if ordinal > 0 else days[ordinal]
    except IndexError:
        return None


def _month_candidates(
    year: int,
    month: int,
    start: datetime,
    byday: tuple[tuple[int | None, int], ...],
    bymonthday: tuple[int, ...],
    bymonth: tuple[int, ...],
) -> list[datetime]:
    if bymonth and month not in bymonth:
        return []
    last = calendar.monthrange(year, month)[1]
    day_sets: list[set[int]] = []
    if bymonthday:
        resolved: set[int] = set()
        for day in bymonthday:
            actual = day if day > 0 else last + day + 1
            if 1 <= actual <= last:
                resolved.add(actual)
        day_sets.append(resolved)
    if byday:
        resolved = set()
        for ordinal, weekday in byday:
            weekday_days = _weekday_days_in_month(year, month, weekday)
            if ordinal is None:
                resolved.update(weekday_days)
            elif ordinal > 0 and ordinal <= len(weekday_days):
                resolved.add(weekday_days[ordinal - 1])
            elif ordinal < 0 and abs(ordinal) <= len(weekday_days):
                resolved.add(weekday_days[ordinal])
        day_sets.append(resolved)
    if not day_sets:
        if start.day <= last:
            day_sets.append({start.day})
        else:
            return []
    days = set.intersection(*day_sets)
    return [
        datetime(year, month, day, start.hour, start.minute, start.second) for day in sorted(days)
    ]
