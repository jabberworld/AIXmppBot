"""Slash commands, intercepted before the LLM (SPEC §17).

Commands never reach the model as user text. Developer commands require a JID
in ``security.dev_command_jids``; ``/raw`` additionally requires
``security.allow_raw_xml``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent.config.models import AppConfig, RoomConfig
from agent.i18n import DEFAULT_LOCALE, Translator, get_translator
from agent.quotas.manager import QuotaSnapshot
from agent.runtime.room_permissions import validate_permission_override
from agent.runtime.room_settings import ROOM_SETTINGS, parse_room_setting
from agent.runtime.rooms import RoomController
from agent.runtime.sessions import Session
from agent.runtime.skills_state import SkillStateStore
from agent.security.ignore_store import IgnoreStore, classify_target
from agent.security.room_permissions import RoomAction, RoomPermissionPolicy
from agent.skills.registry import SkillRegistration, SkillRegistry


class PersonaCommands(Protocol):
    """Persona operations the command handler needs (avoids a hard dependency)."""

    def list(self, jid: str) -> list[str]: ...

    def describe(self, jid: str, name: str) -> tuple[str, str]: ...

    def active(self, jid: str) -> str: ...

    def select(self, jid: str, name: str) -> None: ...

    def reset(self, jid: str) -> None: ...


@dataclass
class CommandContext:
    session: Session
    config: AppConfig
    jid: str
    is_dev: bool = False
    tier: str = "standard"
    usage_input: int = 0
    usage_output: int = 0
    personas: PersonaCommands | None = None
    active_persona: str = ""
    available_skills: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    translator: Translator | None = None
    #: Runtime MUC control (join/leave/list). ``None`` in a DM-only context.
    rooms: RoomController | None = None
    #: MUC room the command was issued from, if any (commands are DM-only when
    #: ``None``).
    current_room: RoomConfig | None = None
    #: The sender's MUC affiliation in ``current_room`` (owner/admin/...).
    affiliation: str = ""
    #: Runtime ignore-list store (``/ignore``). ``None`` disables the commands.
    ignore_store: IgnoreStore | None = None
    #: Effective room permission policy. ``None`` derives it from
    #: ``current_room``; the runtime injects the resolved policy.
    room_permissions: RoomPermissionPolicy | None = None
    #: Today's quota snapshot (SQLite). ``None`` when quotas are disabled.
    quota: QuotaSnapshot | None = None
    #: Runtime skill registry and persisted enable/disable state.
    skills_registry: SkillRegistry | None = None
    skill_state: SkillStateStore | None = None
    #: Dynamic scheduling service (``/tasks``, ``/task``). ``None`` disables them.
    scheduling: Any | None = None
    #: Room-presence trigger service (``/triggers``, ``/trigger``).
    room_triggers: Any | None = None
    #: Room presence lookup service (``/lastseen``).
    room_presence_lookup: Any | None = None
    #: Private MUC conversation identity and current nick.
    pm_identity: str = ""
    pm_nick: str = ""
    #: Stable requester identity for ownership checks (see runtime).
    actor_key: str = ""
    #: Optional provider returning the last redacted inbound raw stanza for
    #: this conversation (admin-only ``/raw`` diagnostic).
    raw_snapshot: Callable[[], str | None] | None = None

    def tr(self, key: str, /, **kwargs: object) -> str:
        translator = self.translator or get_translator()
        return translator.t(key, **kwargs)


@dataclass
class CommandResult:
    handled: bool
    reply: str = ""
    new_session: bool = False
    forget_memory: bool = False
    #: Room the runtime should join after this command completes.
    join_room: RoomConfig | None = None
    #: Room JID the runtime should leave after this command completes.
    leave_room: str | None = None
    #: ``(room_jid, overrides)`` the runtime should persist after this command.
    set_room_settings: tuple[str, dict[str, str]] | None = None
    #: ``(room_jid, action, roles|None)`` permission update.
    set_room_permission: tuple[str, str, list[str] | None] | None = None
    #: ``(room_jid, subject)`` to set after this command.
    set_room_subject: tuple[str, str] | None = None
    #: ``(room_jid, jid, reason)`` to invite after this command.
    invite_room: tuple[str, str, str] | None = None


def parse_command(text: str) -> tuple[str, list[str]] | None:
    """Return ``(name, args)`` for a leading slash command, else ``None``."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped[1:].split()
    if not parts:
        return None
    return parts[0].lower(), parts[1:]


def is_known_command(name: str) -> bool:
    """Whether *name* is a command this bot handles."""
    return name.strip().lower() in _COMMAND_METHODS


def is_unknown_slash_command(text: str) -> bool:
    """Whether *text* is a slash-prefixed message this bot must ignore."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return False
    parsed = parse_command(stripped)
    return parsed is None or not is_known_command(parsed[0])


_COMMAND_METHODS: dict[str, str] = {
    "new": "_cmd_new",
    "reset": "_cmd_reset",
    "forget": "_cmd_forget",
    "status": "_cmd_status",
    "ping": "_cmd_ping",
    "help": "_cmd_help",
    "start": "_cmd_help",
    "persona": "_cmd_persona",
    "skills": "_cmd_skills",
    "skill": "_cmd_skill",
    "join": "_cmd_join",
    "leave": "_cmd_leave",
    "rooms": "_cmd_rooms",
    "mode": "_cmd_mode",
    "settings": "_cmd_settings",
    "set": "_cmd_set",
    "permissions": "_cmd_permissions",
    "permission": "_cmd_permission",
    "triggers": "_cmd_triggers",
    "trigger": "_cmd_trigger",
    "lastseen": "_cmd_lastseen",
    "subject": "_cmd_subject",
    "invite": "_cmd_invite",
    "ignore": "_cmd_ignore",
    "unignore": "_cmd_unignore",
    "debug": "_cmd_debug",
    "context": "_cmd_context",
    "history": "_cmd_history",
    "tier": "_cmd_tier",
    "usage": "_cmd_usage",
    "cost": "_cmd_cost",
    "raw": "_cmd_raw",
    "tasks": "_cmd_tasks",
    "task": "_cmd_task",
}
KNOWN_COMMANDS = frozenset(_COMMAND_METHODS)


class CommandHandler:
    """Dispatches slash commands against a :class:`CommandContext`."""

    def __init__(self, config: AppConfig, *, translator: Translator | None = None) -> None:
        self.config = config
        self.translator = translator or Translator(DEFAULT_LOCALE)

    def dispatch(self, text: str, context: CommandContext) -> CommandResult | None:
        parsed = parse_command(text)
        if parsed is None:
            return None
        name, args = parsed
        if not is_known_command(name):
            return None
        context.translator = context.translator or self.translator
        return self._run(name, args, context)

    def _run(self, name: str, args: list[str], context: CommandContext) -> CommandResult:
        method_name = _COMMAND_METHODS[name]
        handler: Callable[[list[str], CommandContext], CommandResult] = getattr(self, method_name)
        return handler(args, context)

    # -- user commands ---------------------------------------------------

    def _cmd_new(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_room_action(context, RoomAction.RESET_SESSION)
        if denied:
            return denied
        return CommandResult(
            handled=True,
            reply=context.tr("command.new"),
            new_session=True,
        )

    def _cmd_reset(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_room_action(context, RoomAction.RESET_SESSION)
        if denied:
            return denied
        return CommandResult(handled=True, reply=context.tr("command.reset"), new_session=True)

    def _cmd_forget(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_room_action(context, RoomAction.CLEAR_MEMORY)
        if denied:
            return denied
        return CommandResult(
            handled=True,
            reply=context.tr("command.forget"),
            new_session=True,
            forget_memory=True,
        )

    def _cmd_status(self, args: list[str], context: CommandContext) -> CommandResult:
        lines = [
            context.tr("status.title", name=self.config.agent.name),
            context.tr("status.scope", scope=context.session.scope),
            context.tr("status.messages", count=context.session.message_count()),
            context.tr(
                "status.persona",
                persona=context.active_persona or context.tr("status.default"),
            ),
            context.tr("status.tier", tier=context.tier),
        ]
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_ping(self, args: list[str], context: CommandContext) -> CommandResult:
        return CommandResult(handled=True, reply=context.tr("command.ping"))

    def _cmd_help(self, args: list[str], context: CommandContext) -> CommandResult:
        reply = context.tr("command.help.public")
        if context.is_dev:
            reply += context.tr("command.help.admin")
        return CommandResult(handled=True, reply=reply)

    # -- personas --------------------------------------------------------

    def _cmd_persona(self, args: list[str], context: CommandContext) -> CommandResult:
        if context.personas is None:
            return CommandResult(handled=True, reply=context.tr("persona.unavailable"))
        manager = context.personas
        if not args:
            active = manager.active(context.jid)
            return CommandResult(handled=True, reply=context.tr("persona.active", name=active))
        sub = args[0].lower()
        rest = args[1:]
        if sub != "list":
            denied = self._require_room_action(context, RoomAction.MANAGE_PERSONA)
            if denied:
                return denied
        try:
            if sub == "list":
                names = manager.list(context.jid)
                if not names:
                    return CommandResult(handled=True, reply=context.tr("persona.none"))
                active = manager.active(context.jid)
                lines: list[str] = []
                for name in names:
                    display_name, description = manager.describe(context.jid, name)
                    line = f"{'*' if name == active else ' '} {name}"
                    if display_name and display_name != name:
                        line += f" — {display_name}"
                    if description:
                        line += f": {description}"
                    lines.append(line)
                header = context.tr("persona.list_header")
                return CommandResult(handled=True, reply=header + "\n" + "\n".join(lines))
            if sub in {"reset", "default"}:
                manager.reset(context.jid)
                return CommandResult(
                    handled=True,
                    reply=context.tr("persona.reset", name=self.config.personas.default_persona),
                )
            if sub == "create":
                if not rest:
                    return CommandResult(handled=True, reply=context.tr("persona.usage.create"))
                self._create_persona(context, rest[0], rest[1:])
                return CommandResult(
                    handled=True, reply=context.tr("persona.created", name=rest[0])
                )
            if sub == "delete":
                if not rest:
                    return CommandResult(handled=True, reply=context.tr("persona.usage.delete"))
                self._delete_persona(context, rest[0])
                return CommandResult(
                    handled=True, reply=context.tr("persona.deleted", name=rest[0])
                )
        except Exception as exc:  # noqa: BLE001 - report, never crash
            return CommandResult(handled=True, reply=context.tr("persona.error", error=exc))

        # Otherwise: select a persona by name.
        try:
            manager.select(context.jid, sub)
        except Exception as exc:  # noqa: BLE001
            return CommandResult(handled=True, reply=context.tr("persona.error", error=exc))
        return CommandResult(handled=True, reply=context.tr("persona.switched", name=sub))

    def _create_persona(self, context: CommandContext, name: str, rest: list[str]) -> None:
        manager = context.personas
        assert manager is not None
        create = getattr(manager, "create", None)
        if create is None:
            raise RuntimeError("This persona backend does not support creation")
        create(context.jid, name, " ".join(rest))

    def _delete_persona(self, context: CommandContext, name: str) -> None:
        manager = context.personas
        assert manager is not None
        delete = getattr(manager, "delete", None)
        if delete is None:
            raise RuntimeError("This persona backend does not support deletion")
        delete(context.jid, name)

    # -- skills ----------------------------------------------------------

    def _cmd_skills(self, args: list[str], context: CommandContext) -> CommandResult:
        names = context.available_skills
        rendered = ", ".join(names) if names else context.tr("skills.none")
        return CommandResult(handled=True, reply=context.tr("skills.enabled", names=rendered))

    def _cmd_skill(self, args: list[str], context: CommandContext) -> CommandResult:
        registry = context.skills_registry
        if registry is None:
            return CommandResult(handled=True, reply=context.tr("skill.unavailable"))
        if not args or args[0].lower() == "list":
            return self._skill_list(context, registry)
        sub = args[0].lower()
        if sub not in {"info", "enable", "disable", "delete"}:
            return CommandResult(handled=True, reply=context.tr("skill.usage"))
        if len(args) < 2:
            return CommandResult(handled=True, reply=context.tr("skill.usage"))
        name = args[1].strip()
        registration = registry.get(name)
        if registration is None:
            return CommandResult(handled=True, reply=context.tr("skill.unknown", name=name))
        if sub == "info":
            return self._skill_info(context, registration)

        denied = self._require_dev(context, sub)
        if denied:
            return denied
        if sub == "delete":
            return CommandResult(handled=True, reply=context.tr("skill.delete_staged"))
        enabled = sub == "enable"
        registry.set_enabled(name, enabled)
        if context.skill_state is not None:
            context.skill_state.set_enabled(name, enabled)
        key = "skill.enabled_reply" if enabled else "skill.disabled_reply"
        return CommandResult(handled=True, reply=context.tr(key, name=name))

    def _skill_list(self, context: CommandContext, registry: SkillRegistry) -> CommandResult:
        registrations = registry.all()
        if not registrations:
            return CommandResult(handled=True, reply=context.tr("skills.none"))
        lines = [context.tr("skill.list_header")]
        for registration in registrations:
            status = context.tr(
                "skill.info.enabled" if registration.enabled else "skill.info.disabled"
            )
            lines.append(f"  {registration.name} ({status})")
        return CommandResult(handled=True, reply="\n".join(lines))

    def _skill_info(
        self, context: CommandContext, registration: SkillRegistration
    ) -> CommandResult:
        capabilities = ", ".join(registration.skill.capabilities()) or context.tr("skill.info.none")
        grants = ", ".join(
            f"{grant.capability.value}"
            + (f"({','.join(sorted(grant.targets))})" if grant.targets else "")
            for grant in registration.grants
        ) or context.tr("skill.info.none")
        status = context.tr("skill.info.enabled" if registration.enabled else "skill.info.disabled")
        lines = [
            context.tr("skill.info.header", name=registration.name),
            context.tr("skill.info.status", status=status),
            context.tr("skill.info.description", description=registration.skill.description),
            context.tr("skill.info.capabilities", capabilities=capabilities),
            context.tr("skill.info.grants", grants=grants),
        ]
        return CommandResult(handled=True, reply="\n".join(lines))

    # -- rooms (administrators only) -------------------------------------

    def _cmd_join(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_dev(context, "join")
        if denied:
            return denied
        if not args:
            return CommandResult(handled=True, reply=context.tr("room.join.usage"))
        room_jid = args[0].strip().lower()
        if "@" not in room_jid:
            return CommandResult(handled=True, reply=context.tr("room.invalid_jid"))
        nick = args[1].strip() if len(args) > 1 else self.config.xmpp.nickname
        activation = "address"
        if len(args) > 2:
            parsed = parse_room_setting("activation", args[2])
            if parsed is None:
                return CommandResult(
                    handled=True,
                    reply=context.tr("room.mode.invalid", mode=args[2]),
                )
            activation = parsed
        room = RoomConfig(jid=room_jid, nick=nick, activation=activation)  # type: ignore[arg-type]
        return CommandResult(
            handled=True,
            reply=context.tr("room.joining", room=room_jid, nick=nick),
            join_room=room,
        )

    def _cmd_leave(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_dev(context, "leave")
        if denied:
            return denied
        room_jid = args[0].strip().lower() if args else ""
        if not room_jid and context.current_room is not None:
            room_jid = context.current_room.jid.lower()
        if not room_jid:
            return CommandResult(handled=True, reply=context.tr("room.leave.usage"))
        return CommandResult(
            handled=True,
            reply=context.tr("room.leaving", room=room_jid),
            leave_room=room_jid,
        )

    def _cmd_rooms(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_dev(context, "rooms")
        if denied:
            return denied
        if context.rooms is None:
            return CommandResult(handled=True, reply=context.tr("room.unavailable"))
        rooms = context.rooms.list_rooms()
        if not rooms:
            return CommandResult(handled=True, reply=context.tr("room.none"))
        current = context.current_room.jid.lower() if context.current_room else ""
        lines = [
            f"{'*' if room.jid.lower() == current else ' '} "
            f"{room.jid} (nick: {room.nick}, {room.activation})"
            for room in rooms
        ]
        return CommandResult(
            handled=True,
            reply=context.tr("room.header") + "\n" + "\n".join(lines),
        )

    def _cmd_mode(self, args: list[str], context: CommandContext) -> CommandResult:
        """Change the activation mode of the current room (owner by default).

        Usable from inside a public room: affiliation is visible even when the
        real JID is hidden. ``/mode`` is a convenience alias for
        ``/set activation``.
        """
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        denied = self._require_room_action(context, RoomAction.CHANGE_MODE)
        if denied:
            return denied
        if not args:
            return CommandResult(
                handled=True,
                reply=context.tr("room.mode.current", room=room.jid, mode=room.activation),
            )
        mode = parse_room_setting("activation", args[0])
        if mode is None:
            return CommandResult(
                handled=True,
                reply=context.tr("room.mode.invalid", mode=args[0]),
            )
        return CommandResult(
            handled=True,
            reply=context.tr("room.mode.set", room=room.jid, mode=mode),
            set_room_settings=(room.jid, {"activation": mode}),
        )

    def _cmd_settings(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        policy = context.room_permissions or RoomPermissionPolicy.from_room(room)
        actions = policy.allowed_actions(affiliation=context.affiliation, is_dev=context.is_dev)
        allowed = [spec for spec in ROOM_SETTINGS.values() if spec.action in actions]
        if not allowed:
            return CommandResult(handled=True, reply=context.tr("room.settings.none"))
        lines = [context.tr("room.settings.header", room=room.jid)]
        lines.extend(f"  {spec.key} = {spec.current(room)}" for spec in allowed)
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_set(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        if len(args) < 2:
            return CommandResult(handled=True, reply=context.tr("room.set.usage"))
        key = args[0].strip().lower()
        spec = ROOM_SETTINGS.get(key)
        if spec is None:
            return CommandResult(
                handled=True,
                reply=context.tr("room.set.unknown", key=key),
            )
        denied = self._require_room_action(context, spec.action)
        if denied:
            return denied
        value = spec.parse(args[1])
        if value is None:
            return CommandResult(
                handled=True,
                reply=context.tr(
                    "room.set.invalid",
                    key=key,
                    value=args[1],
                    choices=" | ".join(spec.choices),
                ),
            )
        return CommandResult(
            handled=True,
            reply=context.tr("room.set.done", room=room.jid, key=key, value=value),
            set_room_settings=(room.jid, {key: value}),
        )

    def _cmd_lastseen(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        if not args or context.room_presence_lookup is None:
            return CommandResult(handled=True, reply=context.tr("presence.lastseen.usage"))
        target = " ".join(args).strip()
        if not target:
            return CommandResult(handled=True, reply=context.tr("presence.lastseen.usage"))
        jid = target if "@" in target else ""
        nick = "" if jid else target
        occupant = context.room_presence_lookup.lookup(room.jid, jid=jid, nick=nick)
        if occupant is None:
            return CommandResult(
                handled=True,
                reply=context.tr("presence.lastseen.none", target=target),
            )
        translator = context.translator or get_translator()
        return CommandResult(
            handled=True,
            reply=context.room_presence_lookup.describe(occupant, target, translator),
        )

    def _cmd_permissions(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        policy = context.room_permissions or RoomPermissionPolicy.from_room(room)
        lines = [context.tr("room.permissions.header", room=room.jid)]
        lines.extend(
            f"  {action.value} = {', '.join(sorted(roles))}"
            for action, roles in sorted(policy.roles.items(), key=lambda item: item[0].value)
        )
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_permission(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        denied = self._require_room_action(context, RoomAction.CHANGE_PERMISSIONS)
        if denied:
            return denied
        if len(args) < 2 or args[0].lower() not in {"set", "reset"}:
            return CommandResult(handled=True, reply=context.tr("room.permission.usage"))
        subcommand = args[0].lower()
        action = args[1].strip().lower()
        if action == RoomAction.CHANGE_PERMISSIONS.value:
            return CommandResult(handled=True, reply=context.tr("room.permission.locked"))
        if subcommand == "reset":
            return CommandResult(
                handled=True,
                reply=context.tr("room.permission.reset", action=action),
                set_room_permission=(room.jid, action, None),
            )
        roles: list[str] = []
        for value in args[2:]:
            roles.extend(part for part in re.split(r"[,;\s]+", value) if part)
        try:
            action, roles = validate_permission_override(action, roles)
        except Exception as exc:  # noqa: BLE001 - localised validation error
            return CommandResult(
                handled=True,
                reply=context.tr("room.permission.invalid", error=exc),
            )
        return CommandResult(
            handled=True,
            reply=context.tr("room.permission.set", action=action, roles=",".join(roles)),
            set_room_permission=(room.jid, action, roles),
        )

    def _cmd_triggers(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        denied = self._require_room_action(context, RoomAction.MANAGE_TRIGGERS)
        if denied:
            return denied
        if context.room_triggers is None:
            return CommandResult(handled=True, reply=context.tr("room.trigger.unavailable"))
        views = context.room_triggers.list(room.jid)
        if not views:
            return CommandResult(handled=True, reply=context.tr("room.trigger.none"))
        lines = [context.tr("room.trigger.list_header")]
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
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_trigger(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        denied = self._require_room_action(context, RoomAction.MANAGE_TRIGGERS)
        if denied:
            return denied
        if context.room_triggers is None:
            return CommandResult(handled=True, reply=context.tr("room.trigger.unavailable"))
        if len(args) < 2 or args[0].lower() != "delete":
            return CommandResult(handled=True, reply=context.tr("room.trigger.usage.delete"))
        trigger_id = args[1].strip()
        ok, error = context.room_triggers.delete(
            owner_jid=context.jid,
            actor_key=context.actor_key,
            room_jid=room.jid,
            trigger_id=trigger_id,
            is_moderator=self._is_room_moderator(context),
        )
        if not ok:
            return CommandResult(handled=True, reply=context.tr("room.trigger.error", error=error))
        return CommandResult(handled=True, reply=context.tr("room.trigger.deleted", id=trigger_id))

    def _cmd_subject(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        denied = self._require_room_action(context, RoomAction.SET_SUBJECT)
        if denied:
            return denied
        subject = " ".join(args).strip()
        if not subject:
            return CommandResult(handled=True, reply=context.tr("room.subject.usage"))
        if len(subject) > 200:
            return CommandResult(handled=True, reply=context.tr("room.subject.too_long"))
        return CommandResult(
            handled=True,
            reply=context.tr("room.subject.set", room=room.jid),
            set_room_subject=(room.jid, subject),
        )

    def _cmd_invite(self, args: list[str], context: CommandContext) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("room.mode.not_in_room"))
        denied = self._require_room_action(context, RoomAction.INVITE)
        if denied:
            return denied
        if not args or "@" not in args[0]:
            return CommandResult(handled=True, reply=context.tr("room.invite.usage"))
        jid = args[0].strip().lower()
        reason = " ".join(args[1:]).strip()
        return CommandResult(
            handled=True,
            reply=context.tr("room.invite.sent", room=room.jid, jid=jid),
            invite_room=(room.jid, jid, reason),
        )

    # -- ignore list -----------------------------------------------------

    def _cmd_ignore(self, args: list[str], context: CommandContext) -> CommandResult:
        """Add an ignore entry.

        * ``Name`` / ``nick:Name`` / ``@Name`` — from inside a room, by its owner
          (per-room). The bare form is the natural way for a nick.
        * ``jid`` / ``domain`` — from a DM, by a bot administrator (global).
        """
        if not args:
            return CommandResult(handled=True, reply=self._render_ignore_list(context))
        kind, value = classify_target(args[0], in_room=context.current_room is not None)
        if not value:
            return CommandResult(handled=True, reply=context.tr("ignore.usage"))
        if context.ignore_store is None:
            return CommandResult(handled=True, reply=context.tr("ignore.unavailable"))

        if kind == "nick":
            return self._ignore_nick(context, value)
        return self._ignore_jid(context, kind, value)

    def _ignore_nick(self, context: CommandContext, nick: str) -> CommandResult:
        room = context.current_room
        if room is None:
            return CommandResult(handled=True, reply=context.tr("ignore.nick_in_dm"))
        denied = self._require_room_action(context, RoomAction.IGNORE_NICKS)
        if denied:
            return denied
        assert context.ignore_store is not None
        added = context.ignore_store.add_nick(room.jid, nick)
        key = "ignore.added" if added else "ignore.exists"
        return CommandResult(
            handled=True, reply=context.tr(key, kind="nick", target=nick, room=room.jid)
        )

    def _ignore_jid(self, context: CommandContext, kind: str, value: str) -> CommandResult:
        if not context.is_dev:
            return CommandResult(handled=True, reply=context.tr("ignore.jid_admin_only"))
        assert context.ignore_store is not None
        added = (
            context.ignore_store.add_jid(value)
            if kind == "jid"
            else context.ignore_store.add_domain(value)
        )
        key = "ignore.added" if added else "ignore.exists"
        return CommandResult(handled=True, reply=context.tr(key, kind=kind, target=value, room=""))

    def _cmd_unignore(self, args: list[str], context: CommandContext) -> CommandResult:
        if not args:
            return CommandResult(handled=True, reply=context.tr("ignore.usage"))
        kind, value = classify_target(args[0], in_room=context.current_room is not None)
        if context.ignore_store is None:
            return CommandResult(handled=True, reply=context.tr("ignore.unavailable"))

        if kind == "nick":
            room = context.current_room
            if room is None:
                return CommandResult(handled=True, reply=context.tr("ignore.nick_in_dm"))
            denied = self._require_room_action(context, RoomAction.IGNORE_NICKS)
            if denied:
                return denied
            removed = context.ignore_store.remove_nick(room.jid, value)
            key = "ignore.removed" if removed else "ignore.not_found"
            return CommandResult(
                handled=True, reply=context.tr(key, kind="nick", target=value, room=room.jid)
            )

        if not context.is_dev:
            return CommandResult(handled=True, reply=context.tr("ignore.jid_admin_only"))
        removed = (
            context.ignore_store.remove_jid(value)
            if kind == "jid"
            else context.ignore_store.remove_domain(value)
        )
        key = "ignore.removed" if removed else "ignore.not_found"
        return CommandResult(handled=True, reply=context.tr(key, kind=kind, target=value, room=""))

    def _render_ignore_list(self, context: CommandContext) -> str:
        store = context.ignore_store
        lines = [context.tr("ignore.header")]
        if store is None:
            lines.append("  " + context.tr("ignore.none"))
            return "\n".join(lines)

        room = context.current_room
        if room is not None:
            nicks = store.room_nicks(room.jid)
            lines.append("  " + context.tr("ignore.section_room", room=room.jid))
            if nicks:
                lines.extend(f"    [nick] {n}" for n in nicks)
            else:
                lines.append("    " + context.tr("ignore.none"))
        if context.is_dev:
            lines.append("  " + context.tr("ignore.section_global"))
            if store.jids or store.domains:
                lines.extend(f"    [jid] {j}" for j in sorted(store.jids))
                lines.extend(f"    [domain] {d}" for d in sorted(store.domains))
            else:
                lines.append("    " + context.tr("ignore.none"))
        return "\n".join(lines)

    # -- scheduled tasks -------------------------------------------------

    def _cmd_tasks(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_room_action(context, RoomAction.SCHEDULE_TASKS)
        if denied:
            return denied
        if context.scheduling is None:
            return CommandResult(handled=True, reply=context.tr("schedule.unavailable"))
        room_jid = context.current_room.jid if context.current_room is not None else None
        tasks = context.scheduling.list(
            jid=context.jid, room_jid=room_jid, pm_identity=context.pm_identity
        )
        if not tasks:
            return CommandResult(handled=True, reply=context.tr("schedule.none"))
        lines = [context.tr("schedule.list_header")]
        for stored in tasks:
            task = stored.task
            when = task.schedule or (
                f"every {task.interval_seconds}s" if task.interval_seconds else task.run_at
            )
            flag = "on" if task.notify_if_away else "off"
            lines.append(f"{task.id}: {when} — {task.prompt} (notify_if_away={flag})")
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_task(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_room_action(context, RoomAction.SCHEDULE_TASKS)
        if denied:
            return denied
        if context.scheduling is None:
            return CommandResult(handled=True, reply=context.tr("schedule.unavailable"))
        if not args or args[0].lower() != "delete" or len(args) != 2:
            return CommandResult(handled=True, reply=context.tr("schedule.usage.command"))
        room_jid = context.current_room.jid if context.current_room is not None else None
        task_id = args[1]
        if context.scheduling.delete(
            jid=context.jid,
            room_jid=room_jid,
            task_id=task_id,
            pm_identity=context.pm_identity,
            actor_key=context.actor_key,
            is_moderator=self._is_room_moderator(context),
        ):
            return CommandResult(handled=True, reply=context.tr("schedule.deleted", id=task_id))
        return CommandResult(handled=True, reply=context.tr("schedule.not_found", id=task_id))

    # -- room permissions -------------------------------------------------

    @staticmethod
    def _is_room_moderator(context: CommandContext) -> bool:
        return bool(
            context.current_room is not None
            and (context.is_dev or context.affiliation.strip().lower() in {"owner", "admin"})
        )

    def _require_room_action(
        self, context: CommandContext, action: RoomAction
    ) -> CommandResult | None:
        """Deny a room-wide action unless the sender's role is allowed.

        Outside a room there is nothing to restrict. Inside a room the policy
        defaults to the owner and always allows bot administrators; a room may
        grant the action to ``admin``/``member`` via ``[rooms.permissions]``.
        """
        if context.current_room is None:
            return None
        policy = context.room_permissions or RoomPermissionPolicy.from_room(context.current_room)
        if policy.allows(action, affiliation=context.affiliation, is_dev=context.is_dev):
            return None
        return CommandResult(handled=True, reply=context.tr("room.not_permitted"))

    # -- developer commands ----------------------------------------------

    def _require_dev(self, context: CommandContext, command: str) -> CommandResult | None:
        if not context.is_dev:
            return CommandResult(handled=True, reply=context.tr("dev.restricted", command=command))
        return None

    def _cmd_debug(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_dev(context, "debug")
        if denied:
            return denied
        import json

        return CommandResult(handled=True, reply=json.dumps(context.config.redacted(), indent=2))

    def _cmd_context(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_dev(context, "context")
        if denied:
            return denied
        estimate = context.session.estimator.count_messages(context.session.build_context())
        lines = [
            context.tr("context.tokens", estimate=estimate),
            context.tr("context.budget", budget=context.session.budget),
            context.tr("context.events", events=len(context.session.events)),
        ]
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_history(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_dev(context, "history")
        if denied:
            return denied
        limit = 20
        if args:
            try:
                limit = max(1, min(100, int(args[0])))
            except ValueError:
                return CommandResult(handled=True, reply=context.tr("history.usage"))
        recent = context.session.events[-limit:]
        lines = [
            f"[{event.timestamp}] {event.type} "
            f"{(event.role or event.tool or '').strip()}: "
            f"{(event.content or '').splitlines()[0][:120] if event.content else ''}"
            for event in recent
        ]
        return CommandResult(handled=True, reply="\n".join(lines) or context.tr("history.empty"))

    def _cmd_tier(self, args: list[str], context: CommandContext) -> CommandResult:
        denied = self._require_dev(context, "tier")
        if denied:
            return denied
        tiers = self.config.llm.tiers
        available = [
            name for name in ("light", "standard", "heavy", "vision") if getattr(tiers, name)
        ]
        tier_list = ", ".join(available) if available else context.tr("tier.default_model")
        lines = [
            context.tr("tier.active", tier=context.tier),
            context.tr("tier.configured", tiers=tier_list),
        ]
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_usage(self, args: list[str], context: CommandContext) -> CommandResult:
        snapshot = context.quota
        if snapshot is None or not snapshot.enabled:
            return CommandResult(handled=True, reply=context.tr("usage.disabled"))
        show_all = bool(args and args[0].lower() == "all" and context.is_dev)
        lines = [
            context.tr("usage.day", day=snapshot.day),
            context.tr(
                "usage.global",
                used=snapshot.global_usage.total,
                limit=snapshot.daily_limit or "∞",
            ),
        ]
        if show_all:
            lines.append(context.tr("usage.room", used=snapshot.room_usage.total))
        else:
            lines.append(
                context.tr(
                    "usage.user",
                    used=snapshot.user_usage.total,
                    limit=snapshot.user_daily_limit or "∞",
                )
            )
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_cost(self, args: list[str], context: CommandContext) -> CommandResult:
        snapshot = context.quota
        if snapshot is None or not snapshot.costs_enabled:
            return CommandResult(handled=True, reply=context.tr("cost.disabled"))
        show_all = bool(args and args[0].lower() == "all" and context.is_dev)
        lines = [
            context.tr("cost.day", day=snapshot.day),
            context.tr("cost.global", cost=f"{snapshot.global_usage.cost_usd:.4f}"),
        ]
        if show_all:
            lines.append(context.tr("cost.room", cost=f"{snapshot.room_usage.cost_usd:.4f}"))
        else:
            lines.append(context.tr("cost.user", cost=f"{snapshot.user_usage.cost_usd:.4f}"))
        return CommandResult(handled=True, reply="\n".join(lines))

    def _cmd_raw(self, args: list[str], context: CommandContext) -> CommandResult:
        if not context.is_dev or not self.config.security.allow_raw_xml:
            return CommandResult(handled=True, reply=context.tr("raw.disabled"))
        if context.raw_snapshot is None:
            return CommandResult(handled=True, reply=context.tr("raw.unavailable"))
        raw = context.raw_snapshot()
        if not raw:
            return CommandResult(handled=True, reply=context.tr("raw.empty"))
        return CommandResult(handled=True, reply=context.tr("raw.stanza", raw=raw))
