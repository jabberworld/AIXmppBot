"""Timezone resolution and prompt-friendly current-time formatting."""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.errors import ConfigError


def resolve_timezone(name: str | None) -> tzinfo:
    """Resolve an IANA timezone; empty means the server's local timezone."""
    value = (name or "").strip()
    if value:
        try:
            return ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(f"Unknown timezone: {value!r}") from exc
    return datetime.now().astimezone().tzinfo or UTC


def timezone_name(value: tzinfo) -> str:
    return getattr(value, "key", None) or str(value)


def format_current_time(now: datetime | None = None, tz: tzinfo | None = None) -> str:
    zone = tz or datetime.now().astimezone().tzinfo or UTC
    local = now.astimezone(zone) if now is not None else datetime.now(zone)
    utc = local.astimezone(UTC)
    offset = local.utcoffset()
    offset_text = ""
    if offset is not None:
        total = int(offset.total_seconds())
        sign = "+" if total >= 0 else "-"
        total = abs(total)
        offset_text = f", UTC{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"
    return (
        f"Current time: {local.strftime('%Y-%m-%d %H:%M')} "
        f"({timezone_name(zone)}{offset_text})\n"
        f"Current UTC: {utc.strftime('%Y-%m-%d %H:%M')}"
    )
