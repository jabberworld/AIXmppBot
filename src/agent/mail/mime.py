"""Safe MIME parsing and outbound message construction for email."""

from __future__ import annotations

import re
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses, make_msgid, parseaddr
from typing import Any

from agent.mail.models import MailAttachment, MailDetail, MailSummary
from agent.net.extract import html_to_text
from agent.security.injection import sanitize_external
from agent.security.secrets import looks_like_secret

_ALLOWED_ATTACHMENT_TYPES = {
    "text/plain": ("text", "plain"),
    "text/markdown": ("text", "markdown"),
    "text/csv": ("text", "csv"),
    "application/json": ("application", "json"),
}
_TEXT_MIME = {"text/plain", "text/markdown", "text/csv", "text/html"}
_MAX_PARTS = 80
_MAX_DEPTH = 8
_EMAIL_RE = re.compile(r"^[^@\s<>()\[\],;:\\\"]+@[^@\s<>()\[\],;:\\\"]+$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MSG_ID_RE = re.compile(r"<([^<>\s]+)>")


@dataclass(frozen=True)
class MimeLimits:
    max_message_bytes: int = 2 * 1024 * 1024
    max_body_chars: int = 30000
    max_attachment_bytes: int = 512 * 1024
    max_attachment_chars: int = 12000
    max_attachments: int = 10
    max_recipients: int = 10
    max_outbound_body_chars: int = 100000
    max_outbound_attachments: int = 5
    max_outbound_attachment_bytes: int = 1024 * 1024


class MimeError(ValueError):
    """Safe validation/parse failure (message has no secret/raw server data)."""


def clean_header(value: str, *, limit: int = 1000) -> str:
    return sanitize_external(
        str(value or "").replace("\r", " ").replace("\n", " "), max_chars=limit
    )


def message_ids(value: str) -> tuple[str, ...]:
    raw = str(value or "")
    found = _MSG_ID_RE.findall(raw)
    if found:
        return tuple(item.strip().lower() for item in found if item.strip())
    return tuple(
        item.strip().strip("<>").lower() for item in raw.split() if item.strip().strip("<>")
    )


def parse_message(
    raw: bytes,
    *,
    uid: str,
    folder: str = "INBOX",
    flags: tuple[str, ...] = (),
    limits: MimeLimits | None = None,
    include_attachment_text: bool = True,
) -> MailDetail:
    limits = limits or MimeLimits()
    if len(raw) > limits.max_message_bytes:
        raise MimeError("message exceeds the configured size limit")
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception as exc:  # noqa: BLE001 - malformed mail must not crash
        raise MimeError("could not parse message") from exc
    headers = {
        "message_id": clean_header(message.get("Message-ID", "")),
        "in_reply_to": clean_header(message.get("In-Reply-To", "")),
        "references": clean_header(message.get("References", "")),
        "date": clean_header(message.get("Date", "")),
        "from": clean_header(message.get("From", "")),
        "to": clean_header(message.get("To", "")),
        "cc": clean_header(message.get("Cc", "")),
        "subject": clean_header(message.get("Subject", "")),
    }
    summary = MailSummary(
        uid=str(uid),
        folder=folder,
        message_id=headers["message_id"],
        subject=headers["subject"],
        sender=headers["from"],
        recipients=headers["to"],
        date=headers["date"],
        flags=tuple(flags),
        size=len(raw),
        in_reply_to=headers["in_reply_to"],
        references=headers["references"],
    )
    plain: list[str] = []
    html: list[str] = []
    attachments: list[MailAttachment] = []
    part_count = 0

    def visit(part: Any, depth: int, parent_attachment: bool) -> None:
        nonlocal part_count
        if depth > _MAX_DEPTH or part_count >= _MAX_PARTS:
            return
        part_count += 1
        content_type = str(part.get_content_type()).lower()
        disposition = str(part.get_content_disposition() or "").lower()
        filename = part.get_filename() or ""
        is_attachment = parent_attachment or disposition == "attachment" or bool(filename)
        payload = part.get_payload(decode=True) if not part.is_multipart() else None
        if part.is_multipart():
            for child in part.iter_parts():
                visit(child, depth + 1, is_attachment)
            return
        data = payload if isinstance(payload, bytes) else b""
        if is_attachment:
            if len(attachments) >= limits.max_attachments:
                return
            name = clean_header(filename or f"attachment-{len(attachments) + 1}", limit=200)
            text = ""
            if (
                include_attachment_text
                and content_type in _TEXT_MIME
                and len(data) <= limits.max_attachment_bytes
            ):
                text = _decode_text(data, part)
                if content_type == "text/html":
                    text = html_to_text(text)
                text = sanitize_external(text, max_chars=limits.max_attachment_chars)
            attachments.append(
                MailAttachment(
                    filename=name,
                    content_type=content_type,
                    size=len(data),
                    text=text,
                )
            )
            return
        if content_type not in {"text/plain", "text/html", "text/markdown"}:
            return
        if len(data) > limits.max_body_chars * 8:
            data = data[: limits.max_body_chars * 8]
        decoded = _decode_text(data, part)
        if content_type == "text/html":
            html.append(decoded)
        else:
            plain.append(decoded)

    if message.is_multipart():
        for child in message.iter_parts():
            visit(child, 1, False)
    else:
        visit(message, 0, False)
    if plain:
        body = "\n\n".join(item for item in plain if item.strip())
    elif html:
        body = html_to_text("\n".join(html))
    else:
        body = ""
    body = sanitize_external(body, max_chars=limits.max_body_chars)
    return MailDetail(
        summary=summary,
        body_text=body,
        cc=headers["cc"],
        attachments=tuple(attachments),
        headers=headers,
    )


def _decode_text(data: bytes, part: Any) -> str:
    charset = part.get_content_charset() or "utf-8"
    try:
        return data.decode(charset, errors="replace")
    except (LookupError, UnicodeError):
        return data.decode("utf-8", errors="replace")


def build_outbound(
    *,
    from_email: str,
    display_name: str = "",
    to: list[str],
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    subject: str,
    body: str,
    attachments: list[dict[str, Any]] | None = None,
    in_reply_to: str = "",
    references: str = "",
    limits: MimeLimits | None = None,
) -> tuple[EmailMessage, list[str], str]:
    limits = limits or MimeLimits()
    sender = validate_email(from_email)
    to_list = _normalize_addresses(to, limits.max_recipients)
    cc_list = _normalize_addresses(cc or [], limits.max_recipients)
    bcc_list = _normalize_addresses(bcc or [], limits.max_recipients)
    recipients = list(dict.fromkeys(to_list + cc_list + bcc_list))
    if not recipients:
        raise MimeError("at least one recipient is required")
    if len(recipients) > limits.max_recipients:
        raise MimeError(f"too many recipients (max {limits.max_recipients})")
    if "\r" in subject or "\n" in subject or _CONTROL_RE.search(subject):
        raise MimeError("subject contains control characters")
    cleaned_subject = clean_header(subject, limit=300)
    if not cleaned_subject:
        raise MimeError("subject is required")
    if not isinstance(body, str) or not body.strip():
        raise MimeError("message body is required")
    if len(body) > limits.max_outbound_body_chars:
        raise MimeError("message body is too large")
    if looks_like_secret(body):
        raise MimeError("message body looks like it contains a secret")
    message = EmailMessage(policy=policy.SMTP)
    if display_name:
        message["From"] = f"{clean_header(display_name, limit=120)} <{sender}>"
    else:
        message["From"] = sender
    message["To"] = ", ".join(to_list)
    if cc_list:
        message["Cc"] = ", ".join(cc_list)
    message["Subject"] = cleaned_subject
    message["Date"] = formatdate(localtime=True)
    domain = sender.rsplit("@", 1)[-1] or "localhost"
    msgid = make_msgid(domain=domain)
    message["Message-ID"] = msgid
    reply_to = clean_header(in_reply_to, limit=500)
    refs = clean_header(references, limit=2000)
    if reply_to:
        if not message_ids(reply_to):
            raise MimeError("invalid In-Reply-To message id")
        message["In-Reply-To"] = reply_to
    if refs:
        message["References"] = refs
    message.set_content(body, subtype="plain", charset="utf-8")
    total = 0
    items = attachments or []
    if len(items) > limits.max_outbound_attachments:
        raise MimeError(f"too many attachments (max {limits.max_outbound_attachments})")
    for item in items:
        if not isinstance(item, dict):
            raise MimeError("attachment must be an object")
        filename = validate_filename(str(item.get("filename", "")))
        content_type = str(item.get("content_type", "text/plain")).strip().lower()
        if content_type not in _ALLOWED_ATTACHMENT_TYPES:
            raise MimeError(f"unsupported attachment content type: {content_type}")
        content = str(item.get("content", ""))
        if not isinstance(item.get("content", ""), str):
            raise MimeError("attachment content must be text")
        if looks_like_secret(content):
            raise MimeError("attachment looks like it contains a secret")
        data = content.encode("utf-8")
        if len(data) > limits.max_outbound_attachment_bytes:
            raise MimeError("attachment is too large")
        total += len(data)
        if total > limits.max_outbound_attachment_bytes:
            raise MimeError("attachments exceed the total size limit")
        maintype, subtype = _ALLOWED_ATTACHMENT_TYPES[content_type]
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return message, recipients, msgid


def validate_email(value: str) -> str:
    raw = str(value or "").strip()
    if not raw or _CONTROL_RE.search(raw) or "\r" in raw or "\n" in raw:
        raise MimeError("invalid email address")
    _name, addr = parseaddr(raw)
    addr = addr.strip()
    if not addr or len(addr) > 254 or not _EMAIL_RE.fullmatch(addr):
        raise MimeError("invalid email address")
    return addr


def validate_recipients(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_values = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, list):
        raw_values = [str(item).strip() for item in value if str(item).strip()]
    else:
        raise MimeError("recipients must be a list or comma-separated string")
    return [validate_email(item) for item in raw_values]


def validate_filename(value: str) -> str:
    name = str(value or "").strip()
    if (
        not name
        or len(name) > 120
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or _CONTROL_RE.search(name)
        or "\r" in name
        or "\n" in name
    ):
        raise MimeError("invalid attachment filename")
    return name


def _normalize_addresses(values: list[str], max_count: int) -> list[str]:
    result: list[str] = []
    for raw in values:
        result.append(validate_email(raw))
        if len(result) > max_count:
            raise MimeError(f"too many recipients (max {max_count})")
    return result


def parse_recipient_header(value: str) -> list[str]:
    result: list[str] = []
    for _name, addr in getaddresses([str(value or "")]):
        addr = addr.strip()
        if addr and "@" in addr:
            result.append(addr.lower())
    return result
