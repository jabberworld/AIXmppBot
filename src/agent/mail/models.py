"""Data records shared by email backends, service and skill."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class MailAttachment:
    filename: str
    content_type: str
    size: int
    text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "content_type": self.content_type,
            "size": self.size,
            "text": self.text,
        }


@dataclass(frozen=True)
class MailSummary:
    uid: str
    folder: str = "INBOX"
    message_id: str = ""
    subject: str = ""
    sender: str = ""
    recipients: str = ""
    date: str = ""
    flags: tuple[str, ...] = ()
    size: int = 0
    snippet: str = ""
    in_reply_to: str = ""
    references: str = ""

    def to_dict(self, *, snippet: bool = True) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "folder": self.folder,
            "message_id": self.message_id,
            "subject": self.subject,
            "from": self.sender,
            "to": self.recipients,
            "date": self.date,
            "flags": list(self.flags),
            "size": self.size,
            "snippet": self.snippet[:500] if snippet else "",
            "in_reply_to": self.in_reply_to,
            "references": self.references,
        }


@dataclass(frozen=True)
class MailDetail:
    summary: MailSummary
    body_text: str = ""
    cc: str = ""
    attachments: tuple[MailAttachment, ...] = ()
    headers: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = self.summary.to_dict()
        data.update(
            {
                "body_text": self.body_text,
                "cc": self.cc,
                "attachments": [item.to_dict() for item in self.attachments],
            }
        )
        return data


@dataclass(frozen=True)
class MailCursor:
    folder: str = "INBOX"
    uidvalidity: str = ""
    last_uid: str = ""
    uids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "folder": self.folder,
            "uidvalidity": self.uidvalidity,
            "last_uid": self.last_uid,
            "uids": list(self.uids),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MailCursor:
        raw_uids = data.get("uids")
        return cls(
            folder=str(data.get("folder", "INBOX") or "INBOX"),
            uidvalidity=str(data.get("uidvalidity", "")),
            last_uid=str(data.get("last_uid", "")),
            uids=tuple(str(item) for item in raw_uids) if isinstance(raw_uids, list) else (),
        )
