"""``room_presence_trigger`` tool: room join triggers from chat."""

from __future__ import annotations

from typing import Any

from agent.config.models import RoomPresenceTriggerConfig
from agent.i18n import get_translator
from agent.runtime.room_triggers import new_trigger_id
from agent.security.room_permissions import RoomAction
from agent.skills.base import BaseSkill, SkillContext, SkillResult


class RoomPresenceTriggerSkill(BaseSkill):
    skill_name = "room_presence_trigger"
    skill_description = (
        "Create, list or delete room-presence triggers. A trigger runs a prompt "
        "in this room when a matching occupant joins during an active window. "
        "Use recurrence=once for a specific date/time window, daily or weekly "
        "for repeating morning/evening windows. Only the current room is allowed."
    )
    required_capabilities = ["schedule"]
    schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["create", "list", "delete"]},
            "event": {"type": "string", "enum": ["join"]},
            "jid": {"type": "string", "description": "Optional real JID to match."},
            "nick": {"type": "string", "description": "Optional MUC nick to match."},
            "recurrence": {
                "type": "string",
                "enum": ["once", "daily", "weekly"],
                "description": "once uses start_at/end_at; daily/weekly use window_start/end.",
            },
            "start_at": {"type": "string", "description": "ISO 8601 for recurrence=once."},
            "end_at": {"type": "string", "description": "ISO 8601 for recurrence=once."},
            "window_start": {"type": "string", "description": "HH:MM local start."},
            "window_end": {"type": "string", "description": "HH:MM local end."},
            "weekdays": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Weekdays for recurrence=weekly, e.g. ['mon'].",
            },
            "valid_from": {"type": "string", "description": "Optional YYYY-MM-DD."},
            "valid_until": {"type": "string", "description": "Optional YYYY-MM-DD."},
            "timezone": {"type": "string", "description": "IANA timezone."},
            "prompt": {"type": "string", "description": "Instruction for the model."},
            "trigger_id": {"type": "string", "description": "ID for action=delete."},
            "min_affiliation": {
                "type": "string",
                "enum": ["none", "member", "admin", "owner"],
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    }

    def __init__(self, service: Any) -> None:
        self.service = service

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        tr = get_translator()
        if not context.room_jid:
            return SkillResult.failure(tr.t("room.trigger.only_room"))
        if not context.can_room(RoomAction.MANAGE_TRIGGERS):
            return SkillResult.failure(tr.t("room.not_permitted"))
        if self.service is None:
            return SkillResult.failure(tr.t("room.trigger.unavailable"))
        action = str(arguments["action"]).lower()
        if action == "list":
            return self._list(context)
        if action == "delete":
            trigger_id = str(arguments.get("trigger_id", "")).strip()
            if not trigger_id:
                return SkillResult.failure(tr.t("room.trigger.usage.delete"))
            ok, error = self.service.delete(
                owner_jid=context.jid,
                actor_key=context.actor_key,
                room_jid=context.room_jid,
                trigger_id=trigger_id,
                is_moderator=context.is_room_moderator,
            )
            if not ok:
                return SkillResult.failure(tr.t("room.trigger.error", error=error))
            return SkillResult.success(
                tr.t("room.trigger.deleted", id=trigger_id), trigger_id=trigger_id
            )
        if action == "create":
            return self._create(arguments, context)
        return SkillResult.failure(tr.t("room.trigger.usage"))

    def _create(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        tr = get_translator()
        prompt = str(arguments.get("prompt", "")).strip()
        if not prompt:
            return SkillResult.failure(tr.t("room.trigger.prompt_required"))
        weekdays = arguments.get("weekdays", [])
        if not isinstance(weekdays, list):
            weekdays = []
        try:
            trigger = RoomPresenceTriggerConfig(
                id=new_trigger_id(),
                room_jid=context.room_jid or "",
                event=str(arguments.get("event", "join")),  # type: ignore[arg-type]
                jid=str(arguments.get("jid", "") or ""),
                nick=str(arguments.get("nick", "") or ""),
                min_affiliation=str(arguments.get("min_affiliation", "none") or "none"),  # type: ignore[arg-type]
                recurrence=str(arguments.get("recurrence", "once") or "once"),  # type: ignore[arg-type]
                start_at=str(arguments.get("start_at", "") or ""),
                end_at=str(arguments.get("end_at", "") or ""),
                window_start=str(arguments.get("window_start", "") or ""),
                window_end=str(arguments.get("window_end", "") or ""),
                weekdays=[str(day) for day in weekdays],
                valid_from=str(arguments.get("valid_from", "") or ""),
                valid_until=str(arguments.get("valid_until", "") or ""),
                timezone=str(arguments.get("timezone", "") or ""),
                prompt=prompt,
            )
        except Exception as exc:  # noqa: BLE001 - validation error returned to model
            return SkillResult.failure(tr.t("room.trigger.error", error=str(exc)))
        stored, error = self.service.create(
            owner_jid=context.jid,
            owner_nick="",
            room_jid=context.room_jid,
            trigger=trigger,
            actor_key=context.actor_key,
        )
        if stored is None:
            return SkillResult.failure(tr.t("room.trigger.error", error=error))
        return SkillResult.success(
            tr.t("room.trigger.created", id=trigger.id, recurrence=trigger.recurrence),
            trigger_id=trigger.id,
        )

    def _list(self, context: SkillContext) -> SkillResult:
        tr = get_translator()
        views = self.service.list(context.room_jid or "")
        if not views:
            return SkillResult.success(tr.t("room.trigger.none"))
        lines = [tr.t("room.trigger.list_header")]
        for view in views:
            trigger = view.trigger
            target = trigger.nick or trigger.jid
            window = (
                f"{trigger.start_at}..{trigger.end_at}"
                if trigger.recurrence == "once"
                else f"{trigger.window_start}-{trigger.window_end}"
            )
            lines.append(
                f"{trigger.id} [{view.source}] join {target} {trigger.recurrence} "
                f"{window}: {trigger.prompt}"
            )
        return SkillResult.success("\n".join(lines), count=len(views))
