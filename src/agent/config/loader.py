"""Configuration loader with ``${ENV_VAR}`` expansion.

Precedence (highest first):
1. Process environment variables.
2. Values from a ``.env`` file next to the config (loaded, but never committed).
3. Literal values in the TOML file.

Expansion supports ``${VAR}`` and ``${VAR:-default}``. Unknown variables without
a default raise :class:`ConfigError` so misconfiguration fails loudly at startup.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agent.config.models import AppConfig
from agent.errors import ConfigError
from agent.timeutil import resolve_timezone

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def load_dotenv(path: Path, *, override: bool = False) -> None:
    """Load ``KEY=VALUE`` pairs from *path* into ``os.environ``.

    Minimal parser: ignores blank lines and ``#`` comments, strips optional
    surrounding quotes. Does not support multi-line values.
    """
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if override or key not in os.environ:
            os.environ[key] = value


def expand_env(value: Any, *, source: str = "<config>") -> Any:
    """Recursively expand ``${VAR}`` references in strings, lists and dicts."""
    if isinstance(value, str):
        return _expand_string(value, source=source)
    if isinstance(value, list):
        return [expand_env(item, source=source) for item in value]
    if isinstance(value, dict):
        return {key: expand_env(item, source=source) for key, item in value.items()}
    return value


def _expand_string(value: str, *, source: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        default = match.group(2)
        if name in os.environ:
            return os.environ[name]
        if default is not None:
            return default
        raise ConfigError(
            f"Environment variable '{name}' referenced in {source} is not set and has no default."
        )

    return _ENV_PATTERN.sub(_replace, value)


def load_config(path: str | Path, *, load_env_file: bool = True) -> AppConfig:
    """Parse, expand and validate a TOML configuration file."""
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"Configuration file not found: {config_path}")

    if load_env_file:
        load_dotenv(config_path.parent / ".env")
        load_dotenv(Path.cwd() / ".env")

    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {config_path}: {exc}") from exc

    expanded = expand_env(raw, source=str(config_path))
    security_raw = expanded.get("security")
    if isinstance(security_raw, dict) and "auto_authorize_subscriptions" in security_raw:
        raise ConfigError(
            "security.auto_authorize_subscriptions was removed; use "
            'subscription_policy = "approve_allowed" | "ignore" | "reject_all".'
        )
    try:
        return AppConfig.model_validate(expanded)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {config_path}:\n{exc}") from exc


def validate_config(path: str | Path) -> AppConfig:
    """Load and cross-validate a config, raising :class:`ConfigError` on issues."""
    config = load_config(path)
    _cross_validate(config)
    return config


def _cross_validate(config: AppConfig) -> None:
    xmpp = config.xmpp
    if xmpp.mode == "c2s":
        if not xmpp.jid or not xmpp.password:
            raise ConfigError("xmpp.mode=c2s requires both 'jid' and 'password'.")
        if config.security.require_tls and not xmpp.starttls:
            raise ConfigError(
                "security.require_tls=true requires xmpp.starttls=true in c2s mode; "
                "disable require_tls explicitly for plaintext development servers."
            )
    elif xmpp.mode == "component":
        if not xmpp.component_jid or not xmpp.secret:
            raise ConfigError("xmpp.mode=component requires both 'component_jid' and 'secret'.")
    else:  # pragma: no cover - guarded by the Literal type
        raise ConfigError(f"Unsupported xmpp.mode: {xmpp.mode!r}")

    if not config.security.allowed_jids and not config.security.allowed_domains:
        raise ConfigError(
            "security must define at least one of allowed_jids / allowed_domains; "
            "an empty policy would deny all senders."
        )

    if "*" in config.security.allowed_domains and not config.security.allow_wildcard:
        raise ConfigError(
            "allowed_domains contains '*' but security.allow_wildcard is false. "
            "Set allow_wildcard=true to explicitly enable this."
        )

    resolve_timezone(config.agent.timezone)

    # Local import keeps config parsing free of security imports until validation.
    from agent.security.room_permissions import RoomPermissionPolicy

    for room in config.rooms:
        RoomPermissionPolicy.from_room(room)

    if config.skills.rest:
        from agent.skills.rest import load_rest_definitions

        load_rest_definitions(config.skills.rest)

    _cross_validate_attachments(config)
    _cross_validate_url_fetch(config)
    _cross_validate_http_upload(config)
    _cross_validate_render(config)
    _cross_validate_nextcloud(config)
    _cross_validate_email(config)
    _cross_validate_mam(config)
    _cross_validate_tasks(config)
    _cross_validate_room_presence_triggers(config)
    _cross_validate_presence_triggers(config)
    _cross_validate_webhooks(config)
    _cross_validate_pubsub(config)
    _cross_validate_mcp(config)


def _cross_validate_nextcloud(config: AppConfig) -> None:
    raw = config.skills.nextcloud
    if not raw:
        return
    if "max_note_chars" in raw:
        value = raw["max_note_chars"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1000 <= value <= 1000000:
            raise ConfigError(
                "skills.nextcloud.max_note_chars must be an integer between 1000 and 1000000."
            )
    if "search_max_notes" in raw:
        value = raw["search_max_notes"]
        if isinstance(value, bool) or not isinstance(value, int) or not 10 <= value <= 2000:
            raise ConfigError(
                "skills.nextcloud.search_max_notes must be an integer between 10 and 2000."
            )


def _cross_validate_email(config: AppConfig) -> None:
    raw = config.skills.email
    if not raw:
        return
    for key in ("allow_private", "confirm_send"):
        if key in raw and not isinstance(raw[key], bool):
            raise ConfigError(f"skills.email.{key} must be a boolean.")
    if "timeout" in raw:
        value = raw["timeout"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError("skills.email.timeout must be a positive number.")
    bounds = {
        "poll_interval": (10, 3600),
        "min_poll_interval": (60, 86400),
        "track_poll_interval": (60, 86400),
        "max_watches": (1, 1000),
        "max_tracks": (1, 1000),
        "reply_track_days": (1, 365),
        "max_message_bytes": (65536, 20 * 1024 * 1024),
        "max_body_chars": (500, 200000),
        "max_attachment_bytes": (1024, 10 * 1024 * 1024),
        "max_attachment_chars": (500, 200000),
        "max_recipients": (1, 100),
        "max_outbound_body_chars": (1000, 1000000),
        "max_outbound_attachments": (0, 20),
        "max_outbound_attachment_bytes": (1024, 10 * 1024 * 1024),
    }
    for key, (low, high) in bounds.items():
        if key in raw:
            value = raw[key]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ConfigError(
                    f"skills.email.{key} must be an integer between {low} and {high}."
                )


def _cross_validate_http_upload(config: AppConfig) -> None:
    raw = config.skills.http_upload
    if not raw:
        return
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("skills.http_upload.enabled must be a boolean.")
    for key in ("allow_private", "allow_public_rooms"):
        if key in raw and not isinstance(raw[key], bool):
            raise ConfigError(f"skills.http_upload.{key} must be a boolean.")
    if "max_bytes" in raw:
        value = raw["max_bytes"]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 65536 <= value <= 5 * 1024 * 1024
        ):
            raise ConfigError(
                "skills.http_upload.max_bytes must be an integer between 65536 and 5242880."
            )
    if "timeout" in raw:
        value = raw["timeout"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError("skills.http_upload.timeout must be a positive number.")


def _cross_validate_render(config: AppConfig) -> None:
    raw = config.skills.render
    if not raw:
        return
    for key in (
        "enabled",
        "schematic_enabled",
        "diagram_enabled",
        "allow_public_rooms",
        "deliver_oob",
    ):
        if key in raw and not isinstance(raw[key], bool):
            raise ConfigError(f"skills.render.{key} must be a boolean.")
    ranges: dict[str, tuple[int, int]] = {
        "max_output_bytes": (1, 5 * 1024 * 1024),
        "max_dimension": (1, 4000),
        "max_source_bytes": (1024, 1_000_000),
        "schematic_max_elements": (1, 1000),
        "diagram_max_nodes": (1, 1000),
        "diagram_max_edges": (1, 2000),
        "diagram_max_input_bytes": (1024, 1_000_000),
        "diagram_dpi": (72, 600),
        "schematic_dpi": (72, 600),
        "cache_max_entries": (0, 10000),
    }
    for key, (low, high) in ranges.items():
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ConfigError(f"skills.render.{key} must be an integer between {low} and {high}.")
    for key in ("schematic_timeout", "diagram_timeout", "upload_timeout"):
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 120:
            raise ConfigError(f"skills.render.{key} must be a number between 1 and 120.")
    if "font" in raw:
        font = raw["font"]
        if not isinstance(font, str) or not font.strip() or len(font) > 120:
            raise ConfigError("skills.render.font must be a non-empty string up to 120 characters.")
    if "work_dir" in raw:
        work_dir = raw["work_dir"]
        if not isinstance(work_dir, str) or not work_dir.strip() or len(work_dir) > 1024:
            raise ConfigError(
                "skills.render.work_dir must be a non-empty path up to 1024 characters."
            )
        path = Path(work_dir)
        if not path.is_absolute():
            raise ConfigError("skills.render.work_dir must be an absolute path.")
        if path.resolve().is_relative_to(Path("/tmp")):
            raise ConfigError("skills.render.work_dir must be outside /tmp.")
    if "python_venv" in raw:
        venv = raw["python_venv"]
        if not isinstance(venv, str) or len(venv) > 1024:
            raise ConfigError("skills.render.python_venv must be a string up to 1024 characters.")
        if venv.strip() and not Path(venv).is_absolute():
            raise ConfigError("skills.render.python_venv must be an absolute path or empty.")


def _cross_validate_attachments(config: AppConfig) -> None:
    att = config.attachments
    if isinstance(att.max_size_mb, bool) or not 1 <= att.max_size_mb <= 200:
        raise ConfigError("attachments.max_size_mb must be between 1 and 200.")
    if isinstance(att.max_image_size_mb, bool) or not 1 <= att.max_image_size_mb <= 100:
        raise ConfigError("attachments.max_image_size_mb must be between 1 and 100.")
    if isinstance(att.max_images_per_message, bool) or not 1 <= att.max_images_per_message <= 20:
        raise ConfigError("attachments.max_images_per_message must be between 1 and 20.")
    if att.image_max_dimension < 256 or att.image_max_dimension > 4096:
        raise ConfigError("attachments.image_max_dimension must be between 256 and 4096.")
    if isinstance(att.image_timeout, bool) or not 1 <= att.image_timeout <= 120:
        raise ConfigError("attachments.image_timeout must be between 1 and 120.")
    if isinstance(att.image_max_redirects, bool) or not 0 <= att.image_max_redirects <= 10:
        raise ConfigError("attachments.image_max_redirects must be between 0 and 10.")
    if not isinstance(att.allow_private, bool):
        raise ConfigError("attachments.allow_private must be a boolean.")


def _cross_validate_url_fetch(config: AppConfig) -> None:
    raw = config.skills.url_fetch
    if not raw:
        return
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("skills.url_fetch.enabled must be a boolean.")
    if "max_chars" in raw:
        value = raw["max_chars"]
        if isinstance(value, bool) or not isinstance(value, int) or not 500 <= value <= 60000:
            raise ConfigError(
                "skills.url_fetch.max_chars must be an integer between 500 and 60000."
            )
    if "allow_private" in raw and not isinstance(raw["allow_private"], bool):
        raise ConfigError("skills.url_fetch.allow_private must be a boolean.")


def _cross_validate_mcp(config: AppConfig) -> None:
    mcp = config.mcp
    if not mcp.enabled:
        return
    if not mcp.servers:
        raise ConfigError("mcp.enabled requires at least one [[mcp.servers]] entry")
    seen: set[str] = set()
    for server in mcp.servers:
        if server.id in seen:
            raise ConfigError(f"Duplicate MCP server id: {server.id}")
        seen.add(server.id)
        if not server.allowed_tools:
            raise ConfigError(f"MCP server {server.id!r} requires an allowed_tools list")
        if server.max_output_chars <= 0 or server.timeout_seconds <= 0:
            raise ConfigError(f"MCP server {server.id!r} has invalid limits")


def _cross_validate_pubsub(config: AppConfig) -> None:
    from agent.security.authorization import Authorizer

    pubsub = config.pubsub
    if not pubsub.subscriptions and not pubsub.pep.enabled:
        return
    if not config.deferred.enabled:
        raise ConfigError("PubSub/PEP triggers require [deferred].enabled = true")

    authorizer = Authorizer(config.security)
    room_jids = {room.jid.lower() for room in config.rooms}
    seen: set[str] = set()
    for subscription in pubsub.subscriptions:
        if subscription.id in seen:
            raise ConfigError(f"Duplicate PubSub subscription id: {subscription.id}")
        seen.add(subscription.id)
        if not subscription.service:
            raise ConfigError(f"PubSub subscription {subscription.id!r} requires a service JID")
        if bool(subscription.jid) == bool(subscription.room_jid):
            raise ConfigError(
                f"PubSub subscription {subscription.id!r} must set exactly one of jid or room_jid"
            )
        if subscription.jid and not authorizer.check(subscription.jid).allowed:
            raise ConfigError(
                f"PubSub subscription {subscription.id!r} targets an unauthorized JID: "
                f"{subscription.jid}"
            )
        if subscription.room_jid and subscription.room_jid.lower() not in room_jids:
            raise ConfigError(
                f"PubSub subscription {subscription.id!r} targets an unconfigured room: "
                f"{subscription.room_jid}"
            )

    pep = pubsub.pep
    if pep.enabled:
        if not pep.allowed_jids:
            raise ConfigError("PEP requires at least one allowed JID")
        if not pep.event_types:
            raise ConfigError("PEP requires at least one event type")
        if bool(pep.jid) == bool(pep.room_jid):
            raise ConfigError("PEP must set exactly one of jid or room_jid")
        if pep.jid and not authorizer.check(pep.jid).allowed:
            raise ConfigError(f"PEP targets an unauthorized JID: {pep.jid}")
        if pep.room_jid and pep.room_jid.lower() not in room_jids:
            raise ConfigError(f"PEP targets an unconfigured room: {pep.room_jid}")
        for jid in pep.allowed_jids:
            if not authorizer.check(jid).allowed:
                raise ConfigError(f"PEP allowed JID is not authorized: {jid}")


def _cross_validate_webhooks(config: AppConfig) -> None:
    from agent.security.authorization import Authorizer

    webhooks = config.webhooks
    if not webhooks.enabled:
        return
    if not webhooks.routes:
        raise ConfigError("webhooks.enabled requires at least one [[webhooks.routes]] entry")
    if not 1 <= webhooks.port <= 65535:
        raise ConfigError("webhooks.port must be between 1 and 65535")
    if webhooks.max_body_bytes <= 0 or webhooks.rate_limit_per_minute <= 0:
        raise ConfigError("webhook size/rate limits must be positive")

    authorizer = Authorizer(config.security)
    room_jids = {room.jid.lower() for room in config.rooms}
    seen: set[str] = set()
    for route in webhooks.routes:
        if route.id in seen:
            raise ConfigError(f"Duplicate webhook route id: {route.id}")
        seen.add(route.id)
        if bool(route.jid) == bool(route.room_jid):
            raise ConfigError(
                f"Webhook route {route.id!r} must set exactly one of jid or room_jid."
            )
        if route.jid and not authorizer.check(route.jid).allowed:
            raise ConfigError(
                f"Webhook route {route.id!r} targets an unauthorized JID: {route.jid}"
            )
        if route.room_jid and route.room_jid.lower() not in room_jids:
            raise ConfigError(
                f"Webhook route {route.id!r} targets a room that is not configured: "
                f"{route.room_jid}"
            )


def _cross_validate_room_presence_triggers(config: AppConfig) -> None:
    from agent.runtime.room_triggers import validate_room_trigger

    room_jids = {room.jid.lower() for room in config.rooms}
    seen: set[str] = set()
    for trigger in config.room_presence_triggers:
        if trigger.id in seen:
            raise ConfigError(f"Duplicate room presence trigger id: {trigger.id}")
        seen.add(trigger.id)
        if trigger.room_jid.lower() not in room_jids:
            raise ConfigError(
                f"Room presence trigger {trigger.id!r} targets a room that is not configured: "
                f"{trigger.room_jid}"
            )
        validate_room_trigger(trigger, config.agent.timezone)


def _cross_validate_presence_triggers(config: AppConfig) -> None:
    from agent.security.authorization import Authorizer

    authorizer = Authorizer(config.security)
    seen: set[str] = set()
    for trigger in config.presence_triggers:
        if trigger.id in seen:
            raise ConfigError(f"Duplicate presence trigger id: {trigger.id}")
        seen.add(trigger.id)
        if not authorizer.check(trigger.jid).allowed:
            raise ConfigError(
                f"Presence trigger {trigger.id!r} targets an unauthorized JID: {trigger.jid}"
            )


def _cross_validate_mam(config: AppConfig) -> None:
    mam = config.mam
    if "fulltext_search" in config.mam.model_fields_set and not isinstance(
        mam.fulltext_search, bool
    ):
        raise ConfigError("mam.fulltext_search must be a boolean.")
    if "debug" in config.mam.model_fields_set and not isinstance(mam.debug, bool):
        raise ConfigError("mam.debug must be a boolean.")
    bounds = {
        "sync_interval_seconds": (10, 86400),
        "initial_days": (1, 3650),
        "page_size": (1, 200),
        "max_messages_per_sync": (1, 10000),
        "bootstrap_context_messages": (0, 500),
        "max_message_chars": (200, 200000),
        "backfill_days": (1, 3650),
        "backfill_max_messages": (1, 100000),
    }
    for key, (low, high) in bounds.items():
        value = getattr(mam, key)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ConfigError(f"mam.{key} must be an integer between {low} and {high}.")
    if mam.request_timeout <= 0:
        raise ConfigError("mam.request_timeout must be positive.")
    for room in mam.rooms:
        if "@" not in room or "/" in room or any(ch.isspace() for ch in room):
            raise ConfigError(f"mam.rooms contains an invalid room JID: {room!r}")


def _cross_validate_tasks(config: AppConfig) -> None:
    from datetime import UTC, datetime

    from agent.scheduler.cron import parse_cron
    from agent.security.authorization import Authorizer

    authorizer = Authorizer(config.security)
    room_jids = {room.jid.lower() for room in config.rooms}
    seen: set[str] = set()
    for task in config.tasks:
        if task.id in seen:
            raise ConfigError(f"Duplicate scheduled task id: {task.id}")
        seen.add(task.id)

        if bool(task.jid) == bool(task.room_jid):
            raise ConfigError(
                f"Scheduled task {task.id!r} must set exactly one of jid or room_jid."
            )
        if task.pm_nick and not task.room_jid:
            raise ConfigError(f"Scheduled task {task.id!r} has pm_nick but no room_jid.")
        if task.pm_occupant_id and not task.pm_nick:
            raise ConfigError(f"Scheduled task {task.id!r} has pm_occupant_id but no pm_nick.")
        if task.jid and not authorizer.check(task.jid).allowed:
            raise ConfigError(f"Scheduled task {task.id!r} targets an unauthorized JID: {task.jid}")
        if task.room_jid and task.room_jid.lower() not in room_jids:
            raise ConfigError(
                f"Scheduled task {task.id!r} targets a room that is not configured: {task.room_jid}"
            )

        kinds = [bool(task.schedule), task.interval_seconds > 0, bool(task.run_at)]
        if sum(kinds) != 1:
            raise ConfigError(
                f"Scheduled task {task.id!r} must set exactly one of schedule, "
                "interval_seconds or run_at."
            )
        if task.interval_seconds < 0:
            raise ConfigError(f"Scheduled task {task.id!r} has a negative interval.")
        if task.schedule:
            try:
                parse_cron(task.schedule)
            except ValueError as exc:
                raise ConfigError(
                    f"Scheduled task {task.id!r} has an invalid cron expression: {exc}"
                ) from exc
        if task.timezone:
            resolve_timezone(task.timezone)
        if task.run_at:
            text = task.run_at.strip()
            if text.endswith("Z"):
                text = f"{text[:-1]}+00:00"
            try:
                value = datetime.fromisoformat(text)
            except ValueError as exc:
                raise ConfigError(
                    f"Scheduled task {task.id!r} has an invalid run_at timestamp."
                ) from exc
            if value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
