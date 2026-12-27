"""Email accounts, MIME safety, watches, sending and reply tracking."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from agent.mail.backends import MailError, StdlibMailBackend
from agent.mail.mime import (
    MimeError,
    MimeLimits,
    build_outbound,
    message_ids,
    parse_message,
    validate_email,
    validate_recipients,
)
from agent.mail.models import MailCursor, MailDetail, MailSummary
from agent.mail.service import MailService
from agent.mail.store import (
    MailAccount,
    MailAccountStore,
    MailWatchStore,
    ReplyTrackStore,
    user_account_scope,
)
from agent.security.credentials import Redactor


def _raw_mail(
    *,
    sender: str = "Bob <bob@example.com>",
    to: str = "alice@example.com",
    subject: str = "Hello",
    body: str = "Plain body",
    msgid: str = "<msg-1@example.com>",
    in_reply_to: str = "",
    references: str = "",
    html: str = "",
    attachment: tuple[str, str, str] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = "Wed, 10 Dec 2026 10:00:00 +0000"
    if msgid:
        msg["Message-ID"] = msgid
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    if attachment is not None:
        filename, mime, content = attachment
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(content.encode(), maintype=maintype, subtype=subtype, filename=filename)
    return msg.as_bytes()


class FakeMailBackend:
    def __init__(self) -> None:
        self.folders: tuple[str, ...] = ("INBOX", "Archive", "Sent")
        self.messages: dict[tuple[str, str], dict[int, dict[str, Any]]] = {}
        self.sent: list[tuple[EmailMessage, list[str]]] = []
        self.test_calls: list[str] = []
        self.test_error: MailError | None = None
        self.send_error: MailError | None = None
        self.fail_poll = False
        self._uid = 0
        self.limits = MimeLimits()

    def add_raw(
        self,
        scope: str,
        folder: str,
        raw: bytes,
        *,
        uid: int | None = None,
        flags: tuple[str, ...] = (),
    ) -> int:
        self._uid += 1
        value = uid if uid is not None else self._uid
        self.messages.setdefault((scope, folder), {})[value] = {
            "raw": raw,
            "flags": set(flags),
        }
        self._uid = max(self._uid, value)
        return value

    def _folder_items(self, scope: str, folder: str) -> list[tuple[int, dict[str, Any]]]:
        return sorted(self.messages.get((scope, folder), {}).items())

    def _summary(self, scope: str, folder: str, uid: int, item: dict[str, Any]) -> MailSummary:
        detail = parse_message(
            item["raw"],
            uid=str(uid),
            folder=folder,
            flags=tuple(sorted(item["flags"])),
            limits=self.limits,
        )
        snippet = detail.body_text[:200]
        return replace(detail.summary, snippet=snippet)

    async def test_connection(self, account: MailAccount) -> None:
        if self.test_error is not None:
            raise self.test_error
        self.test_calls.append(account.scope)

    async def list_folders(self, account: MailAccount) -> list[str]:
        if account.protocol == "pop3":
            return ["INBOX"]
        return list(self.folders)

    async def list_messages(
        self,
        account: MailAccount,
        folder: str,
        *,
        query: str = "",
        unread: bool = False,
        since: str = "",
        until: str = "",
        limit: int = 20,
    ) -> list[MailSummary]:
        del since, until
        items = self._folder_items(account.scope, folder)
        result: list[MailSummary] = []
        for uid, item in reversed(items):
            summary = self._summary(account.scope, folder, uid, item)
            if self.fail_poll:
                raise MailError("poll failed")
            if unread and "\\Seen" in item["flags"]:
                continue
            if (
                query
                and query.casefold()
                not in (summary.subject + " " + summary.sender + " " + summary.snippet).casefold()
            ):
                continue
            result.append(summary)
            if len(result) >= limit:
                break
        return result

    async def get_message(
        self,
        account: MailAccount,
        folder: str,
        uid: str,
        *,
        include_attachment_text: bool = True,
    ) -> MailDetail:
        item = self.messages.get((account.scope, folder), {}).get(int(uid))
        if item is None:
            raise MailError("message not found")
        return parse_message(
            item["raw"],
            uid=str(uid),
            folder=folder,
            flags=tuple(sorted(item["flags"])),
            limits=self.limits,
            include_attachment_text=include_attachment_text,
        )

    async def set_flag(
        self, account: MailAccount, folder: str, uid: str, flag: str, enabled: bool
    ) -> None:
        if account.protocol == "pop3":
            raise MailError("POP3 does not support message flags")
        item = self.messages[(account.scope, folder)][int(uid)]
        name = "\\Seen" if flag.lower() == "seen" else flag
        if enabled:
            item["flags"].add(name)
        else:
            item["flags"].discard(name)

    async def move_message(
        self, account: MailAccount, folder: str, uid: str, destination: str
    ) -> None:
        item = self.messages[(account.scope, folder)].pop(int(uid))
        self.messages.setdefault((account.scope, destination), {})[int(uid)] = item

    async def delete_message(self, account: MailAccount, folder: str, uid: str) -> None:
        if account.protocol == "pop3":
            raise MailError("POP3 delete is not supported")
        self.messages[(account.scope, folder)].pop(int(uid))

    async def send(
        self, account: MailAccount, message: EmailMessage, recipients: list[str]
    ) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((message, recipients))

    async def snapshot(self, account: MailAccount, folder: str) -> MailCursor:
        items = self._folder_items(account.scope, folder)
        if account.protocol == "pop3":
            return MailCursor(folder="INBOX", uids=tuple(str(uid) for uid, _ in items))
        return MailCursor(
            folder=folder,
            uidvalidity="v1",
            last_uid=str(max([uid for uid, _ in items], default=0)),
        )

    async def new_messages(
        self,
        account: MailAccount,
        folder: str,
        cursor: MailCursor,
        *,
        limit: int = 50,
    ) -> tuple[list[MailSummary], MailCursor]:
        if self.fail_poll:
            raise MailError("poll failed")
        items = self._folder_items(account.scope, folder)
        if account.protocol == "pop3":
            seen = set(cursor.uids)
            fresh = [(uid, item) for uid, item in items if str(uid) not in seen]
            selected = fresh[:limit]
            summaries = [self._summary(account.scope, folder, uid, item) for uid, item in selected]
            return summaries, MailCursor(folder="INBOX", uids=tuple(str(uid) for uid, _ in items))
        try:
            last = int(cursor.last_uid or 0)
        except ValueError:
            last = 0
        fresh = [(uid, item) for uid, item in items if uid > last]
        selected = fresh[:limit]
        summaries = [self._summary(account.scope, folder, uid, item) for uid, item in selected]
        new_last = max([last, *[uid for uid, _ in selected]])
        return summaries, MailCursor(
            folder=folder, uidvalidity=cursor.uidvalidity or "v1", last_uid=str(new_last)
        )


def _account(scope: str, *, protocol: str = "imap", allow_unattended: bool = False) -> MailAccount:
    return MailAccount(
        scope=scope,
        email="alice@example.com",
        username="alice",
        password="secret-app-password",
        protocol=protocol,
        incoming_host="127.0.0.1",
        incoming_port=993,
        incoming_security="ssl",
        smtp_host="127.0.0.1",
        smtp_port=465,
        smtp_security="ssl",
        allow_unattended_send=allow_unattended,
        created_at="2026-12-10T10:00:00+00:00",
        updated_at="2026-12-10T10:00:00+00:00",
    )


def _service(
    tmp_path: Path,
    backend: FakeMailBackend,
    *,
    config: dict[str, Any] | None = None,
    now: datetime | None = None,
    watch_delivery: list[tuple[Any, list[MailSummary]]] | None = None,
    reply_delivery: list[tuple[Any, MailSummary]] | None = None,
) -> tuple[MailService, Redactor, MailAccountStore, datetime]:
    redactor = Redactor()
    accounts = MailAccountStore(tmp_path / "email_accounts.json", redactor=redactor).load()
    watches = MailWatchStore(tmp_path / "email_watches.json").load()
    tracks = ReplyTrackStore(tmp_path / "email_tracking.json").load()
    current = now or datetime(2026, 12, 10, 10, 0, tzinfo=UTC)

    def clock() -> datetime:
        return current

    async def deliver_watch(watch: Any, messages: list[MailSummary]) -> bool:
        if watch_delivery is None:
            return True
        watch_delivery.append((watch, messages))
        return True

    async def deliver_reply(track: Any, item: MailSummary) -> bool:
        if reply_delivery is None:
            return True
        reply_delivery.append((track, item))
        return True

    cfg = {"allow_private": True, "min_poll_interval": 60, **(config or {})}
    service = MailService(
        accounts,
        watches,
        tracks,
        backend,
        cfg,
        redactor=redactor,
        deliver_watch=deliver_watch,
        deliver_reply=deliver_reply,
        clock=clock,
    )
    return service, redactor, accounts, current


async def test_account_setup_secret_update_status_remove(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    service, redactor, accounts, _ = _service(tmp_path, backend)
    scope = user_account_scope("alice@example.com")
    prompt = service.begin_setup(
        scope,
        email="alice@example.com",
        username="alice",
        protocol="imap",
        incoming_host="127.0.0.1",
        incoming_port=993,
        incoming_security="ssl",
        smtp_host="127.0.0.1",
        smtp_port=465,
        smtp_security="ssl",
    )
    assert "app password" in prompt.lower()
    assert "secret" not in prompt.lower()
    assert service.has_pending(scope)
    assert await service.handle_secret(scope, "/cancel") == "Email setup cancelled."
    assert not service.has_pending(scope)

    service.begin_setup(
        scope,
        email="alice@example.com",
        username="alice",
        protocol="imap",
        incoming_host="127.0.0.1",
        incoming_port=993,
        incoming_security="ssl",
        smtp_host="127.0.0.1",
        smtp_port=465,
        smtp_security="ssl",
    )
    backend.test_error = MailError("IMAP authentication failed")
    failed = await service.handle_secret(scope, "secret-app-password")
    assert failed is not None and "failed" in failed.lower()
    assert "secret-app-password" not in failed
    assert service.has_pending(scope)
    backend.test_error = None
    connected = await service.handle_secret(scope, "secret-app-password")
    assert connected is not None and "connected" in connected.lower()
    assert not service.has_pending(scope)
    account = accounts.get(scope)
    assert account is not None and account.email == "alice@example.com"
    assert redactor.redact("secret-app-password") != "secret-app-password"
    assert (tmp_path / "email_accounts.json").stat().st_mode & 0o777 == 0o600

    status = await service.status(scope)
    assert status["configured"] and status["connected"]
    assert "secret-app-password" not in str(status)
    updated = await service.update_nonsecret(scope, allow_unattended_send=True)
    assert "updated" in updated.lower()
    assert accounts.get(scope).allow_unattended_send is True  # type: ignore[union-attr]
    assert service.remove_account(scope)
    assert accounts.get(scope) is None
    assert (await service.status(scope))["configured"] is False


def test_mime_parse_caps_and_outbound_validation() -> None:
    raw = _raw_mail(
        body="plain body",
        html="<p>html <b>body</b></p>",
        attachment=("note.txt", "text/plain", "attachment content"),
    )
    detail = parse_message(raw, uid="7")
    assert detail.summary.uid == "7"
    assert "plain body" in detail.body_text
    assert detail.attachments[0].filename == "note.txt"
    assert detail.attachments[0].text == "attachment content"
    tiny = parse_message(
        raw,
        uid="7",
        limits=MimeLimits(max_body_chars=5, max_attachment_chars=4),
    )
    assert len(tiny.body_text) <= 40
    assert len(tiny.attachments[0].text) <= 40
    assert message_ids("<A@example.com> <b@example.com>") == (
        "a@example.com",
        "b@example.com",
    )

    message, recipients, msgid = build_outbound(
        from_email="alice@example.com",
        display_name="Alice",
        to=["bob@example.com"],
        cc=["carol@example.com"],
        bcc=["dave@example.com"],
        subject="Digest",
        body="See attachment",
        attachments=[
            {"filename": "digest.md", "content": "# News", "content_type": "text/markdown"}
        ],
    )
    assert recipients == ["bob@example.com", "carol@example.com", "dave@example.com"]
    assert "bob@example.com" in str(message["To"])
    assert "dave@example.com" not in str(message)
    assert msgid in str(message["Message-ID"])
    assert "digest.md" in message.as_string()

    with pytest.raises(MimeError):
        build_outbound(
            from_email="alice@example.com",
            to=["bob@example.com"],
            subject="bad\r\nBcc: evil@example.com",
            body="x",
        )
    with pytest.raises(MimeError):
        build_outbound(
            from_email="alice@example.com",
            to=["bob@example.com"],
            subject="secret",
            body="api_key = sk-1234567890abcdef1234567890abcdef",
        )
    with pytest.raises(MimeError):
        build_outbound(
            from_email="alice@example.com",
            to=["bob@example.com"],
            subject="x",
            body="y",
            attachments=[{"filename": "../evil.txt", "content": "x"}],
        )
    assert validate_email("Alice <alice@example.com>") == "alice@example.com"
    assert validate_recipients("a@example.com, b@example.com") == [
        "a@example.com",
        "b@example.com",
    ]
    with pytest.raises(MimeError):
        validate_email("not-an-email")


async def test_send_reply_attachments_and_reply_tracking(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    deliveries: list[tuple[Any, MailSummary]] = []
    service, _, _, _ = _service(tmp_path, backend, reply_delivery=deliveries)
    scope = user_account_scope("alice@example.com")
    service.accounts.set(_account(scope))

    sent = await service.send(
        scope,
        to="bob@example.com",
        subject="News digest",
        body="Digest attached",
        attachments=[{"filename": "news.txt", "content": "item 1", "content_type": "text/plain"}],
        track_reply=True,
        deliver="dm",
        target_jid="alice@example.com",
    )
    assert sent["message_id"].startswith("<")
    assert sent["tracking_id"].startswith("track_")
    assert len(backend.sent) == 1
    msg, recipients = backend.sent[0]
    assert recipients == ["bob@example.com"]
    parts = list(msg.iter_attachments())
    assert len(parts) == 1
    assert parts[0].get_filename() == "news.txt"
    assert parts[0].get_content() == "item 1"
    msgid = str(msg["Message-ID"])

    backend.add_raw(scope, "INBOX", _raw_mail(msgid="<orig@example.com>"))
    replied = await service.reply(
        scope,
        folder="INBOX",
        uid="1",
        body="Thanks!",
    )
    assert len(backend.sent) == 2
    reply_msg, reply_recipients = backend.sent[1]
    assert reply_recipients == ["bob@example.com"]
    assert reply_msg["In-Reply-To"] == "<orig@example.com>"
    assert str(reply_msg["Subject"]).startswith("Re:")
    assert str(reply_msg["References"]).startswith("<orig@example.com>")
    assert replied["message_id"]

    reply_uid = backend.add_raw(
        scope,
        "INBOX",
        _raw_mail(
            sender="Bob <bob@example.com>",
            subject="Re: News digest",
            msgid="<reply@example.com>",
            in_reply_to=msgid,
        ),
    )
    assert reply_uid == 2
    later = datetime(2026, 12, 10, 10, 10, tzinfo=UTC)
    fired = await service.poll_once(later)
    assert fired
    assert len(deliveries) == 1
    track, item = deliveries[0]
    assert track.target_jid == "alice@example.com"
    assert item.subject == "Re: News digest"
    assert service.tracks.tracks[track.id].notified is True
    assert await service.poll_once(later + timedelta(minutes=10)) == []


async def test_watch_baseline_query_and_delivery(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    deliveries: list[tuple[Any, list[MailSummary]]] = []
    service, _, _, _ = _service(tmp_path, backend, watch_delivery=deliveries)
    scope = user_account_scope("alice@example.com")
    service.accounts.set(_account(scope))
    backend.add_raw(scope, "INBOX", _raw_mail(subject="Old", msgid="<old@example.com>"))
    watch = service.create_watch(
        scope,
        folder="INBOX",
        query="invoice",
        interval_seconds=60,
        deliver="dm",
        target_jid="alice@example.com",
    )
    t0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    await service.poll_once(t0)
    assert deliveries == []
    backend.add_raw(scope, "INBOX", _raw_mail(subject="Invoice 1", msgid="<i1@example.com>"))
    backend.add_raw(scope, "INBOX", _raw_mail(subject="Other", msgid="<o1@example.com>"))
    t1 = t0 + timedelta(minutes=1)
    await service.poll_once(t1)
    assert len(deliveries) == 1
    assert deliveries[0][0].id == watch.id
    assert [item.subject for item in deliveries[0][1]] == ["Invoice 1"]
    await service.poll_once(t1 + timedelta(minutes=1))
    assert len(deliveries) == 1
    assert service.delete_watch(scope, watch.id)
    assert service.list_watches(scope) == []


async def test_polling_failure_is_isolated_and_pop3_limits(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    deliveries: list[tuple[Any, list[MailSummary]]] = []
    service, _, _, _ = _service(tmp_path, backend, watch_delivery=deliveries)
    scope = user_account_scope("alice@example.com")
    service.accounts.set(_account(scope, protocol="pop3"))
    backend.add_raw(scope, "INBOX", _raw_mail(subject="Old", msgid="<old@example.com>"))
    service.create_watch(scope, interval_seconds=60)
    t0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    await service.poll_once(t0)
    backend.add_raw(scope, "INBOX", _raw_mail(subject="New", msgid="<new@example.com>"))
    backend.fail_poll = True
    await service.poll_once(t0 + timedelta(minutes=1))
    assert deliveries == []
    backend.fail_poll = False
    await service.poll_once(t0 + timedelta(minutes=2))
    assert len(deliveries) == 1
    assert deliveries[0][1][0].subject == "New"
    with pytest.raises(MailError):
        await service.set_flag(scope, "INBOX", "1", "seen", True)
    stdlib = StdlibMailBackend()
    with pytest.raises(MailError):
        await stdlib.set_flag(_account(scope, protocol="pop3"), "INBOX", "1", "seen", True)


async def test_ssrf_host_guard_blocks_private_without_opt_in(tmp_path: Path) -> None:
    backend = FakeMailBackend()
    service, _, _, _ = _service(tmp_path, backend, config={"allow_private": False})
    scope = user_account_scope("alice@example.com")
    service.accounts.set(_account(scope))
    with pytest.raises(MailError) as exc:
        await service.list_messages(scope)
    assert "blocked" in str(exc.value).lower()
    assert backend.sent == []
