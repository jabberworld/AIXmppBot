"""``room_presence_lookup`` tool: last-seen information inside the current room."""

from __future__ import annotations

from typing import Any

from agent.i18n import get_translator
from agent.skills.base import BaseSkill, SkillContext, SkillResult


class RoomPresenceLookupSkill(BaseSkill):
    skill_name = "room_presence_lookup"
    skill_description = (
        "Look up when a participant was last seen in the current room. Use this "
        "for questions like 'when was Alice last here?'. Only the current room "
        "is available; global online history is not tracked."
    )
    required_capabilities = ["state"]
    schema = {
        "type": "object",
        "properties": {
            "nick": {"type": "string", "description": "MUC nickname."},
            "jid": {"type": "string", "description": "Real JID, if known."},
        },
        "additionalProperties": False,
    }

    def __init__(self, service: Any) -> None:
        self.service = service

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        tr = get_translator()
        if not context.room_jid:
            return SkillResult.failure(tr.t("presence.lastseen.only_room"))
        nick = str(arguments.get("nick", "") or "").strip()
        jid = str(arguments.get("jid", "") or "").strip()
        target = nick or jid
        if not target:
            return SkillResult.failure(tr.t("presence.lastseen.usage"))
        if self.service is None:
            return SkillResult.failure(tr.t("presence.lastseen.unavailable"))
        occupant = self.service.lookup(context.room_jid, jid=jid, nick=nick)
        if occupant is None:
            return SkillResult.success(tr.t("presence.lastseen.none", target=target))
        return SkillResult.success(
            self.service.describe(occupant, target, tr),
            available=occupant.available,
            nick=occupant.nick,
            jid=occupant.jid,
            last_seen=occupant.last_seen,
            last_present_at=occupant.last_present_at,
            last_join_at=occupant.last_join_at,
            last_leave_at=occupant.last_leave_at,
        )
