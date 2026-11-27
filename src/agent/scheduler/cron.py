"""Minimal five-field cron parser.

Supports ``*``, lists, ranges and steps. Fields are minute, hour, day of month,
month and day of week (0 = Sunday, 7 also accepted as Sunday). Names such as
``MON`` are intentionally not supported.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True)
class CronExpression:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool

    def matches(self, when: datetime) -> bool:
        if when.minute not in self.minutes or when.hour not in self.hours:
            return False
        if when.month not in self.months:
            return False
        dom_ok = when.day in self.days
        dow = (when.weekday() + 1) % 7
        dow_ok = dow in self.weekdays
        if not self.dom_wildcard and not self.dow_wildcard:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def next_after(self, when: datetime) -> datetime:
        current = _as_utc(when).replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = current + timedelta(days=366)
        while current <= limit:
            if self.matches(current):
                return current
            current += timedelta(minutes=1)
        raise ValueError("cron expression has no occurrence within a year")


def parse_cron(expression: str) -> CronExpression:
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("cron expression must have five fields")
    minutes = _parse_field(fields[0], 0, 59)
    hours = _parse_field(fields[1], 0, 23)
    days = _parse_field(fields[2], 1, 31)
    months = _parse_field(fields[3], 1, 12)
    weekdays = _parse_field(fields[4], 0, 7)
    weekdays = frozenset(0 if value == 7 else value for value in weekdays)
    return CronExpression(
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        dom_wildcard=fields[2].strip() == "*",
        dow_wildcard=fields[4].strip() == "*",
    )


def _parse_field(field: str, minimum: int, maximum: int) -> frozenset[int]:
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty cron field part")
        step = 1
        if "/" in part:
            base, _, raw_step = part.partition("/")
            step = int(raw_step)
            if step <= 0:
                raise ValueError("cron step must be positive")
        else:
            base = part
        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            raw_start, _, raw_end = base.partition("-")
            start, end = int(raw_start), int(raw_end)
        else:
            start = end = int(base)
        if start < minimum or end > maximum or start > end:
            raise ValueError(f"cron value out of range: {part}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def _as_utc(when: datetime) -> datetime:
    if when.tzinfo is None:
        return when.replace(tzinfo=UTC)
    return when.astimezone(UTC)
