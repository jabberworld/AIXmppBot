"""``room_permissions`` tool: inspect/change room permission overrides."""

from __future__ import annotations

from typing import Any

from agent.i18n import get_translator
from agent.security.room_permissions import RoomAction
from agent.skills.base import BaseSkill, SkillContext, SkillResult


class RoomPermissionsSkill(BaseSkill):
    skill_name = "room_permissions"
    skill_description = (
        "Inspect or change room-wide permission roles. Only the room owner (or "
        "a bot admin) may use this tool. change_permissions itself cannot be "
        "changed at runtime."
    )
    required_capabilities = ["state"]
    schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "set", "reset"]},
            "permission_action": {
                "type": "string",
                "description": "Room action name, e.g. manage_triggers.",
            },
            "roles": {
                "type": "array",
                "items": {"type": "string", "enum": ["owner", "admin", "member", "none"]},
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
            return SkillResult.failure(tr.t("room.permissions.only_room"))
        if not context.can_room(RoomAction.CHANGE_PERMISSIONS):
            return SkillResult.failure(tr.t("room.not_permitted"))
        if self.service is None:
            return SkillResult.failure(tr.t("room.permissions.unavailable"))
        action = str(arguments["action"]).lower()
        if action == "list":
            permissions = self.service.list_room_permissions(context.room_jid)
            lines = [tr.t("room.permissions.header", room=context.room_jid)]
            lines.extend(
                f"  {name} = {', '.join(roles)}" for name, roles in sorted(permissions.items())
            )
            return SkillResult.success("\n".join(lines), permissions=permissions)
        permission_action = str(arguments.get("permission_action", "")).strip()
        if not permission_action:
            return SkillResult.failure(tr.t("room.permissions.usage"))
        roles = arguments.get("roles")
        if action == "reset":
            roles = None
        elif not isinstance(roles, list) or not roles:
            return SkillResult.failure(tr.t("room.permissions.usage"))
        if not self.service.update_room_permissions(context.room_jid, permission_action, roles):
            return SkillResult.failure(tr.t("room.permissions.failed"))
        return SkillResult.success(
            tr.t("room.permissions.set", action=permission_action, roles=roles or "default"),
            permission_action=permission_action,
            roles=roles,
        )
