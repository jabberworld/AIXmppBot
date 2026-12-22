"""Dynamic scheduled-task creation and ownership."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo

from agent.config.models import AppConfig, TaskConfig
from agent.errors import ConfigError
from agent.memory.store import DataLayout
from agent.scheduler.cron import parse_cron
from agent.scheduler.scheduler import Scheduler
from agent.security.authorization import bare_jid
from agent.storage.tasks import StoredTask, TaskDefinitionStore
from agent.timeutil import resolve_timezone, timezone_name

log = logging.getLogger(__name__)

MAX_TASKS_PER_SCOPE = 20
MAX_PROMPT_CHARS = 1000
MIN_INTERVAL_SECONDS = 60


class ScheduleService:
    def __init__(
        self,
        config: AppConfig,
        scheduler: Scheduler,
        store: TaskDefinitionStore,
        layout: DataLayout,
        *,
        timezone: tzinfo | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.scheduler = scheduler
        self.store = store
        self.layout = layout
        self.timezone = timezone or resolve_timezone(config.agent.timezone)
        self.clock = clock or (lambda: datetime.now(UTC))

    def create(
        self,
        *,
        jid: str,
        room_jid: str | None,
        prompt: str,
        at: str = "",
        delay_seconds: int | None = None,
        schedule: str = "",
        interval_seconds: int | None = None,
        timezone: str = "",
        notify_if_away: bool = False,
        pm_nick: str = "",
        pm_identity: str = "",
        pm_occupant_id: str = "",
        visibility: str = "private",
        actor_key: str = "",
    ) -> tuple[StoredTask | None, str]:
        owner_jid = jid.strip()
        jid = bare_jid(jid)
        prompt = prompt.strip()
        if not prompt:
            return None, "Prompt is empty."
        if len(prompt) > MAX_PROMPT_CHARS:
            return None, f"Prompt is too long (max {MAX_PROMPT_CHARS} characters)."
        choices = [
            bool(at),
            delay_seconds is not None,
            bool(schedule),
            interval_seconds is not None,
        ]
        if sum(choices) != 1:
            return None, "Set exactly one of at, delay_seconds, schedule or interval_seconds."
        tz_arg = timezone.strip()
        try:
            task_tz = resolve_timezone(tz_arg or self.config.agent.timezone)
        except ConfigError as exc:
            return None, str(exc)
        now = self.clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        task_timezone = timezone_name(task_tz) if (tz_arg or self.config.agent.timezone) else ""
        run_at = ""
        if at:
            try:
                parsed = _parse_at(at, task_tz)
            except ValueError:
                return None, "Invalid ISO 8601 timestamp."
            if parsed <= now:
                return None, "The requested time is in the past."
            run_at = parsed.isoformat()
        elif delay_seconds is not None:
            if delay_seconds <= 0:
                return None, "delay_seconds must be positive."
            run_at = (now + timedelta(seconds=delay_seconds)).isoformat()
        elif schedule:
            try:
                cron = parse_cron(schedule)
                next_run = cron.next_after(now.astimezone(task_tz))
            except ValueError as exc:
                return None, f"Invalid cron expression: {exc}"
            if next_run.astimezone(UTC) <= now:
                return None, "Cron expression has no future occurrence."
        else:
            assert interval_seconds is not None
            if interval_seconds < MIN_INTERVAL_SECONDS:
                return None, f"interval_seconds must be at least {MIN_INTERVAL_SECONDS}."
        private_pm = bool(room_jid and pm_nick and visibility == "private")
        if private_pm:
            owner_scope = self.layout.scope_for_room_pm(room_jid or "", pm_identity or jid)
        else:
            owner_scope = (
                self.layout.scope_for_room(room_jid)
                if room_jid
                else self.layout.scope_for_user(jid)
            )
        owned = self.list_for_scope(owner_scope)
        if len(owned) >= MAX_TASKS_PER_SCOPE:
            return None, f"Task limit reached ({MAX_TASKS_PER_SCOPE} per scope)."

        task = TaskConfig(
            id=f"dyn_{uuid.uuid4().hex}",
            prompt=prompt,
            jid="" if room_jid else jid,
            room_jid=room_jid or "",
            schedule=schedule,
            interval_seconds=interval_seconds or 0,
            run_at=run_at,
            timezone=task_timezone,
            notify_if_away=notify_if_away,
            pm_nick=pm_nick if private_pm else "",
            pm_occupant_id=pm_occupant_id if private_pm else "",
            enabled=True,
        )
        stored = StoredTask(
            task=task,
            owner_scope=owner_scope,
            owner_jid=owner_jid if room_jid else jid,
            created_at=now.isoformat(),
            owner_key=actor_key.strip()
            or _legacy_owner_key(owner_jid if room_jid else jid, room_jid),
        )
        try:
            self.scheduler.add_task(task)
        except ValueError as exc:
            return None, str(exc)
        try:
            self.store.add(stored)
        except Exception:  # noqa: BLE001 - roll back a scheduler entry
            log.exception("Failed to persist scheduled task %s", task.id)
            self.scheduler.remove_task(task.id)
            return None, "Could not persist the scheduled task."
        log.info("Created scheduled task %s for %s", task.id, owner_scope)
        return stored, ""

    def get(self, task_id: str) -> StoredTask | None:
        return next((item for item in self.store.load() if item.task.id == task_id), None)

    def set_notify_if_away(
        self,
        *,
        jid: str,
        room_jid: str | None,
        task_id: str,
        enabled: bool,
        pm_identity: str = "",
        actor_key: str = "",
    ) -> tuple[StoredTask | None, str]:
        owner_jid = jid.strip()
        owner_key = actor_key.strip() or _legacy_owner_key(owner_jid, room_jid)
        scope = (
            self.layout.scope_for_room_pm(room_jid or "", pm_identity)
            if room_jid and pm_identity
            else (
                self.layout.scope_for_room(room_jid)
                if room_jid
                else self.layout.scope_for_user(jid)
            )
        )
        stored = next(
            (
                item
                for item in self.store.load()
                if item.task.id == task_id and item.owner_scope == scope
            ),
            None,
        )
        if stored is None:
            return None, "Scheduled task not found."
        stored_key = stored.owner_key or _legacy_owner_key(stored.owner_jid, room_jid)
        if not stored_key or not owner_key or stored_key != owner_key:
            return None, "Only the task creator can change this setting."
        task = stored.task.model_copy(update={"notify_if_away": enabled})
        updated = StoredTask(
            task=task,
            owner_scope=stored.owner_scope,
            owner_jid=stored.owner_jid,
            created_at=stored.created_at,
            owner_key=stored.owner_key,
        )
        try:
            self.scheduler.update_task(task)
            self.store.add(updated)
        except Exception:  # noqa: BLE001 - roll back scheduler definition
            log.exception("Failed to update scheduled task %s", task_id)
            try:
                self.scheduler.update_task(stored.task)
            except Exception:  # noqa: BLE001
                log.exception("Failed to roll back scheduled task %s", task_id)
            return None, "Could not update the scheduled task."
        return updated, ""

    def list_for_scope(self, owner_scope: str) -> list[StoredTask]:
        return [task for task in self.store.load() if task.owner_scope == owner_scope]

    def list(self, *, jid: str, room_jid: str | None, pm_identity: str = "") -> list[StoredTask]:
        jid = bare_jid(jid)
        scope = (
            self.layout.scope_for_room_pm(room_jid or "", pm_identity)
            if room_jid and pm_identity
            else (
                self.layout.scope_for_room(room_jid)
                if room_jid
                else self.layout.scope_for_user(jid)
            )
        )
        return self.list_for_scope(scope)

    def delete(
        self,
        *,
        jid: str,
        room_jid: str | None,
        task_id: str,
        pm_identity: str = "",
        actor_key: str = "",
        is_moderator: bool = False,
    ) -> bool:
        raw_jid = jid
        jid = bare_jid(jid)
        scope = (
            self.layout.scope_for_room_pm(room_jid or "", pm_identity)
            if room_jid and pm_identity
            else (
                self.layout.scope_for_room(room_jid)
                if room_jid
                else self.layout.scope_for_user(jid)
            )
        )
        stored = next(
            (
                item
                for item in self.store.load()
                if item.task.id == task_id and item.owner_scope == scope
            ),
            None,
        )
        if stored is None:
            return False
        if not is_moderator:
            stored_key = stored.owner_key or _legacy_owner_key(stored.owner_jid, room_jid)
            actor = actor_key.strip() or _legacy_owner_key(raw_jid, room_jid)
            if not stored_key or not actor or stored_key != actor:
                return False
        self.scheduler.remove_task(task_id)
        self.store.delete(task_id)
        log.info("Deleted scheduled task %s from %s", task_id, scope)
        return True


def _legacy_owner_key(jid: str, room_jid: str | None) -> str:
    """Stable owner key for legacy rows; synthetic room/nick is unknown."""
    raw = jid.strip().lower()
    if not raw:
        return ""
    if room_jid and raw.startswith(room_jid.strip().lower() + "/"):
        return ""
    if "@" in raw:
        return f"jid:{bare_jid(raw)}"
    return ""


def _parse_at(value: str, tz: tzinfo) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(UTC)
