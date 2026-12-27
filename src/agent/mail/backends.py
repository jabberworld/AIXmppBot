"""IMAP/POP3/SMTP backends with blocking stdlib calls run in worker threads."""

from __future__ import annotations

import asyncio
import imaplib
import poplib
import re
import smtplib
import ssl
from datetime import date, timedelta
from email.message import EmailMessage
from typing import Any, Protocol

from agent.errors import AgentError
from agent.mail.mime import MimeLimits, parse_message
from agent.mail.models import MailCursor, MailDetail, MailSummary
from agent.mail.store import MailAccount

_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_FLAGS_RE = re.compile(r"FLAGS \(([^)]*)\)", re.IGNORECASE)
_SIZE_RE = re.compile(r"RFC822\.SIZE (\d+)", re.IGNORECASE)


class MailError(AgentError):
    """Email protocol/account failure with a safe user-facing message."""


class MailBackend(Protocol):
    async def test_connection(self, account: MailAccount) -> None: ...

    async def list_folders(self, account: MailAccount) -> list[str]: ...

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
    ) -> list[MailSummary]: ...

    async def get_message(
        self,
        account: MailAccount,
        folder: str,
        uid: str,
        *,
        include_attachment_text: bool = True,
    ) -> MailDetail: ...

    async def set_flag(
        self, account: MailAccount, folder: str, uid: str, flag: str, enabled: bool
    ) -> None: ...

    async def move_message(
        self, account: MailAccount, folder: str, uid: str, destination: str
    ) -> None: ...

    async def delete_message(self, account: MailAccount, folder: str, uid: str) -> None: ...

    async def send(
        self, account: MailAccount, message: EmailMessage, recipients: list[str]
    ) -> None: ...

    async def snapshot(self, account: MailAccount, folder: str) -> MailCursor: ...

    async def new_messages(
        self,
        account: MailAccount,
        folder: str,
        cursor: MailCursor,
        *,
        limit: int = 50,
    ) -> tuple[list[MailSummary], MailCursor]: ...


class StdlibMailBackend:
    """Small, dependency-free IMAP/POP3/SMTP implementation."""

    def __init__(self, *, timeout: float = 20.0, limits: MimeLimits | None = None) -> None:
        self.timeout = float(timeout)
        self.limits = limits or MimeLimits()

    # -- public async API ------------------------------------------------

    async def test_connection(self, account: MailAccount) -> None:
        await asyncio.to_thread(self._test_connection_sync, account)

    async def list_folders(self, account: MailAccount) -> list[str]:
        return await asyncio.to_thread(self._list_folders_sync, account)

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
        return await asyncio.to_thread(
            self._list_messages_sync,
            account,
            folder,
            query=query,
            unread=unread,
            since=since,
            until=until,
            limit=limit,
        )

    async def get_message(
        self,
        account: MailAccount,
        folder: str,
        uid: str,
        *,
        include_attachment_text: bool = True,
    ) -> MailDetail:
        return await asyncio.to_thread(
            self._get_message_sync,
            account,
            folder,
            uid,
            include_attachment_text=include_attachment_text,
        )

    async def set_flag(
        self, account: MailAccount, folder: str, uid: str, flag: str, enabled: bool
    ) -> None:
        await asyncio.to_thread(self._set_flag_sync, account, folder, uid, flag, enabled)

    async def move_message(
        self, account: MailAccount, folder: str, uid: str, destination: str
    ) -> None:
        await asyncio.to_thread(self._move_message_sync, account, folder, uid, destination)

    async def delete_message(self, account: MailAccount, folder: str, uid: str) -> None:
        await asyncio.to_thread(self._delete_message_sync, account, folder, uid)

    async def send(
        self, account: MailAccount, message: EmailMessage, recipients: list[str]
    ) -> None:
        await asyncio.to_thread(self._send_sync, account, message, recipients)

    async def snapshot(self, account: MailAccount, folder: str) -> MailCursor:
        return await asyncio.to_thread(self._snapshot_sync, account, folder)

    async def new_messages(
        self,
        account: MailAccount,
        folder: str,
        cursor: MailCursor,
        *,
        limit: int = 50,
    ) -> tuple[list[MailSummary], MailCursor]:
        return await asyncio.to_thread(self._new_messages_sync, account, folder, cursor, limit)

    # -- connection helpers ---------------------------------------------

    def _ssl_context(self) -> ssl.SSLContext:
        return ssl.create_default_context()

    def _connect_imap(self, account: MailAccount) -> imaplib.IMAP4:
        host = account.incoming_host.strip()
        port = int(account.incoming_port)
        security = account.incoming_security.lower()
        if not host or not 1 <= port <= 65535:
            raise MailError("IMAP host or port is invalid")
        try:
            if security == "ssl":
                client: imaplib.IMAP4 = imaplib.IMAP4_SSL(
                    host, port, ssl_context=self._ssl_context(), timeout=self.timeout
                )
            elif security == "starttls":
                client = imaplib.IMAP4(host, port, timeout=self.timeout)
                client.starttls(ssl_context=self._ssl_context())
            else:
                raise MailError("IMAP security must be ssl or starttls")
            client.login(account.username, account.password)
            return client
        except MailError:
            raise
        except imaplib.IMAP4.error as exc:
            raise MailError("IMAP authentication failed") from exc
        except OSError as exc:
            raise MailError("IMAP connection failed") from exc

    def _connect_pop3(self, account: MailAccount) -> poplib.POP3:
        host = account.incoming_host.strip()
        port = int(account.incoming_port)
        security = account.incoming_security.lower()
        if not host or not 1 <= port <= 65535:
            raise MailError("POP3 host or port is invalid")
        try:
            if security == "ssl":
                client: poplib.POP3 = poplib.POP3_SSL(
                    host, port, timeout=self.timeout, context=self._ssl_context()
                )
            elif security == "starttls":
                client = poplib.POP3(host, port, timeout=self.timeout)
                client.stls(context=self._ssl_context())
            else:
                raise MailError("POP3 security must be ssl or starttls")
            client.user(account.username)
            client.pass_(account.password)
            return client
        except MailError:
            raise
        except poplib.error_proto as exc:
            raise MailError("POP3 authentication failed") from exc
        except OSError as exc:
            raise MailError("POP3 connection failed") from exc

    def _connect_smtp(self, account: MailAccount) -> smtplib.SMTP:
        host = account.smtp_host.strip()
        port = int(account.smtp_port)
        security = account.smtp_security.lower()
        if not host or not 1 <= port <= 65535:
            raise MailError("SMTP host or port is invalid")
        try:
            if security == "ssl":
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    host, port, timeout=self.timeout, context=self._ssl_context()
                )
            elif security == "starttls":
                server = smtplib.SMTP(host, port, timeout=self.timeout)
                server.ehlo()
                server.starttls(context=self._ssl_context())
                server.ehlo()
            else:
                raise MailError("SMTP security must be ssl or starttls")
            server.login(account.username, account.password)
            return server
        except MailError:
            raise
        except smtplib.SMTPAuthenticationError as exc:
            raise MailError("SMTP authentication failed") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError("SMTP connection failed") from exc

    @staticmethod
    def _close(client: Any) -> None:
        try:
            if isinstance(client, smtplib.SMTP):
                client.quit()
            elif isinstance(client, (imaplib.IMAP4, poplib.POP3)):
                client.logout() if isinstance(client, imaplib.IMAP4) else client.quit()
        except Exception:  # noqa: BLE001 - closing a failed connection is best-effort
            pass

    def _test_connection_sync(self, account: MailAccount) -> None:
        if account.protocol == "imap":
            imap_client = self._connect_imap(account)
            try:
                imap_client.list()
            finally:
                self._close(imap_client)
        elif account.protocol == "pop3":
            pop_client = self._connect_pop3(account)
            try:
                pop_client.stat()
            finally:
                self._close(pop_client)
        else:
            raise MailError("Incoming protocol must be imap or pop3")
        smtp = self._connect_smtp(account)
        self._close(smtp)

    # -- IMAP ------------------------------------------------------------

    def _list_folders_sync(self, account: MailAccount) -> list[str]:
        if account.protocol != "imap":
            return ["INBOX"]
        client = self._connect_imap(account)
        try:
            typ, data = client.list()
            if typ != "OK" or not isinstance(data, list):
                raise MailError("could not list IMAP folders")
            folders: list[str] = []
            for row in data:
                if isinstance(row, tuple):
                    row = row[-1]
                text = row.decode("utf-8", errors="replace") if isinstance(row, bytes) else str(row)
                match = re.search(r'"?([^"\\]+)"?$', text.strip())
                if match:
                    folder = match.group(1).strip().strip('"')
                    if folder and folder not in folders:
                        folders.append(folder)
            return folders or ["INBOX"]
        except imaplib.IMAP4.error as exc:
            raise MailError("could not list IMAP folders") from exc
        finally:
            self._close(client)

    def _select_imap(self, client: imaplib.IMAP4, folder: str, *, readonly: bool) -> None:
        typ, _ = client.select(_imap_quote(folder), readonly=readonly)
        if typ != "OK":
            raise MailError(f"could not open IMAP folder: {folder}")

    def _list_messages_sync(
        self,
        account: MailAccount,
        folder: str,
        *,
        query: str,
        unread: bool,
        since: str,
        until: str,
        limit: int,
    ) -> list[MailSummary]:
        bounded = max(1, min(50, int(limit)))
        if account.protocol == "pop3":
            return self._pop3_list_sync(account, query=query, unread=unread, limit=bounded)
        client = self._connect_imap(account)
        try:
            self._select_imap(client, folder, readonly=True)
            uids = self._imap_search(client, query=query, unread=unread, since=since, until=until)
            selected = list(reversed(uids[-bounded:]))
            return [self._imap_summary(client, folder, uid) for uid in selected]
        except imaplib.IMAP4.error as exc:
            raise MailError("could not search IMAP folder") from exc
        finally:
            self._close(client)

    def _imap_search(
        self,
        client: imaplib.IMAP4,
        *,
        query: str = "",
        unread: bool = False,
        since: str = "",
        until: str = "",
        uid_min: int | None = None,
    ) -> list[int]:
        criteria: list[str] = []
        if unread:
            criteria.append("UNSEEN")
        if since:
            criteria.extend(["SINCE", _imap_date(since)])
        if until:
            criteria.extend(["BEFORE", _imap_date(until, plus_day=True)])
        if query.strip():
            criteria.extend(["TEXT", _imap_quote(query.strip())])
        if uid_min is not None:
            criteria.extend(["UID", f"{uid_min}:*"])
        if not criteria:
            criteria.append("ALL")
        typ, data = client.uid("SEARCH", *criteria)
        if typ != "OK" or not data:
            return []
        raw = data[0]
        values = raw.split() if isinstance(raw, bytes) else str(raw).split()
        result: list[int] = []
        for item in values:
            try:
                uid = int(item)
            except (TypeError, ValueError):
                continue
            if uid_min is not None and uid < uid_min:
                continue
            result.append(uid)
        return sorted(set(result))

    def _imap_headers(self, client: imaplib.IMAP4, uid: int) -> tuple[bytes, tuple[str, ...], int]:
        typ, data = client.uid(
            "FETCH",
            str(uid),
            "(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER])",
        )
        if typ != "OK" or not data:
            raise MailError(f"could not fetch IMAP message {uid}")
        header = b""
        meta = ""
        for item in data:
            if isinstance(item, tuple):
                if isinstance(item[0], bytes):
                    meta += item[0].decode("utf-8", errors="replace")
                if isinstance(item[1], bytes):
                    header = item[1]
            elif isinstance(item, bytes):
                meta += item.decode("utf-8", errors="replace")
        flags_match = _FLAGS_RE.search(meta)
        flags = tuple(flags_match.group(1).split()) if flags_match else ()
        size_match = _SIZE_RE.search(meta)
        size = int(size_match.group(1)) if size_match else len(header)
        return header, flags, size

    def _imap_summary(self, client: imaplib.IMAP4, folder: str, uid: int) -> MailSummary:
        header, flags, size = self._imap_headers(client, uid)
        detail = parse_message(header, uid=str(uid), folder=folder, flags=flags, limits=self.limits)
        summary = detail.summary
        # Header-only fetch has no real message size; use RFC822.SIZE when present.
        if size > len(header):
            summary = MailSummary(
                uid=summary.uid,
                folder=summary.folder,
                message_id=summary.message_id,
                subject=summary.subject,
                sender=summary.sender,
                recipients=summary.recipients,
                date=summary.date,
                flags=summary.flags,
                size=size,
                snippet=summary.snippet,
                in_reply_to=summary.in_reply_to,
                references=summary.references,
            )
        return summary

    def _get_message_sync(
        self,
        account: MailAccount,
        folder: str,
        uid: str,
        *,
        include_attachment_text: bool,
    ) -> MailDetail:
        if account.protocol == "pop3":
            return self._pop3_get_sync(
                account, uid, include_attachment_text=include_attachment_text
            )
        client = self._connect_imap(account)
        try:
            self._select_imap(client, folder, readonly=True)
            try:
                uid_int = int(uid)
            except ValueError as exc:
                raise MailError("IMAP message uid must be numeric") from exc
            try:
                header, flags, size = self._imap_headers(client, uid_int)
            except MailError:
                raise
            if size > self.limits.max_message_bytes:
                raise MailError("message exceeds the configured size limit")
            typ, data = client.uid("FETCH", str(uid_int), "(BODY.PEEK[])")
            if typ != "OK" or not data:
                raise MailError("could not fetch IMAP message")
            raw = b""
            for item in data:
                if isinstance(item, tuple) and isinstance(item[1], bytes):
                    raw = item[1]
                    break
            if not raw:
                raise MailError("could not fetch IMAP message")
            return parse_message(
                raw,
                uid=str(uid_int),
                folder=folder,
                flags=flags,
                limits=self.limits,
                include_attachment_text=include_attachment_text,
            )
        except imaplib.IMAP4.error as exc:
            raise MailError("IMAP message fetch failed") from exc
        finally:
            self._close(client)

    def _set_flag_sync(
        self, account: MailAccount, folder: str, uid: str, flag: str, enabled: bool
    ) -> None:
        if account.protocol != "imap":
            raise MailError("POP3 does not support message flags")
        client = self._connect_imap(account)
        try:
            self._select_imap(client, folder, readonly=False)
            imap_flag = _imap_flag(flag)
            op = "+FLAGS.SILENT" if enabled else "-FLAGS.SILENT"
            typ, _ = client.uid("STORE", _uid(uid), op, f"({imap_flag})")
            if typ != "OK":
                raise MailError("could not update message flag")
        except imaplib.IMAP4.error as exc:
            raise MailError("could not update message flag") from exc
        finally:
            self._close(client)

    def _move_message_sync(
        self, account: MailAccount, folder: str, uid: str, destination: str
    ) -> None:
        if account.protocol != "imap":
            raise MailError("POP3 does not support moving messages")
        if not destination.strip():
            raise MailError("destination folder is required")
        client = self._connect_imap(account)
        try:
            self._select_imap(client, folder, readonly=False)
            typ, _ = client.uid("COPY", _uid(uid), _imap_quote(destination))
            if typ != "OK":
                raise MailError("could not move message")
            typ, _ = client.uid("STORE", _uid(uid), "+FLAGS.SILENT", r"(\Deleted)")
            if typ != "OK":
                raise MailError("could not mark message deleted after copy")
            client.expunge()
        except imaplib.IMAP4.error as exc:
            raise MailError("could not move message") from exc
        finally:
            self._close(client)

    def _delete_message_sync(self, account: MailAccount, folder: str, uid: str) -> None:
        if account.protocol != "imap":
            raise MailError("POP3 delete is not supported; delete locally or in the provider")
        client = self._connect_imap(account)
        try:
            self._select_imap(client, folder, readonly=False)
            typ, _ = client.uid("STORE", _uid(uid), "+FLAGS.SILENT", r"(\Deleted)")
            if typ != "OK":
                raise MailError("could not delete message")
            client.expunge()
        except imaplib.IMAP4.error as exc:
            raise MailError("could not delete message") from exc
        finally:
            self._close(client)

    def _snapshot_sync(self, account: MailAccount, folder: str) -> MailCursor:
        if account.protocol == "pop3":
            pop_client = self._connect_pop3(account)
            try:
                pop_uids = _pop3_uidl(pop_client)
                return MailCursor(folder="INBOX", uids=pop_uids)
            finally:
                self._close(pop_client)
        imap_client = self._connect_imap(account)
        try:
            self._select_imap(imap_client, folder, readonly=True)
            uidvalidity = _imap_uidvalidity(imap_client)
            imap_uids = self._imap_search(imap_client)
            return MailCursor(
                folder=folder,
                uidvalidity=uidvalidity,
                last_uid=str(max(imap_uids) if imap_uids else 0),
            )
        except imaplib.IMAP4.error as exc:
            raise MailError("could not read IMAP mailbox state") from exc
        finally:
            self._close(imap_client)

    def _new_messages_sync(
        self, account: MailAccount, folder: str, cursor: MailCursor, limit: int
    ) -> tuple[list[MailSummary], MailCursor]:
        bounded = max(1, min(100, int(limit)))
        if account.protocol == "pop3":
            pop_client = self._connect_pop3(account)
            try:
                current = _pop3_uidl(pop_client)
                seen = set(cursor.uids)
                fresh_uids = [uid for uid in current if uid not in seen][-bounded:]
                summaries: list[MailSummary] = []
                uid_map = _pop3_uid_map(pop_client)
                for uid in fresh_uids:
                    number = uid_map.get(uid)
                    if number is None:
                        continue
                    raw = _pop3_top(pop_client, number)
                    detail = parse_message(raw, uid=uid, folder="INBOX", limits=self.limits)
                    summaries.append(detail.summary)
                return summaries, MailCursor(folder="INBOX", uids=current)
            finally:
                self._close(pop_client)
        imap_client = self._connect_imap(account)
        try:
            self._select_imap(imap_client, folder, readonly=True)
            uidvalidity = _imap_uidvalidity(imap_client)
            if cursor.uidvalidity and uidvalidity and cursor.uidvalidity != uidvalidity:
                snapshot = self._snapshot_sync(account, folder)
                return [], snapshot
            try:
                last_uid = int(cursor.last_uid or 0)
            except ValueError:
                last_uid = 0
            imap_uids = self._imap_search(imap_client, uid_min=last_uid + 1)
            selected = imap_uids[:bounded]
            summaries = [self._imap_summary(imap_client, folder, uid) for uid in selected]
            new_last = max([last_uid, *selected]) if selected else last_uid
            return summaries, MailCursor(
                folder=folder, uidvalidity=uidvalidity, last_uid=str(new_last)
            )
        except imaplib.IMAP4.error as exc:
            raise MailError("could not poll IMAP folder") from exc
        finally:
            self._close(imap_client)

    # -- POP3 ------------------------------------------------------------

    def _pop3_list_sync(
        self, account: MailAccount, *, query: str, unread: bool, limit: int
    ) -> list[MailSummary]:
        del unread  # POP3 has no server-side read flags.
        client = self._connect_pop3(account)
        try:
            uid_map = _pop3_uid_map(client)
            items = sorted(uid_map.items(), key=lambda item: item[1], reverse=True)
            results: list[MailSummary] = []
            for uid, number in items:
                if len(results) >= limit:
                    break
                raw = _pop3_top(client, number)
                detail = parse_message(raw, uid=uid, folder="INBOX", limits=self.limits)
                if query.strip() and not _matches_query(detail.summary, query):
                    continue
                results.append(detail.summary)
            return results
        finally:
            self._close(client)

    def _pop3_get_sync(
        self, account: MailAccount, uid: str, *, include_attachment_text: bool
    ) -> MailDetail:
        client = self._connect_pop3(account)
        try:
            uid_map = _pop3_uid_map(client)
            number = uid_map.get(str(uid))
            if number is None:
                raise MailError("POP3 message not found")
            _resp, lines, _octets = client.retr(number)
            raw = b"\r\n".join(lines) + b"\r\n"
            return parse_message(
                raw,
                uid=str(uid),
                folder="INBOX",
                limits=self.limits,
                include_attachment_text=include_attachment_text,
            )
        except poplib.error_proto as exc:
            raise MailError("POP3 message fetch failed") from exc
        finally:
            self._close(client)

    # -- SMTP ------------------------------------------------------------

    def _send_sync(
        self, account: MailAccount, message: EmailMessage, recipients: list[str]
    ) -> None:
        server = self._connect_smtp(account)
        try:
            server.send_message(message, from_addr=account.email, to_addrs=recipients)
        except smtplib.SMTPException as exc:
            raise MailError("SMTP send failed") from exc
        finally:
            self._close(server)


def _imap_flag(flag: str) -> str:
    normalized = flag.strip().lower()
    if normalized in {"\\seen", "seen", "read"}:
        return r"\Seen"
    if normalized in {"\\flagged", "flagged"}:
        return r"\Flagged"
    if normalized in {"\\answered", "answered"}:
        return r"\Answered"
    raise MailError("unsupported message flag")


def _uid(value: str) -> str:
    try:
        number = int(str(value).strip())
    except ValueError as exc:
        raise MailError("message uid must be numeric") from exc
    if number <= 0:
        raise MailError("message uid must be positive")
    return str(number)


def _imap_quote(value: str) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 512 or _CONTROL_RE.search(raw) or "\r" in raw or "\n" in raw:
        raise MailError("invalid IMAP folder or query")
    return '"' + raw.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _imap_date(value: str, *, plus_day: bool = False) -> str:
    raw = str(value or "").strip()
    match = _DATE_RE.match(raw)
    if not match:
        raise MailError("date must use YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(match.group(0))
    except ValueError as exc:
        raise MailError("invalid date") from exc
    if plus_day:
        parsed = parsed + timedelta(days=1)
    return f"{parsed.day:02d}-{_MONTHS[parsed.month - 1]}-{parsed.year}"


def _imap_uidvalidity(client: imaplib.IMAP4) -> str:
    typ, data = client.response("UIDVALIDITY")
    if typ == "UIDVALIDITY" and data and data[0]:
        raw = data[0]
        return raw.decode("ascii", errors="replace") if isinstance(raw, bytes) else str(raw)
    # Fallback for servers where response() is empty: parse SELECT untagged data.
    _, values = client.response("UIDVALIDITY")
    if values and values[0]:
        raw = values[0]
        return raw.decode("ascii", errors="replace") if isinstance(raw, bytes) else str(raw)
    return ""


def _pop3_uidl(client: poplib.POP3) -> tuple[str, ...]:
    _resp, lines, _octets = client.uidl()
    result: list[str] = []
    for line in lines:
        text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
        parts = text.split()
        if len(parts) >= 2:
            result.append(parts[1])
    return tuple(result)


def _pop3_uid_map(client: poplib.POP3) -> dict[str, int]:
    _resp, lines, _octets = client.uidl()
    mapping: dict[str, int] = {}
    for line in lines:
        text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
        parts = text.split()
        if len(parts) >= 2:
            try:
                mapping[parts[1]] = int(parts[0])
            except ValueError:
                continue
    return mapping


def _pop3_top(client: poplib.POP3, number: int) -> bytes:
    try:
        _resp, lines, _octets = client.top(number, 0)
    except poplib.error_proto:
        _resp, lines, _octets = client.retr(number)
    return b"\r\n".join(lines) + b"\r\n"


def _matches_query(summary: MailSummary, query: str) -> bool:
    needle = query.strip().casefold()
    if not needle:
        return True
    haystack = " ".join(
        [summary.subject, summary.sender, summary.recipients, summary.snippet]
    ).casefold()
    return needle in haystack
