"""``schedule_task`` tool: reminders and recurring tasks from chat."""

from __future__ import annotations

from typing import Any

from agent.i18n import get_translator
from agent.runtime.scheduling import ScheduleService
from agent.security.room_permissions import RoomAction
from agent.skills.base import BaseSkill, SkillContext, SkillResult


class ScheduleTaskSkill(BaseSkill):
    skill_name = "schedule_task"
    skill_description = (
        "Create, list, update or delete reminders and recurring tasks for the "
        "current conversation. Use ISO 8601 with an offset for one-shot times, "
        "or a five-field cron expression / interval for recurring tasks. Tasks "
        "are delivered to this DM or room. Set notify_if_away=true when the "
        "user asks to be told about a reminder that fired while they were away."
    )
    required_capabilities = ["schedule"]
    schema = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "list", "update", "delete"],
                "description": "Operation to perform.",
            },
            "prompt": {
                "type": "string",
                "description": "Reminder text or task prompt (max 1000 chars).",
            },
            "at": {
                "type": "string",
                "description": "One-shot ISO 8601 time, e.g. 2026-11-30T09:00:00+03:00.",
            },
            "delay_seconds": {
                "type": "integer",
                "minimum": 1,
                "description": "One-shot delay from now, in seconds.",
            },
            "schedule": {
                "type": "string",
                "description": "Five-field cron expression for a recurring task.",
            },
            "interval_seconds": {
                "type": "integer",
                "minimum": 60,
                "description": "Fixed recurrence interval in seconds.",
            },
            "timezone": {
                "type": "string",
                "description": "IANA timezone for cron/at; defaults to [agent].timezone.",
            },
            "task_id": {
                "type": "string",
                "description": "Task id for action=update/delete.",
            },
            "notify_if_away": {
                "type": "boolean",
                "description": (
                    "Notify the task creator in the same channel if the reminder "
                    "fires while they are away."
                ),
            },
            "visibility": {
                "type": "string",
                "enum": ["private", "room"],
                "description": (
                    "In a MUC private conversation: private (PM-only) or room "
                    "(public room task). Default private."
                ),
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    }

    def __init__(self, service: ScheduleService) -> None:
        self.service = service

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        tr = get_translator()
        if context.room_jid and not context.can_room(RoomAction.SCHEDULE_TASKS):
            return SkillResult.failure(tr.t("room.not_permitted"))
        action = str(arguments["action"]).lower()
        if action == "create":
            return self._create(arguments, context)
        if action == "list":
            return self._list(context)
        if action == "update":
            return self._update(arguments, context)
        if action == "delete":
            task_id = str(arguments.get("task_id", "")).strip()
            if not task_id:
                return SkillResult.failure(tr.t("schedule.usage.delete"))
            if self.service.delete(
                jid=context.jid,
                room_jid=context.room_jid,
                task_id=task_id,
                pm_identity=context.pm_identity,
                actor_key=context.actor_key,
                is_moderator=context.is_room_moderator,
            ):
                return SkillResult.success(tr.t("schedule.deleted", id=task_id), task_id=task_id)
            return SkillResult.failure(tr.t("schedule.not_found", id=task_id))
        return SkillResult.failure(tr.t("schedule.usage.action"))

    def _create(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        tr = get_translator()
        prompt = str(arguments.get("prompt", "")).strip()
        if not prompt:
            return SkillResult.failure(tr.t("schedule.prompt_required"))
        try:
            delay_seconds = _optional_int(arguments.get("delay_seconds"))
            interval_seconds = _optional_int(arguments.get("interval_seconds"))
        except ValueError:
            return SkillResult.failure(tr.t("schedule.error", error="expected an integer"))
        visibility = str(arguments.get("visibility", "private") or "private").lower()
        if visibility not in {"private", "room"}:
            return SkillResult.failure(tr.t("schedule.error", error="invalid visibility"))
        if (
            context.room_jid
            and context.pm_identity
            and visibility == "room"
            and not context.can_room(RoomAction.MANAGE_PUBLIC_TASKS)
        ):
            return SkillResult.failure(tr.t("room.not_permitted"))
        stored, error = self.service.create(
            jid=context.jid,
            room_jid=context.room_jid,
            prompt=prompt,
            at=str(arguments.get("at", "") or ""),
            delay_seconds=delay_seconds,
            schedule=str(arguments.get("schedule", "") or ""),
            interval_seconds=interval_seconds,
            timezone=str(arguments.get("timezone", "") or ""),
            notify_if_away=bool(arguments.get("notify_if_away", False)),
            pm_nick=context.pm_nick,
            pm_identity=context.pm_identity,
            pm_occupant_id=context.pm_occupant_id,
            visibility=visibility,
            actor_key=context.actor_key,
        )
        if stored is None:
            return SkillResult.failure(tr.t("schedule.error", error=error))
        task = stored.task
        when = task.schedule or (
            f"every {task.interval_seconds}s" if task.interval_seconds else task.run_at
        )
        return SkillResult.success(
            tr.t("schedule.created", id=task.id, when=when, timezone=task.timezone),
            task_id=task.id,
            notify_if_away=task.notify_if_away,
        )

    def _update(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        tr = get_translator()
        task_id = str(arguments.get("task_id", "")).strip()
        if not task_id:
            return SkillResult.failure(tr.t("schedule.usage.delete"))
        enabled = arguments.get("notify_if_away")
        if not isinstance(enabled, bool):
            return SkillResult.failure(tr.t("schedule.update.flag_required"))
        stored, error = self.service.set_notify_if_away(
            jid=context.jid,
            room_jid=context.room_jid,
            task_id=task_id,
            enabled=enabled,
            pm_identity=context.pm_identity,
            actor_key=context.actor_key,
        )
        if stored is None:
            return SkillResult.failure(tr.t("schedule.error", error=error))
        return SkillResult.success(
            tr.t("schedule.updated", id=task_id, flag=str(enabled).lower()),
            task_id=task_id,
            notify_if_away=enabled,
        )

    def _list(self, context: SkillContext) -> SkillResult:
        tr = get_translator()
        tasks = self.service.list(
            jid=context.jid,
            room_jid=context.room_jid,
            pm_identity=context.pm_identity,
        )
        if not tasks:
            return SkillResult.success(tr.t("schedule.none"))
        lines = [tr.t("schedule.list_header")]
        for stored in tasks:
            task = stored.task
            when = task.schedule or (
                f"every {task.interval_seconds}s" if task.interval_seconds else task.run_at
            )
            flag = "on" if task.notify_if_away else "off"
            lines.append(f"{task.id}: {when} — {task.prompt} (notify_if_away={flag})")
        return SkillResult.success("\n".join(lines), count=len(tasks))


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        return int(value)
    raise ValueError("expected an integer")
