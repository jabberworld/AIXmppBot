"""Per-room access levels and XEP-0317 Hats grants for Nextcloud data."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.errors import AgentError

log = logging.getLogger(__name__)

RESOURCES: tuple[str, ...] = ("contacts", "calendar", "tasks", "notes")
LEVELS: tuple[str, ...] = ("none", "read", "full")
ROLES: tuple[str, ...] = ("owner", "admin", "member", "none")
_LEVEL_RANK = {level: index for index, level in enumerate(LEVELS)}
_DEFAULT_ROLE_LEVELS: dict[str, dict[str, str]] = {
    "owner": {resource: "full" for resource in RESOURCES},
    "admin": {resource: "full" for resource in RESOURCES},
    "member": {resource: "read" for resource in RESOURCES},
    "none": {resource: "none" for resource in RESOURCES},
}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SELECTOR_MAX = 512


class NextcloudAccessError(AgentError):
    """Invalid access-policy operation (safe code + params for i18n)."""

    def __init__(self, code: str, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.params = params


def default_role_levels(role: str) -> dict[str, str]:
    normalized = role.strip().lower()
    if normalized not in _DEFAULT_ROLE_LEVELS:
        normalized = "none"
    return dict(_DEFAULT_ROLE_LEVELS[normalized])


def full_levels() -> dict[str, str]:
    return {resource: "full" for resource in RESOURCES}


def level_allows(level: str, required: str) -> bool:
    current = _LEVEL_RANK.get(level.strip().lower(), 0)
    needed = _LEVEL_RANK.get(required.strip().lower(), 99)
    if needed == 99:
        return False
    return current >= needed


def _validate_resource(value: str) -> str:
    resource = value.strip().lower()
    if resource not in RESOURCES:
        raise NextcloudAccessError("invalid_resource", resource=value)
    return resource


def _validate_level(value: str) -> str:
    level = value.strip().lower()
    if level not in LEVELS:
        raise NextcloudAccessError("invalid_level", level=value)
    return level


def _validate_role(value: str) -> str:
    role = value.strip().lower()
    if role not in ROLES:
        raise NextcloudAccessError("invalid_role", role=value)
    return role


def resolve_hat_selector(value: str, known_hats: Sequence[tuple[str, str]] = ()) -> str:
    """Resolve a user supplied hat title/URI into a stored selector."""
    raw = str(value or "").strip()
    if not raw or len(raw) > _SELECTOR_MAX or _CONTROL_RE.search(raw):
        raise NextcloudAccessError("invalid_hat")
    for uri, _title in known_hats:
        if uri and raw == uri:
            return f"uri:{uri}"
    if "://" in raw or raw.lower().startswith(("urn:", "tag:", "xmpp:")):
        return f"uri:{raw}"
    matches = [
        (uri, title)
        for uri, title in known_hats
        if uri and title and raw.casefold() == title.casefold()
    ]
    if len(matches) > 1:
        options = ", ".join(uri for uri, _ in matches)
        raise NextcloudAccessError("hat_ambiguous", hat=raw, options=options)
    if len(matches) == 1:
        return f"uri:{matches[0][0]}"
    return f"title:{raw.casefold()}"


def _hat_matches(selector: str, hats: Sequence[tuple[str, str]]) -> bool:
    if selector.startswith("uri:"):
        target = selector[4:]
        return any(uri == target for uri, _title in hats)
    if selector.startswith("title:"):
        target = selector[6:].casefold()
        return any(title and title.casefold() == target for _uri, title in hats)
    return False


@dataclass
class NextcloudAccessStore:
    path: Path
    rooms: dict[str, dict[str, dict[str, dict[str, str]]]] = field(default_factory=dict)
    public_rooms: set[str] = field(default_factory=set)

    def load(self) -> NextcloudAccessStore:
        self.rooms = {}
        self.public_rooms = set()
        if not self.path.is_file():
            return self
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            log.warning("Ignoring corrupt Nextcloud access store at %s", self.path)
            return self
        rooms = raw.get("rooms", {}) if isinstance(raw, dict) else {}
        public_raw = raw.get("public_rooms", []) if isinstance(raw, dict) else []
        if isinstance(public_raw, list):
            self.public_rooms = {
                str(item).strip().lower()
                for item in public_raw
                if isinstance(item, str) and str(item).strip()
            }
        if not isinstance(rooms, dict):
            return self
        for room_jid, room_data in rooms.items():
            if not isinstance(room_data, dict):
                continue
            normalized: dict[str, dict[str, dict[str, str]]] = {"roles": {}, "hats": {}}
            roles_raw = room_data.get("roles", {})
            if isinstance(roles_raw, dict):
                for resource, mapping in roles_raw.items():
                    if resource not in RESOURCES or not isinstance(mapping, dict):
                        continue
                    cleaned_roles = {
                        role: level
                        for role, level in mapping.items()
                        if role in ROLES and level in LEVELS
                    }
                    if cleaned_roles:
                        normalized["roles"][resource] = cleaned_roles
            hats_raw = room_data.get("hats", {})
            if isinstance(hats_raw, dict):
                for resource, mapping in hats_raw.items():
                    if resource not in RESOURCES or not isinstance(mapping, dict):
                        continue
                    cleaned_hats = {
                        selector: level
                        for selector, level in mapping.items()
                        if isinstance(selector, str) and selector and level in {"read", "full"}
                    }
                    if cleaned_hats:
                        normalized["hats"][resource] = cleaned_hats
            if normalized["roles"] or normalized["hats"]:
                self.rooms[str(room_jid).strip().lower()] = normalized
        return self

    def room_for(self, room_jid: str) -> dict[str, dict[str, dict[str, str]]]:
        return self.rooms.get(room_jid.strip().lower(), {"roles": {}, "hats": {}})

    def set_room(self, room_jid: str, data: dict[str, dict[str, dict[str, str]]]) -> None:
        room = room_jid.strip().lower()
        if not data["roles"] and not data["hats"]:
            self.rooms.pop(room, None)
        else:
            self.rooms[room] = data
        self._flush()

    def set_public_room(self, room_jid: str, enabled: bool) -> None:
        room = room_jid.strip().lower()
        if enabled:
            self.public_rooms.add(room)
        else:
            self.public_rooms.discard(room)
        self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(
                {"rooms": self.rooms, "public_rooms": sorted(self.public_rooms)},
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)


class NextcloudAccessPolicy:
    def __init__(self, store: NextcloudAccessStore) -> None:
        self.store = store

    def full_levels(self) -> dict[str, str]:
        return full_levels()

    def resolve_levels(
        self,
        room_jid: str,
        *,
        affiliation: str = "",
        is_dev: bool = False,
        hats: Sequence[tuple[str, str]] = (),
    ) -> dict[str, str]:
        if is_dev:
            return full_levels()
        role = affiliation.strip().lower()
        if role not in _DEFAULT_ROLE_LEVELS:
            role = "none"
        levels = default_role_levels(role)
        room = self.store.room_for(room_jid)
        for resource, overrides in room["roles"].items():
            if role in overrides:
                levels[resource] = overrides[role]
        for resource, rules in room["hats"].items():
            for selector, level in rules.items():
                if not _hat_matches(selector, hats):
                    continue
                if _LEVEL_RANK[level] > _LEVEL_RANK[levels[resource]]:
                    levels[resource] = level
        return levels

    def public_enabled(self, room_jid: str) -> bool:
        return room_jid.strip().lower() in self.store.public_rooms

    def set_public_access(self, room_jid: str, enabled: bool) -> None:
        room = room_jid.strip().lower()
        if not room:
            raise NextcloudAccessError("room_required")
        self.store.set_public_room(room, enabled)

    def list_access(self, room_jid: str) -> dict[str, Any]:
        room = self.store.room_for(room_jid)
        return {
            "room": room_jid.strip().lower(),
            "resources": list(RESOURCES),
            "levels": list(LEVELS),
            "defaults": {role: default_role_levels(role) for role in ROLES},
            "role_overrides": {key: dict(value) for key, value in room["roles"].items()},
            "hat_rules": {key: dict(value) for key, value in room["hats"].items()},
            "public_enabled": self.public_enabled(room_jid),
        }

    def set_role(self, room_jid: str, resource: str, role: str, level: str) -> None:
        res = _validate_resource(resource)
        role_name = _validate_role(role)
        level_name = _validate_level(level)
        room = self._copy_room(room_jid)
        roles = room["roles"].setdefault(res, {})
        if level_name == _DEFAULT_ROLE_LEVELS[role_name][res]:
            roles.pop(role_name, None)
        else:
            roles[role_name] = level_name
        if not roles:
            room["roles"].pop(res, None)
        self.store.set_room(room_jid, room)

    def reset_role(self, room_jid: str, resource: str, role: str) -> bool:
        res = _validate_resource(resource)
        role_name = _validate_role(role)
        room = self._copy_room(room_jid)
        roles = room["roles"].get(res)
        if not roles or role_name not in roles:
            return False
        roles.pop(role_name)
        if not roles:
            room["roles"].pop(res, None)
        self.store.set_room(room_jid, room)
        return True

    def set_hat(
        self,
        room_jid: str,
        resource: str,
        hat: str,
        level: str,
        known_hats: Sequence[tuple[str, str]] = (),
    ) -> str:
        res = _validate_resource(resource)
        level_name = _validate_level(level)
        selector = resolve_hat_selector(hat, known_hats)
        room = self._copy_room(room_jid)
        if level_name == "none":
            room["hats"].get(res, {}).pop(selector, None)
            if not room["hats"].get(res):
                room["hats"].pop(res, None)
        else:
            room["hats"].setdefault(res, {})[selector] = level_name
        self.store.set_room(room_jid, room)
        return selector

    def reset_hat(
        self,
        room_jid: str,
        resource: str,
        hat: str,
        known_hats: Sequence[tuple[str, str]] = (),
    ) -> bool:
        res = _validate_resource(resource)
        selector = resolve_hat_selector(hat, known_hats)
        room = self._copy_room(room_jid)
        rules = room["hats"].get(res)
        if not rules or selector not in rules:
            return False
        rules.pop(selector)
        if not rules:
            room["hats"].pop(res, None)
        self.store.set_room(room_jid, room)
        return True

    def reset_resource(self, room_jid: str, resource: str) -> bool:
        res = _validate_resource(resource)
        room = self._copy_room(room_jid)
        changed = False
        if room["roles"].pop(res, None) is not None:
            changed = True
        if room["hats"].pop(res, None) is not None:
            changed = True
        if changed:
            self.store.set_room(room_jid, room)
        return changed

    def reset_all(self, room_jid: str) -> bool:
        if room_jid.strip().lower() not in self.store.rooms:
            return False
        self.store.set_room(room_jid, {"roles": {}, "hats": {}})
        return True

    def _copy_room(self, room_jid: str) -> dict[str, dict[str, dict[str, str]]]:
        source = self.store.rooms.get(room_jid.strip().lower(), {"roles": {}, "hats": {}})
        return {
            "roles": {key: dict(value) for key, value in source.get("roles", {}).items()},
            "hats": {key: dict(value) for key, value in source.get("hats", {}).items()},
        }
