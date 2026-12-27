"""Email account lifecycle, mailbox operations, watches and reply tracking."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from agent.i18n import get_translator
from agent.mail.backends import MailBackend, MailError
from agent.mail.mime import (
    MimeError,
    MimeLimits,
    build_outbound,
    message_ids,
    parse_recipient_header,
    validate_email,
    validate_recipients,
)
from agent.mail.models import MailCursor, MailDetail, MailSummary
from agent.mail.store import (
    MailAccount,
    MailAccountStore,
    MailWatch,
    MailWatchStore,
    ReplyTrack,
    ReplyTrackStore,
    new_track_id,
    new_watch_id,
    room_account_scope,
    user_account_scope,
)
from agent.security.authorization import bare_jid
from agent.security.credentials import Redactor
from agent.security.secrets import looks_like_secret
from agent.security.ssrf import SSRFError, validate_host_target

log = logging.getLogger(__name__)

WatchDelivery = Callable[[MailWatch, list[MailSummary]], Awaitable[bool]]
ReplyDelivery = Callable[[ReplyTrack, MailSummary], Awaitable[bool]]

_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_TOKEN_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass
class _PendingSetup:
    email: str
    username: str
    protocol: str
    incoming_host: str
    incoming_port: int
    incoming_security: str
    smtp_host: str
    smtp_port: int
    smtp_security: str
    display_name: str
    default_folder: str
    allow_unattended_send: bool
    expires_at: datetime


class MailService:
    def __init__(
        self,
        accounts: MailAccountStore,
        watches: MailWatchStore,
        tracks: ReplyTrackStore,
        backend: MailBackend,
        config: dict[str, Any] | None = None,
        *,
        redactor: Redactor | None = None,
        deliver_watch: WatchDelivery | None = None,
        deliver_reply: ReplyDelivery | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.accounts = accounts
        self.watches = watches
        self.tracks = tracks
        self.backend = backend
        self.config = config or {}
        self.redactor = redactor
        self.deliver_watch = deliver_watch
        self.deliver_reply = deliver_reply
        self.clock = clock or (lambda: datetime.now(UTC))
        self._pending: dict[str, _PendingSetup] = {}
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        self.allow_private = bool(self.config.get("allow_private", False))
        self.min_poll_interval = max(60, int(self.config.get("min_poll_interval", 300) or 300))
        self.max_watches = max(1, int(self.config.get("max_watches", 50) or 50))
        self.max_tracks = max(1, int(self.config.get("max_tracks", 100) or 100))
        self.reply_track_days = max(1, min(365, int(self.config.get("reply_track_days", 30) or 30)))
        self.poll_interval = max(10, int(self.config.get("poll_interval", 30) or 30))
        self.track_poll_interval = max(
            self.min_poll_interval, int(self.config.get("track_poll_interval", 300) or 300)
        )
        self.limits = MimeLimits(
            max_message_bytes=int(self.config.get("max_message_bytes", 2 * 1024 * 1024)),
            max_body_chars=int(self.config.get("max_body_chars", 30000)),
            max_attachment_bytes=int(self.config.get("max_attachment_bytes", 512 * 1024)),
            max_attachment_chars=int(self.config.get("max_attachment_chars", 12000)),
            max_recipients=int(self.config.get("max_recipients", 10)),
            max_outbound_body_chars=int(self.config.get("max_outbound_body_chars", 100000)),
            max_outbound_attachments=int(self.config.get("max_outbound_attachments", 5)),
            max_outbound_attachment_bytes=int(
                self.config.get("max_outbound_attachment_bytes", 1024 * 1024)
            ),
        )

    # -- scopes / setup -------------------------------------------------

    def user_scope(self, jid: str) -> str:
        return user_account_scope(jid)

    def room_scope(self, room_jid: str) -> str:
        return room_account_scope(room_jid)

    @staticmethod
    def account_scope(jid: str, room_jid: str | None) -> str:
        if room_jid:
            return room_account_scope(room_jid)
        return user_account_scope(jid)

    def has_pending(self, scope: str) -> bool:
        pending = self._pending.get(scope)
        if pending is None:
            return False
        if pending.expires_at <= self.clock():
            self._pending.pop(scope, None)
            return False
        return True

    def account_for(self, scope: str) -> MailAccount | None:
        return self.accounts.get(scope)

    def begin_setup(
        self,
        scope: str,
        *,
        email: str,
        username: str,
        protocol: str,
        incoming_host: str,
        incoming_port: int,
        incoming_security: str,
        smtp_host: str,
        smtp_port: int,
        smtp_security: str,
        display_name: str = "",
        default_folder: str = "INBOX",
        allow_unattended_send: bool = False,
    ) -> str:
        fields = self._validate_fields(
            email=email,
            username=username,
            protocol=protocol,
            incoming_host=incoming_host,
            incoming_port=incoming_port,
            incoming_security=incoming_security,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_security=smtp_security,
            display_name=display_name,
            default_folder=default_folder,
            allow_unattended_send=allow_unattended_send,
        )
        self._pending[scope] = _PendingSetup(
            **fields,
            expires_at=self.clock() + timedelta(minutes=10),
        )
        tr = get_translator()
        return str(
            tr.t(
                "email.setup.password_prompt",
                email=fields["email"],
                username=fields["username"],
                host=fields["incoming_host"],
            )
        )

    async def handle_secret(self, scope: str, text: str) -> str | None:
        tr = get_translator()
        pending = self._pending.get(scope)
        if pending is None:
            return None
        stripped = text.strip()
        if stripped.lower() in {"/cancel", "cancel", "отмена"}:
            self._pending.pop(scope, None)
            return str(tr.t("email.setup.cancel"))
        if stripped.startswith("/"):
            return None
        if pending.expires_at <= self.clock():
            self._pending.pop(scope, None)
            return str(tr.t("email.setup.expired"))
        if not stripped:
            return str(tr.t("email.setup.password_repeat"))
        account = MailAccount(
            scope=scope,
            email=pending.email,
            username=pending.username,
            password=stripped,
            protocol=pending.protocol,
            incoming_host=pending.incoming_host,
            incoming_port=pending.incoming_port,
            incoming_security=pending.incoming_security,
            smtp_host=pending.smtp_host,
            smtp_port=pending.smtp_port,
            smtp_security=pending.smtp_security,
            display_name=pending.display_name,
            default_folder=pending.default_folder,
            allow_unattended_send=pending.allow_unattended_send,
            created_at=self.clock().isoformat(),
            updated_at=self.clock().isoformat(),
        )
        try:
            await self._save_and_test(account)
        except (MailError, MimeError, SSRFError) as exc:
            log.warning("Email setup failed for %s: %s", scope, type(exc).__name__)
            return str(tr.t("email.setup.failed", error=str(exc)))
        except Exception:  # noqa: BLE001 - setup must not crash chat handling
            log.exception("Email setup failed for %s", scope)
            return str(tr.t("email.setup.failed", error="could not save connection"))
        self._pending.pop(scope, None)
        return str(tr.t("email.setup.connected", email=pending.email, username=pending.username))

    async def update_nonsecret(
        self,
        scope: str,
        **overrides: Any,
    ) -> str:
        existing = self.accounts.get(scope)
        if existing is None:
            raise MailError("Email is not configured for this scope.")
        merged: dict[str, Any] = {
            "email": existing.email,
            "username": existing.username,
            "protocol": existing.protocol,
            "incoming_host": existing.incoming_host,
            "incoming_port": existing.incoming_port,
            "incoming_security": existing.incoming_security,
            "smtp_host": existing.smtp_host,
            "smtp_port": existing.smtp_port,
            "smtp_security": existing.smtp_security,
            "display_name": existing.display_name,
            "default_folder": existing.default_folder,
            "allow_unattended_send": existing.allow_unattended_send,
        }
        for key, value in overrides.items():
            if value is not None and key in merged:
                merged[key] = value
        fields = self._validate_fields(**merged)
        account = MailAccount(
            scope=existing.scope,
            password=existing.password,
            created_at=existing.created_at,
            updated_at=self.clock().isoformat(),
            **fields,
        )
        await self._save_and_test(account)
        return str(get_translator().t("email.updated", email=account.email))

    async def _save_and_test(self, account: MailAccount) -> None:
        self._check_hosts(account)
        await self.backend.test_connection(account)
        self.accounts.set(account)

    def _check_hosts(self, account: MailAccount) -> None:
        for host in (account.incoming_host, account.smtp_host):
            try:
                validate_host_target(host, allow_private=self.allow_private)
            except SSRFError as exc:
                raise MailError(str(exc)) from exc

    def remove_account(self, scope: str) -> bool:
        self._pending.pop(scope, None)
        self.watches.remove_for_scope(scope)
        self.tracks.remove_for_scope(scope)
        return self.accounts.remove(scope)

    async def status(self, scope: str) -> dict[str, Any]:
        account = self.accounts.get(scope)
        if account is None:
            return {"configured": False, "connected": False}
        result: dict[str, Any] = {
            "configured": True,
            "connected": False,
            "email": account.email,
            "username": account.username,
            "protocol": account.protocol,
            "incoming_host": account.incoming_host,
            "incoming_port": account.incoming_port,
            "incoming_security": account.incoming_security,
            "smtp_host": account.smtp_host,
            "smtp_port": account.smtp_port,
            "smtp_security": account.smtp_security,
            "allow_unattended_send": account.allow_unattended_send,
        }
        try:
            self._check_hosts(account)
            await self.backend.test_connection(account)
            result["connected"] = True
        except (MailError, SSRFError, MimeError) as exc:
            result["error"] = str(exc)
        return result

    def _validate_fields(self, **raw: Any) -> dict[str, Any]:
        email = validate_email(str(raw.get("email", "")))
        username = str(raw.get("username", "") or "").strip()
        if not username or len(username) > 256 or _TOKEN_RE.search(username):
            raise MimeError("invalid email username")
        protocol = str(raw.get("protocol", "") or "").strip().lower()
        if protocol not in {"imap", "pop3"}:
            raise MimeError("protocol must be imap or pop3")
        incoming_security = str(raw.get("incoming_security", "ssl") or "ssl").strip().lower()
        smtp_security = str(raw.get("smtp_security", "ssl") or "ssl").strip().lower()
        if incoming_security not in {"ssl", "starttls"} or smtp_security not in {"ssl", "starttls"}:
            raise MimeError("mail security must be ssl or starttls")
        return {
            "email": email,
            "username": username,
            "protocol": protocol,
            "incoming_host": self._host(raw.get("incoming_host", ""), "incoming_host"),
            "incoming_port": self._port(raw.get("incoming_port", 993), "incoming_port"),
            "incoming_security": incoming_security,
            "smtp_host": self._host(raw.get("smtp_host", ""), "smtp_host"),
            "smtp_port": self._port(raw.get("smtp_port", 465), "smtp_port"),
            "smtp_security": smtp_security,
            "display_name": self._text(raw.get("display_name", ""), "display_name", 120),
            "default_folder": self._text(raw.get("default_folder", "INBOX"), "default_folder", 512)
            or "INBOX",
            "allow_unattended_send": bool(raw.get("allow_unattended_send", False)),
        }

    @staticmethod
    def _host(value: Any, name: str) -> str:
        host = str(value or "").strip().lower()
        if not host or len(host) > 253 or not _HOST_RE.fullmatch(host) or _TOKEN_RE.search(host):
            raise MimeError(f"invalid {name}")
        return host

    @staticmethod
    def _port(value: Any, name: str) -> int:
        try:
            port = int(value)
        except (TypeError, ValueError) as exc:
            raise MimeError(f"invalid {name}") from exc
        if not 1 <= port <= 65535:
            raise MimeError(f"invalid {name}")
        return port

    @staticmethod
    def _text(value: Any, name: str, max_chars: int) -> str:
        text = str(value or "").strip()
        if len(text) > max_chars or _TOKEN_RE.search(text) or "\r" in text or "\n" in text:
            raise MimeError(f"invalid {name}")
        return text

    # -- mailbox operations --------------------------------------------

    async def _require(self, scope: str) -> MailAccount:
        account = self.accounts.get(scope)
        if account is None:
            raise MailError("Email is not configured for this scope.")
        self._check_hosts(account)
        return account

    async def list_folders(self, scope: str) -> list[str]:
        account = await self._require(scope)
        return await self.backend.list_folders(account)

    async def list_messages(
        self,
        scope: str,
        *,
        folder: str = "",
        query: str = "",
        unread: bool = False,
        since: str = "",
        until: str = "",
        limit: int = 20,
    ) -> list[MailSummary]:
        account = await self._require(scope)
        target = self._folder(account, folder)
        return await self.backend.list_messages(
            account,
            target,
            query=query,
            unread=unread,
            since=since,
            until=until,
            limit=max(1, min(50, limit)),
        )

    async def get_message(
        self, scope: str, folder: str, uid: str, *, include_attachment_text: bool = True
    ) -> MailDetail:
        account = await self._require(scope)
        target = self._folder(account, folder)
        return await self.backend.get_message(
            account, target, str(uid), include_attachment_text=include_attachment_text
        )

    async def set_flag(self, scope: str, folder: str, uid: str, flag: str, enabled: bool) -> None:
        account = await self._require(scope)
        await self.backend.set_flag(account, self._folder(account, folder), str(uid), flag, enabled)

    async def move_message(self, scope: str, folder: str, uid: str, destination: str) -> None:
        account = await self._require(scope)
        if not destination.strip():
            raise MailError("destination folder is required")
        await self.backend.move_message(
            account, self._folder(account, folder), str(uid), destination.strip()
        )

    async def delete_message(self, scope: str, folder: str, uid: str) -> None:
        account = await self._require(scope)
        await self.backend.delete_message(account, self._folder(account, folder), str(uid))

    @staticmethod
    def _folder(account: MailAccount, folder: str) -> str:
        return str(folder or account.default_folder or "INBOX").strip() or "INBOX"

    # -- send / reply ---------------------------------------------------

    async def send(
        self,
        scope: str,
        *,
        to: Any,
        cc: Any = None,
        bcc: Any = None,
        subject: str,
        body: str,
        attachments: list[dict[str, Any]] | None = None,
        track_reply: bool = False,
        deliver: str = "dm",
        room_jid: str = "",
        target_jid: str = "",
        target_nick: str = "",
        target_identity: str = "",
        actor_key: str = "",
    ) -> dict[str, Any]:
        account = await self._require(scope)
        if track_reply:
            self._prune_tracks(self.clock())
            if len(self.tracks.for_scope(scope)) >= self.max_tracks:
                raise MailError(f"reply tracking limit reached ({self.max_tracks})")
        to_list = validate_recipients(to)
        cc_list = validate_recipients(cc or [])
        bcc_list = validate_recipients(bcc or [])
        self._check_outbound_secrets(subject, body, attachments or [])
        try:
            message, recipients, msgid = build_outbound(
                from_email=account.email,
                display_name=account.display_name,
                to=to_list,
                cc=cc_list,
                bcc=bcc_list,
                subject=subject,
                body=body,
                attachments=attachments,
                limits=self.limits,
            )
        except MimeError as exc:
            raise MailError(str(exc)) from exc
        await self.backend.send(account, message, recipients)
        return await self._after_send(
            scope,
            account,
            msgid=msgid,
            recipients=recipients,
            subject=message["Subject"],
            track_reply=track_reply,
            deliver=deliver,
            room_jid=room_jid,
            target_jid=target_jid,
            target_nick=target_nick,
            target_identity=target_identity,
            actor_key=actor_key,
        )

    async def reply(
        self,
        scope: str,
        *,
        folder: str,
        uid: str,
        body: str,
        attachments: list[dict[str, Any]] | None = None,
        track_reply: bool = False,
        deliver: str = "dm",
        room_jid: str = "",
        target_jid: str = "",
        target_nick: str = "",
        target_identity: str = "",
        actor_key: str = "",
    ) -> dict[str, Any]:
        account = await self._require(scope)
        if track_reply:
            self._prune_tracks(self.clock())
            if len(self.tracks.for_scope(scope)) >= self.max_tracks:
                raise MailError(f"reply tracking limit reached ({self.max_tracks})")
        original = await self.get_message(scope, folder, uid, include_attachment_text=False)
        original_ids = message_ids(original.summary.message_id)
        if not original_ids:
            raise MailError("original message has no Message-ID")
        recipients = parse_recipient_header(original.summary.sender)
        if not recipients:
            raise MailError("original message has no reply address")
        subject = original.summary.subject.strip()
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}" if subject else "Re:"
        references = " ".join(
            part
            for part in (original.summary.references.strip(), original.summary.message_id.strip())
            if part
        )
        self._check_outbound_secrets(body, "", attachments or [])
        try:
            message, envelope, msgid = build_outbound(
                from_email=account.email,
                display_name=account.display_name,
                to=recipients,
                subject=subject,
                body=body,
                attachments=attachments,
                in_reply_to=original.summary.message_id,
                references=references,
                limits=self.limits,
            )
        except MimeError as exc:
            raise MailError(str(exc)) from exc
        await self.backend.send(account, message, envelope)
        return await self._after_send(
            scope,
            account,
            msgid=msgid,
            recipients=envelope,
            subject=message["Subject"],
            track_reply=track_reply,
            deliver=deliver,
            room_jid=room_jid,
            target_jid=target_jid,
            target_nick=target_nick,
            target_identity=target_identity,
            actor_key=actor_key,
        )

    async def _after_send(
        self,
        scope: str,
        account: MailAccount,
        *,
        msgid: str,
        recipients: list[str],
        subject: str,
        track_reply: bool,
        deliver: str,
        room_jid: str,
        target_jid: str,
        target_nick: str,
        target_identity: str,
        actor_key: str,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "message_id": msgid,
            "recipients": recipients,
            "tracking_id": "",
        }
        if not track_reply:
            return result
        now = self.clock()
        self._prune_tracks(now)
        if len(self.tracks.for_scope(scope)) >= self.max_tracks:
            raise MailError(f"reply tracking limit reached ({self.max_tracks})")
        ids = message_ids(msgid)
        canonical = ids[0] if ids else msgid.strip("<>").lower()
        cursor: MailCursor | None = None
        try:
            cursor = await self.backend.snapshot(account, "INBOX")
        except (MailError, SSRFError):
            log.warning("Could not snapshot INBOX for reply tracking on %s", scope)
        track = ReplyTrack(
            id=new_track_id(),
            account_scope=scope,
            message_id=canonical,
            subject=str(subject),
            recipients=list(recipients),
            folder="INBOX",
            cursor=cursor.to_dict() if cursor is not None else {},
            deliver=deliver,
            room_jid=room_jid,
            target_jid=target_jid,
            target_nick=target_nick,
            target_identity=target_identity,
            actor_key=actor_key,
            created_at=now.isoformat(),
            expires_at=(now + timedelta(days=self.reply_track_days)).isoformat(),
        )
        self.tracks.add(track)
        result["tracking_id"] = track.id
        return result

    def _check_outbound_secrets(
        self, subject: str, body: str, attachments: list[dict[str, Any]]
    ) -> None:
        texts = [subject, body]
        for item in attachments:
            if isinstance(item, dict):
                texts.append(str(item.get("content", "")))
        for text in texts:
            if looks_like_secret(text):
                raise MailError("outbound message looks like it contains a secret")
            if self.redactor is not None and self.redactor.redact(text) != text:
                raise MailError("outbound message contains a registered secret")

    # -- watches / reply tracking --------------------------------------

    def create_watch(
        self,
        scope: str,
        *,
        folder: str = "",
        query: str = "",
        interval_seconds: int = 900,
        deliver: str = "dm",
        room_jid: str = "",
        target_jid: str = "",
        target_nick: str = "",
        target_identity: str = "",
    ) -> MailWatch:
        account = self.accounts.get(scope)
        if account is None:
            raise MailError("Email is not configured for this scope.")
        interval = int(interval_seconds)
        if interval < self.min_poll_interval:
            raise MailError(f"Watch interval must be at least {self.min_poll_interval} seconds.")
        if deliver not in {"room", "pm", "dm"}:
            raise MailError("deliver must be room, pm or dm.")
        if scope.startswith("room:") and deliver in {"room", "pm"} and not room_jid:
            raise MailError("Room watches require a room.")
        if len(self.watches.for_scope(scope)) >= self.max_watches:
            raise MailError(f"Watch limit reached ({self.max_watches}).")
        target = str(folder or account.default_folder or "INBOX").strip() or "INBOX"
        watch = MailWatch(
            id=new_watch_id(),
            account_scope=scope,
            folder=target,
            query=str(query or "").strip()[:500],
            interval_seconds=interval,
            deliver=deliver,
            room_jid=room_jid.strip(),
            target_jid=target_jid.strip(),
            target_nick=target_nick.strip(),
            target_identity=target_identity.strip(),
            created_at=self.clock().isoformat(),
        )
        self.watches.add(watch)
        return watch

    def list_watches(self, scope: str) -> list[MailWatch]:
        return self.watches.for_scope(scope)

    def delete_watch(self, scope: str, watch_id: str) -> bool:
        watch = self.watches.watches.get(watch_id)
        if watch is None or watch.account_scope != scope:
            return False
        return self.watches.remove(watch_id)

    def list_tracks(self, scope: str) -> list[ReplyTrack]:
        return self.tracks.for_scope(scope)

    def delete_track(self, scope: str, track_id: str) -> bool:
        track = self.tracks.tracks.get(track_id)
        if track is None or track.account_scope != scope:
            return False
        return self.tracks.remove(track_id)

    # -- polling --------------------------------------------------------

    async def poll_once(self, now: datetime | None = None) -> list[str]:
        current = now or self.clock()
        fired: list[str] = []
        self._prune_tracks(current)
        for watch in list(self.watches.all()):
            if not watch.enabled or not self._watch_due(watch, current):
                continue
            try:
                await self._poll_watch(watch, current)
            except (MailError, SSRFError, MimeError) as exc:
                log.warning("Email watch %s failed: %s", watch.id, type(exc).__name__)
                watch.last_polled_at = current.isoformat()
                self.watches.add(watch)
            except Exception:  # noqa: BLE001 - one watch must not stop others
                log.exception("Email watch %s raised", watch.id)
                watch.last_polled_at = current.isoformat()
                self.watches.add(watch)
            else:
                fired.append(watch.id)
        for track in list(self.tracks.all()):
            if track.notified or not self._track_due(track, current):
                continue
            try:
                await self._poll_track(track, current)
            except (MailError, SSRFError, MimeError) as exc:
                log.warning("Email reply track %s failed: %s", track.id, type(exc).__name__)
                track.last_polled_at = current.isoformat()
                self.tracks.add(track)
            except Exception:  # noqa: BLE001 - one track must not stop others
                log.exception("Email reply track %s raised", track.id)
                track.last_polled_at = current.isoformat()
                self.tracks.add(track)
            else:
                if track.notified or track.last_polled_at == current.isoformat():
                    fired.append(track.id)
        return fired

    def _watch_due(self, watch: MailWatch, current: datetime) -> bool:
        if not watch.last_polled_at:
            return True
        return self._elapsed(watch.last_polled_at, current) >= timedelta(
            seconds=watch.interval_seconds
        )

    def _track_due(self, track: ReplyTrack, current: datetime) -> bool:
        if not track.last_polled_at:
            return True
        return self._elapsed(track.last_polled_at, current) >= timedelta(
            seconds=self.track_poll_interval
        )

    @staticmethod
    def _elapsed(previous: str, current: datetime) -> timedelta:
        try:
            parsed = datetime.fromisoformat(previous)
        except ValueError:
            return timedelta(days=9999)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return current - parsed

    def _prune_tracks(self, now: datetime) -> None:
        removed = False
        for track in list(self.tracks.all()):
            try:
                expires = datetime.fromisoformat(track.expires_at)
            except ValueError:
                expires = now
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if expires <= now:
                self.tracks.remove(track.id)
                removed = True
        if removed:
            log.debug("Pruned expired email reply tracks")

    async def _poll_watch(self, watch: MailWatch, current: datetime) -> None:
        account = self.accounts.get(watch.account_scope)
        if account is None:
            return
        self._check_hosts(account)
        cursor = MailCursor.from_dict(watch.cursor)
        if not watch.initialized:
            snapshot = await self.backend.snapshot(account, watch.folder)
            watch.cursor = snapshot.to_dict()
            watch.initialized = True
            watch.last_polled_at = current.isoformat()
            self.watches.add(watch)
            return
        fresh, new_cursor = await self.backend.new_messages(account, watch.folder, cursor, limit=50)
        if watch.query:
            fresh = [item for item in fresh if _matches(item, watch.query)]
        if not fresh:
            watch.cursor = new_cursor.to_dict()
            watch.last_polled_at = current.isoformat()
            self.watches.add(watch)
            return
        delivered = (
            await self.deliver_watch(watch, fresh) if self.deliver_watch is not None else True
        )
        if delivered:
            watch.cursor = new_cursor.to_dict()
        watch.last_polled_at = current.isoformat()
        self.watches.add(watch)

    async def _poll_track(self, track: ReplyTrack, current: datetime) -> None:
        account = self.accounts.get(track.account_scope)
        if account is None:
            return
        self._check_hosts(account)
        cursor = MailCursor.from_dict(track.cursor)
        if not track.cursor:
            snapshot = await self.backend.snapshot(account, track.folder or "INBOX")
            track.cursor = snapshot.to_dict()
            track.last_polled_at = current.isoformat()
            self.tracks.add(track)
            return
        fresh, new_cursor = await self.backend.new_messages(
            account, track.folder or "INBOX", cursor, limit=50
        )
        matched: MailSummary | None = None
        for item in fresh:
            ids = set(message_ids(item.in_reply_to)) | set(message_ids(item.references))
            if track.message_id.lower() in ids:
                matched = item
                break
        if matched is None:
            track.cursor = new_cursor.to_dict()
            track.last_polled_at = current.isoformat()
            self.tracks.add(track)
            return
        delivered = (
            await self.deliver_reply(track, matched) if self.deliver_reply is not None else True
        )
        if delivered:
            track.notified = True
            track.notified_at = current.isoformat()
            track.cursor = new_cursor.to_dict()
        track.last_polled_at = current.isoformat()
        self.tracks.add(track)

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopped = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stopped:
            try:
                await self.poll_once()
            except Exception:  # noqa: BLE001 - keep the poller alive
                log.exception("Email poller loop failed")
            await asyncio.sleep(self.poll_interval)


def _matches(summary: MailSummary, query: str) -> bool:
    needle = query.strip().casefold()
    if not needle:
        return True
    haystack = " ".join(
        [summary.subject, summary.sender, summary.recipients, summary.snippet]
    ).casefold()
    return needle in haystack


def scope_for_context(jid: str, room_jid: str | None, pm_identity: str) -> str:
    del pm_identity
    if room_jid:
        return room_account_scope(room_jid)
    return user_account_scope(bare_jid(jid))
