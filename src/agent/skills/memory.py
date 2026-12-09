"""Built-in memory skills: ``memory_store`` and ``memory_recall`` (SPEC §22).

Memory is scope-isolated: in a DM each skill derives its storage key from
``context.jid`` and can only ever touch that caller's own ``memory.md``. In a
MUC it uses the shared room memory (``context.room_jid``), matching the
long-term memory injected into the prompt and preventing a user's private DM
memory from leaking into a room. Alice can never read or write Bob's DM memory
even if the LLM asks her to (SPEC §57).

Secrets are never stored: content that looks like a credential is rejected.
"""

from __future__ import annotations

import re
from typing import Any

from agent.memory.store import MemoryStore, jid_to_dirname
from agent.skills.base import BaseSkill, SkillContext, SkillResult

_SECRET_PATTERNS = [
    re.compile(r"\b(sk|pk|ghp|gho|ghu|ghs|xox[baprs])[_-][A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b[A-Za-z0-9_]{20,}\.[A-Za-z0-9_]{20,}\.[A-Za-z0-9_-]{20,}\b"),  # JWT
    re.compile(r"(?i)\b(api[_-]?key|password|secret|token)\b\s*[:=]\s*\S+"),
]


def looks_like_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def user_memory_key(jid: str) -> str:
    return f"users/{jid_to_dirname(jid)}/memory.md"


def room_memory_key(room_jid: str) -> str:
    return f"rooms/{jid_to_dirname(room_jid)}/memory.md"


def room_pm_memory_key(room_jid: str, identity: str) -> str:
    return f"rooms/{jid_to_dirname(room_jid)}/pm/{jid_to_dirname(identity)}/memory.md"


def memory_key(jid: str, room_jid: str | None = None, pm_identity: str = "") -> str:
    """Return the memory key for the current scope.

    In a room, every occupant reads and writes the shared room memory; in a DM
    the key is the caller's own memory. This keeps the memory tools consistent
    with the long-term memory injected into the system prompt and prevents a
    user's private DM memory from leaking into a public room.
    """
    if room_jid and pm_identity:
        return room_pm_memory_key(room_jid, pm_identity)
    if room_jid:
        return room_memory_key(room_jid)
    return user_memory_key(jid)


class MemoryStoreSkill(BaseSkill):
    skill_name = "memory_store"
    skill_description = (
        "Store a durable fact or preference in the current scope's long-term "
        "memory (the user's own memory in a DM, the shared room memory in a "
        "group chat). Use for stable preferences, ongoing projects and explicit "
        "requests to remember something. Never store secrets."
    )
    schema = {
        "type": "object",
        "properties": {
            "content": {
                "type": "string",
                "description": "The fact to remember, written as a short sentence.",
            },
            "category": {
                "type": "string",
                "description": "Optional grouping label (e.g. 'preference').",
            },
        },
        "required": ["content"],
        "additionalProperties": False,
    }

    def __init__(self, memory: MemoryStore) -> None:
        self.memory = memory

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        from agent.i18n import get_translator

        tr = get_translator()
        content = str(arguments["content"]).strip()
        if not content:
            return SkillResult.failure(tr.t("memory.nothing"))
        if looks_like_secret(content):
            return SkillResult.failure(tr.t("memory.secret_refused"))
        category = str(arguments.get("category", "")).strip()
        self.memory.add_entry(
            memory_key(context.jid, context.room_jid, context.pm_identity),
            content,
            category=category,
            source="tool",
        )
        return SkillResult.success(tr.t("memory.stored"), stored=content, category=category or None)


class MemoryRecallSkill(BaseSkill):
    skill_name = "memory_recall"
    skill_description = (
        "Recall recent entries or search the current scope's long-term memory "
        "(the user's own memory in a DM, the shared room memory in a group chat). "
        "Use when the user asks what you remember."
    )
    schema = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Optional substring to filter memory entries.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "description": "Maximum number of entries to return.",
            },
        },
        "additionalProperties": False,
    }

    def __init__(self, memory: MemoryStore, *, default_limit: int = 100) -> None:
        self.memory = memory
        self.default_limit = max(1, min(200, default_limit))

    async def execute(self, arguments: dict[str, Any], context: SkillContext) -> SkillResult:
        from agent.i18n import get_translator

        if context.room_jid and context.pm_identity:
            keys = [
                room_pm_memory_key(context.room_jid, context.pm_identity),
                room_memory_key(context.room_jid),
            ]
        else:
            keys = [memory_key(context.jid, context.room_jid)]
        limit = int(arguments.get("limit", self.default_limit))
        limit = max(1, min(200, limit))
        query = str(arguments.get("query", "") or "").strip()
        entries = []
        seen: set[str] = set()
        for key in dict.fromkeys(keys):
            found = (
                self.memory.search(key, query, limit=limit)
                if query
                else self.memory.recent(key, limit=limit)
            )
            for entry in found:
                if entry.content not in seen:
                    entries.append(entry)
                    seen.add(entry.content)
            if len(entries) >= limit:
                break
        entries = entries[:limit]
        if not entries:
            return SkillResult.success(get_translator().t("memory.empty"))
        stored = "\n".join(entry.to_markdown() for entry in entries)
        return SkillResult.success(stored, memory=stored, entries=len(entries))
