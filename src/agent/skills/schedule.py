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
        "Create, list or delete reminders and recurring tasks for the current "
        "conversation. Use ISO 8601 with an offset for one-shot times, or a "
        "five-field cron expression / interval for recurring tasks. Tasks are "
        "delivered to this DM or room."
    )
    required_capabilities = ["schedule"]
    schema = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "list", "delete"],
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
                "description": "Task id for action=delete.",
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
        if action == "delete":
            task_id = str(arguments.get("task_id", "")).strip()
            if not task_id:
                return SkillResult.failure(tr.t("schedule.usage.delete"))
            if self.service.delete(jid=context.jid, room_jid=context.room_jid, task_id=task_id):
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
        stored, error = self.service.create(
            jid=context.jid,
            room_jid=context.room_jid,
            prompt=prompt,
            at=str(arguments.get("at", "") or ""),
            delay_seconds=delay_seconds,
            schedule=str(arguments.get("schedule", "") or ""),
            interval_seconds=interval_seconds,
            timezone=str(arguments.get("timezone", "") or ""),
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
        )

    def _list(self, context: SkillContext) -> SkillResult:
        tr = get_translator()
        tasks = self.service.list(jid=context.jid, room_jid=context.room_jid)
        if not tasks:
            return SkillResult.success(tr.t("schedule.none"))
        lines = [tr.t("schedule.list_header")]
        for stored in tasks:
            task = stored.task
            when = task.schedule or (
                f"every {task.interval_seconds}s" if task.interval_seconds else task.run_at
            )
            lines.append(f"{task.id}: {when} — {task.prompt}")
        return SkillResult.success("\n".join(lines), count=len(tasks))


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        return int(value)
    raise ValueError("expected an integer")
