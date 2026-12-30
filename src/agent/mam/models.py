"""Transport-neutral MAM query records."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class MAMMessage:
    archive_id: str = ""
    stanza_id: str = ""
    message_id: str = ""
    timestamp: str = ""
    sender: str = ""
    recipient: str = ""
    role: str = "user"
    body: str = ""
    message_type: str = "chat"


@dataclass
class MAMResult:
    messages: list[MAMMessage] = field(default_factory=list)
    complete: bool = True
    has_more: bool = False
    supported: bool = True
    error: str = ""
    query_id: str = ""
