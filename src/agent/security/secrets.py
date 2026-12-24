"""Simple secret-shape detection shared by memory and upload tools."""

from __future__ import annotations

import re

_SECRET_PATTERNS = [
    re.compile(r"\b(sk|pk|ghp|gho|ghu|ghs|xox[baprs])[_-][A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b[A-Za-z0-9_]{20,}\.[A-Za-z0-9_]{20,}\.[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)\b(api[_-]?key|password|secret|token)\b\s*[:=]\s*\S+"),
]


def looks_like_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)
