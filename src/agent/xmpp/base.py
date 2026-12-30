"""Shared behaviour for C2S and component transports.

Handles plugin registration, event decoding into transport-neutral dataclasses,
and reconnection bookkeeping. Concrete subclasses create the Slixmpp stream.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import slixmpp
from slixmpp.types import PresenceArgs
from slixmpp.xmlstream import ET, JID, tostring
from slixmpp.xmlstream.handler.collector import Collector
from slixmpp.xmlstream.matcher import MatchXMLMask

from agent.agents.protocol import AGENT_NAMESPACE
from agent.config.models import AppConfig, RoomConfig
from agent.errors import SecurityError, TimeoutError_, XMPPError
from agent.mam.models import MAMMessage, MAMResult
from agent.net.upload import UploadError, UploadSlot
from agent.pubsub import PEP_NAMESPACES
from agent.security.authorization import bare_jid
from agent.xmpp.events import (
    MessageEvent,
    MUCInviteEvent,
    MUCMessageEvent,
    MUCPrivateMessageEvent,
    MUCSubjectEvent,
    PresenceEvent,
    PubSubEvent,
)
from agent.xmpp.markup import MarkupResult, MarkupSpan, markdown_to_markup
from agent.xmpp.xhtml import render_xhtml_im

MessageType = Literal["chat", "error", "groupchat", "headline", "normal"]

_MUC_USER_NS = "http://jabber.org/protocol/muc#user"
MAM_FULLTEXT_FEATURE = "urn:xmpp:fulltext:0"
MAM_FULLTEXT_FIELD = f"{{{MAM_FULLTEXT_FEATURE}}}fulltext"
_OOB_NS = "jabber:x:oob"
_OCCUPANT_ID_NS = "urn:xmpp:occupant-id:0"
_HATS_NS = "urn:xmpp:hats:0"
_MAX_HATS = 32
_MAX_HAT_URI = 512
_MAX_HAT_TITLE = 256
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_RAW_MAX_CHARS = 4000
_RAW_MAX_SCOPES = 256

log = logging.getLogger(__name__)

MessageCallback = Callable[[MessageEvent], Awaitable[None]]
MUCCallback = Callable[[RoomConfig, MUCMessageEvent], Awaitable[None]]
MUCPrivateCallback = Callable[[RoomConfig, MUCPrivateMessageEvent], Awaitable[None]]
PresenceCallback = Callable[[PresenceEvent], Awaitable[None]]

#: Plugins registered on both transports (SPEC §5, §6, §7, §25, §41-43).
BASE_PLUGINS = (
    "xep_0030",  # Service Discovery
    "xep_0060",  # PubSub
    "xep_0066",  # Out-of-Band Data (attachments)
    "xep_0071",  # XHTML-IM (dependency of xep_0394)
    "xep_0085",  # Chat State Notifications
    "xep_0115",  # Entity Capabilities
    "xep_0163",  # PEP (depends on 0030/0060/0115)
    "xep_0199",  # Ping / keepalive
    "xep_0394",  # Message Markup
)


class BaseTransport:
    """Wraps a Slixmpp stream and exposes the :class:`XMPPTransport` interface."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.xmpp: slixmpp.basexmpp.BaseXMPP | None = None
        self._rooms: dict[str, RoomConfig] = {room.jid.lower(): room for room in config.rooms}
        self._joining_rooms: set[str] = set()
        self._occupant_id_supported: dict[str, bool] = {}
        self._connected = asyncio.Event()
        self._disconnected = asyncio.Event()
        self._connect_failed = asyncio.Event()
        self._connect_error: Exception | None = None
        self._closing = False
        self._ever_connected = False
        self._reconnect_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._raw_stanzas: OrderedDict[tuple[str, ...], str] = OrderedDict()
        self._mam_fulltext_supported: dict[str, bool] = {}

        self.on_message: MessageCallback | None = None
        self.on_muc_message: MUCCallback | None = None
        self.on_muc_private_message: MUCPrivateCallback | None = None
        self.on_presence: PresenceCallback | None = None
        self.on_pubsub: Callable[[PubSubEvent], Awaitable[None]] | None = None
        self.on_muc_invite: Callable[[MUCInviteEvent], Awaitable[None]] | None = None
        self.on_muc_subject: Callable[[MUCSubjectEvent], Awaitable[None]] | None = None
        self.on_connected: Callable[[], Awaitable[None]] | None = None
        self.on_disconnected: Callable[[], Awaitable[None]] | None = None
        #: Returns True (approve), False (reject) or None (ignore) for a roster
        #: subscription request.
        self.subscription_decider: Callable[[str], bool | None] | None = None
        self._pubsub_subscriptions = [sub for sub in config.pubsub.subscriptions if sub.enabled]
        self._pep_namespaces = [
            PEP_NAMESPACES[event_type]
            for event_type in config.pubsub.pep.event_types
            if config.pubsub.pep.enabled and event_type in PEP_NAMESPACES
        ]

    # -- lifecycle hooks (subclass responsibility) -----------------------

    def _build_stream(self) -> slixmpp.basexmpp.BaseXMPP:
        raise NotImplementedError

    def _connect_stream(self, xmpp: slixmpp.basexmpp.BaseXMPP) -> None:
        """Initiate the underlying connection (subclasses may pass a host/port)."""
        xmpp.connect()

    # -- public API ------------------------------------------------------

    async def connect(self) -> None:
        self._closing = False
        self._ever_connected = False
        self._connect_failed.clear()
        self._connect_error = None
        xmpp = self._build_stream()
        self.xmpp = xmpp
        self._register_plugins(xmpp)
        self._register_handlers(xmpp)
        self._connect_stream(xmpp)
        connected = asyncio.create_task(self._connected.wait())
        failed = asyncio.create_task(self._connect_failed.wait())
        try:
            await asyncio.wait(
                {connected, failed},
                timeout=self.config.xmpp.connection_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (connected, failed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(connected, failed, return_exceptions=True)
        if self._connected.is_set() and not self._connect_failed.is_set():
            return
        if self._connect_error is not None:
            raise self._connect_error
        if not self._connected.is_set():
            raise TimeoutError_("Timed out waiting for XMPP connection/authentication")

    def _register_plugins(self, xmpp: slixmpp.basexmpp.BaseXMPP) -> None:
        plugins = list(BASE_PLUGINS)
        if self.config.skills.http_upload.get("enabled", True):
            plugins.extend(("xep_0128", "xep_0363"))
        if self.config.mam.enabled:
            plugins.append("xep_0313")
        for plugin in plugins:
            try:
                xmpp.register_plugin(plugin)
            except Exception:  # pragma: no cover - plugin availability varies
                log.debug("Plugin %s unavailable", plugin)

    def _register_handlers(self, xmpp: slixmpp.basexmpp.BaseXMPP) -> None:
        xmpp.add_event_handler("session_start", self._on_session_start)
        xmpp.add_event_handler("disconnected", self._on_disconnected)
        xmpp.add_event_handler("message", self._on_message)
        xmpp.add_event_handler("presence", self._on_presence)
        xmpp.add_event_handler("pubsub_publish", self._on_pubsub_publish)
        # Roster subscription requests: accept only allowlisted senders.
        xmpp.add_event_handler("roster_subscription_request", self._on_subscription_request)

    def _on_subscription_request(self, presence: Any) -> None:
        """Decide whether to approve an incoming roster subscription.

        The application wires :attr:`subscription_decider` to the authorizer.
        When unset, nothing is auto-approved (fail closed).
        """
        if self.subscription_decider is None:
            return
        try:
            from_jid = str(presence["from"].bare)
            decision = self.subscription_decider(from_jid)
            if decision is None:
                log.info("Ignoring roster subscription from %s", from_jid)
                return
            item = self.xmpp.roster[presence["to"]][presence["from"]]  # type: ignore[union-attr]
            if decision:
                log.info("Approving roster subscription from %s", from_jid)
                item.authorize()
                if self.config.security.request_presence_subscription:
                    self._request_presence_subscription(item, from_jid)
            else:
                log.info("Rejecting roster subscription from %s", from_jid)
                item.unauthorize()
        except Exception:  # pragma: no cover - roster internals vary
            log.exception("Failed to handle subscription request")

    @staticmethod
    def _request_presence_subscription(item: Any, jid: str) -> None:
        """Ask for the contact's presence after approving their subscription."""
        try:
            if item["to"] or item["pending_out"]:
                return
            item.subscribe()
            log.info("Requesting reciprocal presence subscription from %s", jid)
        except Exception:  # pragma: no cover - roster internals vary
            log.exception("Failed to request reciprocal presence from %s", jid)

    def register_muc(self, xmpp: slixmpp.basexmpp.BaseXMPP) -> None:
        """Register MUC support (C2S only)."""
        xmpp.register_plugin("xep_0045")
        xmpp.register_plugin("xep_0421")
        xmpp.add_event_handler("groupchat_message", self._on_groupchat_message)
        xmpp.add_event_handler("groupchat_presence", self._on_groupchat_presence)
        xmpp.add_event_handler("groupchat_invite", self._on_groupchat_invite)
        xmpp.add_event_handler("groupchat_subject", self._on_groupchat_subject)

    # -- room registration (config + runtime) ----------------------------

    def register_room(self, room: RoomConfig) -> None:
        """Track a room so its messages are routed to the runtime.

        Config-defined rooms are registered at construction; rooms added at
        runtime (e.g. via ``/join``) go through the same map.
        """
        self._rooms[room.jid.lower()] = room

    def unregister_room(self, room_jid: str) -> None:
        self._rooms.pop(room_jid.lower(), None)

    def room_for(self, room_jid: str) -> RoomConfig | None:
        return self._rooms.get(room_jid.lower())

    def rooms(self) -> list[RoomConfig]:
        return list(self._rooms.values())

    def is_connected(self) -> bool:
        return self._connected.is_set()

    # -- inbound raw snapshot (admin /raw diagnostic) --------------------

    def _remember_raw(self, key: tuple[str, ...], msg: Any) -> None:
        try:
            body = str(msg["body"] or "").strip()
            if not body or body.split(None, 1)[0].lower() == "/raw":
                return
            xml = msg.xml
            raw = tostring(xml) if xml is not None else ""
        except Exception:  # noqa: BLE001 - diagnostics must never break routing
            return
        if not raw:
            return
        if len(raw) > _RAW_MAX_CHARS:
            raw = raw[:_RAW_MAX_CHARS] + "\n… [truncated]"
        self._raw_stanzas[key] = raw
        self._raw_stanzas.move_to_end(key)
        while len(self._raw_stanzas) > _RAW_MAX_SCOPES:
            self._raw_stanzas.popitem(last=False)

    def last_raw(
        self,
        *,
        jid: str = "",
        room_jid: str | None = None,
        pm_nick: str = "",
    ) -> str | None:
        """Return the last captured inbound raw stanza for this conversation."""
        if room_jid and pm_nick.strip():
            key: tuple[str, ...] = (
                "pm",
                room_jid.strip().lower(),
                pm_nick.strip().lower(),
            )
        elif room_jid:
            key = ("room", room_jid.strip().lower())
        else:
            bare = bare_jid(jid).lower()
            if not bare:
                return None
            key = ("dm", bare)
        return self._raw_stanzas.get(key)

    # -- Slixmpp event handlers ------------------------------------------

    async def _on_session_start(self, event: Any = None) -> None:
        if not self._tls_policy_satisfied():
            self._reject_insecure_session()
            return
        self._connect_error = None
        self._connect_failed.clear()
        self._ever_connected = True
        self._connected.set()
        self._disconnected.clear()
        await self._after_connected()
        if self.xmpp is not None:
            try:
                self.xmpp.plugin["xep_0030"].add_feature(AGENT_NAMESPACE)
            except Exception:  # pragma: no cover - optional server/plugin support
                log.debug("Could not advertise agent namespace", exc_info=True)
        self._start_keepalive()
        if self.on_connected is not None:
            await self.on_connected()

    def _tls_policy_satisfied(self) -> bool:
        if self.config.xmpp.mode != "c2s" or not self.config.security.require_tls:
            return True
        return self._transport_is_tls()

    def _transport_is_tls(self) -> bool:
        if self.xmpp is None:
            return False
        transport = getattr(self.xmpp, "transport", None)
        if transport is None:
            return False
        try:
            ssl_object = transport.get_extra_info("ssl_object")
        except Exception:  # noqa: BLE001 - fake/closed transports vary
            return False
        return ssl_object is not None

    def _reject_insecure_session(self) -> None:
        message = (
            "XMPP session rejected: TLS is required by security.require_tls, "
            "but the connection is not encrypted"
        )
        log.error(message)
        self._connect_error = SecurityError(message)
        self._connect_failed.set()
        self._connected.clear()
        self._disconnected.set()
        if self.xmpp is None:
            return
        abort = getattr(self.xmpp, "abort", None)
        if callable(abort):
            try:
                abort()
                return
            except Exception:  # noqa: BLE001 - best effort
                log.debug("Failed to abort insecure XMPP stream", exc_info=True)
        disconnect = getattr(self.xmpp, "disconnect", None)
        if callable(disconnect):
            try:
                disconnect(wait=0)
            except Exception:  # noqa: BLE001 - best effort
                log.debug("Failed to close insecure XMPP stream", exc_info=True)

    async def _after_connected(self) -> None:
        """Subclass hook: send presence / rejoin rooms."""

    def _on_disconnected(self, event: Any = None) -> None:
        log.warning("XMPP disconnected: %s", event)
        self._connected.clear()
        self._disconnected.set()
        self._stop_keepalive()
        if (
            self._closing
            or not self.config.xmpp.reconnect
            or not self._ever_connected
            or self.xmpp is None
        ):
            return
        self._schedule_reconnect()

    # -- reconnection / keepalive ----------------------------------------

    def _reconnect_delay(self, attempt: int) -> float:
        base = max(0.01, float(self.config.xmpp.reconnect_base_seconds))
        maximum = max(base, float(self.config.xmpp.reconnect_max_seconds))
        exponent = min(max(attempt - 1, 0), 30)
        return float(min(maximum, base * (2**exponent)))

    def _schedule_reconnect(self) -> None:
        if (
            self._closing
            or not self.config.xmpp.reconnect
            or not self._ever_connected
            or self.xmpp is None
        ):
            return
        task = self._reconnect_task
        if task is not None and not task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    @staticmethod
    def _cancel_connection_attempt(xmpp: Any) -> None:
        cancel = getattr(xmpp, "cancel_connection_attempt", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001 - best effort cleanup
                log.debug("Failed to cancel XMPP connection attempt", exc_info=True)
        if getattr(xmpp, "transport", None) is not None:
            abort = getattr(xmpp, "abort", None)
            if callable(abort):
                try:
                    abort()
                except Exception:  # noqa: BLE001 - best effort cleanup
                    log.debug("Failed to abort XMPP connection attempt", exc_info=True)

    async def _reconnect_loop(self) -> None:
        xmpp = self.xmpp
        if xmpp is None:
            return
        attempt = 0
        cancelled = False
        try:
            while not self._closing and not self._connected.is_set():
                attempt += 1
                delay = self._reconnect_delay(attempt)
                log.info("XMPP reconnect attempt %d in %.2fs", attempt, delay)
                await asyncio.sleep(delay)
                if self._closing or self._connected.is_set():
                    return
                try:
                    self._connect_stream(xmpp)
                    await asyncio.wait_for(
                        self._connected.wait(),
                        timeout=self.config.xmpp.connection_timeout,
                    )
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except TimeoutError:
                    log.warning("XMPP reconnect attempt %d timed out", attempt)
                    self._cancel_connection_attempt(xmpp)
                except Exception as exc:  # noqa: BLE001 - retry transport errors
                    log.warning("XMPP reconnect attempt %d failed: %s", attempt, _short_error(exc))
                    self._cancel_connection_attempt(xmpp)
                else:
                    log.info("XMPP reconnected after %d attempt(s)", attempt)
                    return
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if self._reconnect_task is current:
                self._reconnect_task = None
            if (
                current is not None
                and not cancelled
                and not self._closing
                and self.xmpp is not None
                and not self._connected.is_set()
                and self.config.xmpp.reconnect
                and self._ever_connected
            ):
                self._schedule_reconnect()

    def _start_keepalive(self) -> None:
        self._stop_keepalive()
        interval = float(self.config.xmpp.keepalive_interval)
        if interval <= 0 or self.xmpp is None:
            return
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    def _stop_keepalive(self) -> None:
        task = self._keepalive_task
        if task is None:
            return
        self._keepalive_task = None
        if task is asyncio.current_task():
            return
        if not task.done():
            task.cancel()

    async def _keepalive_loop(self) -> None:
        xmpp = self.xmpp
        if xmpp is None:
            return
        interval = max(0.01, float(self.config.xmpp.keepalive_interval))
        timeout = max(0.01, float(self.config.xmpp.keepalive_timeout))
        try:
            while not self._closing and self._connected.is_set():
                await asyncio.sleep(interval)
                if self._closing or not self._connected.is_set():
                    return
                plugin = getattr(xmpp, "plugin", None)
                try:
                    ping_plugin = plugin["xep_0199"] if plugin is not None else None
                except (KeyError, TypeError):
                    ping_plugin = None
                ping = getattr(ping_plugin, "ping", None)
                if not callable(ping):
                    return
                try:
                    await ping(timeout=timeout)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - ping timeout/error
                    log.warning("XMPP keepalive failed: %s; reconnecting", _short_error(exc))
                    self._force_reconnect()
                    return
        finally:
            if self._keepalive_task is asyncio.current_task():
                self._keepalive_task = None

    def _force_reconnect(self) -> None:
        if self._closing:
            return
        self._connected.clear()
        self._disconnected.set()
        if self.xmpp is not None:
            transport = getattr(self.xmpp, "transport", None)
            abort = getattr(self.xmpp, "abort", None)
            if transport is not None and callable(abort):
                try:
                    abort()
                except Exception:  # noqa: BLE001 - best effort
                    log.debug("Failed to abort unresponsive XMPP connection", exc_info=True)
            else:
                disconnect = getattr(self.xmpp, "disconnect", None)
                if callable(disconnect):
                    try:
                        disconnect(wait=0)
                    except Exception:  # noqa: BLE001 - best effort
                        log.debug("Failed to close unresponsive XMPP stream", exc_info=True)
        if self.config.xmpp.reconnect and self._ever_connected:
            self._schedule_reconnect()

    async def _on_message(self, msg: Any) -> None:
        if msg["type"] not in ("chat", "normal"):
            return
        if _is_delayed_message(msg):
            log.debug("Ignoring delayed message from %s", msg["from"].bare)
            return
        body = (msg["body"] or "").strip()
        if not body:
            return
        from_jid = msg["from"]
        room_jid = str(from_jid.bare).lower()
        room = self._rooms.get(room_jid)
        if room is not None and from_jid.resource:
            nick = str(from_jid.resource)
            if nick == room.nick:
                return
            self._remember_raw(("pm", room_jid, nick.lower()), msg)
            real_jid = _presence_jid(msg) or ""
            supported = await self._supports_occupant_id(room_jid)
            pm_event = MUCPrivateMessageEvent(
                room_jid=room_jid,
                sender_jid=f"{room_jid}/{nick}",
                nick=nick,
                text=body,
                message_id=msg["id"] or None,
                attachments=_extract_oob(msg),
                real_jid=real_jid,
                anonymous=not real_jid,
                affiliation=self._occupant_affiliation(room_jid, nick, msg),
                occupant_id=self._occupant_id(msg, supported),
            )
            if self.on_muc_private_message is not None:
                await self.on_muc_private_message(room, pm_event)
            return
        self._remember_raw(("dm", str(from_jid.bare).lower()), msg)
        dm_event = MessageEvent(
            sender_jid=str(from_jid.bare),
            text=body,
            message_id=msg["id"] or None,
            attachments=_extract_oob(msg),
        )
        if self.on_message is not None:
            await self.on_message(dm_event)

    async def _on_groupchat_message(self, msg: Any) -> None:
        room_jid = str(msg["from"].bare).lower()
        room = self._rooms.get(room_jid)
        if room is None:
            return
        # Only live groupchat messages; ignore errors/private MUC messages.
        if (msg["type"] or "") not in ("groupchat", ""):
            return
        if room_jid in self._joining_rooms or _is_delayed_message(msg):
            log.debug("Ignoring delayed/history MUC message in %s", room_jid)
            return
        body = (msg["body"] or "").strip()
        if not body:
            return
        nick = str(_muc_nick(msg) or "")
        if nick and nick == room.nick:
            # Never process our own messages (avoids reply loops).
            return
        self._remember_raw(("room", room_jid), msg)
        real_jid = _presence_jid(msg)
        sender_jid = real_jid or f"{room_jid}/{nick}"
        anonymous = real_jid is None
        affiliation = self._occupant_affiliation(room_jid, nick, msg)
        mentioned = _is_mention(body, room)
        addressed = _is_address(body, room)
        occupant_id = self._occupant_id(msg, await self._supports_occupant_id(room_jid))
        event = MUCMessageEvent(
            room_jid=room_jid,
            sender_jid=sender_jid,
            nick=nick,
            text=strip_mention(body, room),
            mentioned=mentioned,
            addressed=addressed,
            message_id=msg["id"] or None,
            attachments=_extract_oob(msg),
            anonymous=anonymous,
            affiliation=affiliation,
            occupant_id=occupant_id,
        )
        if self.on_muc_message is not None:
            await self.on_muc_message(room, event)

    async def _on_groupchat_presence(self, pres: Any) -> None:
        # Occupant tracking is maintained by xep_0045; surface changes.
        if self.on_presence is None:
            return
        room_jid = str(pres["from"].bare).lower()
        room = self._rooms.get(room_jid)
        if room is None:
            return
        nick = str(pres["from"].resource)
        jid = self._resolve_occupant_jid(room_jid, nick, pres)
        available = pres["type"] != "unavailable"
        await self.on_presence(
            PresenceEvent(
                jid=jid,
                available=available,
                status=pres["status"] or "",
                room_jid=room_jid,
                nick=nick,
                anonymous=bool(jid.startswith(f"{room_jid}/")),
                affiliation=self._occupant_affiliation(room_jid, nick, pres),
                initial=room_jid in self._joining_rooms,
                occupant_id=self._occupant_id(pres, await self._supports_occupant_id(room_jid)),
                hats=_extract_hats(pres),
            )
        )

    async def _supports_occupant_id(self, room_jid: str) -> bool:
        room = room_jid.strip().lower()
        if room in self._occupant_id_supported:
            return self._occupant_id_supported[room]
        try:
            if self.xmpp is None:
                return False
            info = await self.xmpp.plugin["xep_0030"].get_info(JID(room))
            try:
                disco = info["disco_info"]
            except (KeyError, TypeError):
                disco = info
            supported = _OCCUPANT_ID_NS in set(disco.get_features())
        except Exception:  # noqa: BLE001 - discovery must not break the room
            # A transient disco failure during join must not disable XEP-0421
            # until the next restart.
            log.debug("Occupant-id discovery failed for %s", room, exc_info=True)
            return False
        self._occupant_id_supported[room] = supported
        log.debug("Occupant-id support for %s: %s", room, supported)
        return supported

    @staticmethod
    def _occupant_id(stanza: Any, supported: bool) -> str:
        if not supported:
            return ""
        try:
            return str(stanza["occupant-id"]["id"] or "")
        except Exception:  # noqa: BLE001 - stanza may omit the element
            return ""

    async def _on_groupchat_invite(self, invite: Any) -> None:
        if self.on_muc_invite is None:
            return
        try:
            room_jid = str(invite["from"].bare).lower()
            payload = invite["muc"]["invite"]
            inviter = str(payload["from"] or invite["from"].bare)
            reason = str(payload["reason"] or "")
        except Exception:  # pragma: no cover - stanza variations
            log.exception("Failed to parse MUC invite")
            return
        await self.on_muc_invite(
            MUCInviteEvent(room_jid=room_jid, inviter_jid=inviter, reason=reason)
        )

    async def _on_groupchat_subject(self, msg: Any) -> None:
        if self.on_muc_subject is None:
            return
        room_jid = str(msg["from"].bare).lower()
        if room_jid not in self._rooms:
            return
        subject = str(msg["subject"] or "").strip()
        if not subject:
            return
        await self.on_muc_subject(
            MUCSubjectEvent(
                room_jid=room_jid,
                sender_jid=str(msg["from"]),
                subject=subject,
            )
        )

    async def _on_pubsub_publish(self, msg: Any) -> None:
        if self.on_pubsub is None:
            return
        try:
            items = msg["pubsub_event"]["items"]
            node = str(items["node"])
            payloads = [ET.tostring(item.xml, encoding="unicode") for item in items]
            await self.on_pubsub(
                PubSubEvent(
                    node=node,
                    sender_jid=str(msg["from"].bare),
                    payload="\n".join(payloads)[:20000],
                )
            )
        except Exception:  # pragma: no cover - malformed pubsub stanzas vary
            log.exception("Failed to handle pubsub publish")

    async def subscribe_pubsub(self) -> None:
        if self.xmpp is None:
            return
        for subscription in self._pubsub_subscriptions:
            if not subscription.service:
                log.warning(
                    "Skipping PubSub subscription %s without a service JID",
                    subscription.id,
                )
                continue
            try:
                await self.xmpp.plugin["xep_0060"].subscribe(  # type: ignore[no-untyped-call]
                    JID(subscription.service),
                    subscription.node,
                    timeout=10,
                )
            except Exception:  # pragma: no cover - remote errors vary
                log.exception("Failed to subscribe to PubSub node %s", subscription.node)

    async def _on_presence(self, pres: Any) -> None:
        if self.on_presence is None:
            return
        await self.on_presence(
            PresenceEvent(
                jid=str(pres["from"].bare),
                available=pres["type"] != "unavailable",
                status=pres["status"] or "",
                show=pres["show"] or "",
            )
        )

    def _resolve_occupant_jid(self, room_jid: str, nick: str, stanza: Any) -> str:
        """Best-effort mapping of a MUC nick to a real JID (may be anonymous)."""
        presence_hash = _presence_jid(stanza)
        if presence_hash:
            return presence_hash
        xmpp = self.xmpp
        if xmpp is not None:
            try:
                jid = xmpp.plugin["xep_0045"].get_jid_property(JID(room_jid), nick, "jid")
                if jid:
                    return str(jid)
            except Exception:  # pragma: no cover - anonymous rooms have no JID
                pass
        return f"{room_jid}/{nick}"

    def _occupant_affiliation(self, room_jid: str, nick: str, stanza: Any) -> str:
        """Return the occupant's affiliation (owner/admin/member/none).

        Affiliation is included in the ``muc#user/item`` element of every
        presence and is visible even in anonymous rooms where the real JID is
        hidden. The value is also cached from the xep_0045 roster.
        """
        item = _muc_item(stanza)
        if item is not None and item.get("affiliation"):
            return str(item.get("affiliation")).lower()
        xmpp = self.xmpp
        if xmpp is not None:
            try:
                value = xmpp.plugin["xep_0045"].get_jid_property(JID(room_jid), nick, "affiliation")
                if value:
                    return str(value).lower()
            except Exception:  # pragma: no cover - unknown occupant
                pass
        return ""

    # -- XEP-0313 MAM -----------------------------------------------------

    async def supports_mam_fulltext(self, target_jid: str | None) -> bool:
        """Return whether target advertises XEP-0431 urn:xmpp:fulltext:0."""
        if self.xmpp is None or not self._connected.is_set():
            return False
        if self.config.xmpp.mode == "component" and not target_jid:
            return False
        cache_key = (target_jid or "__personal__").lower()
        if cache_key in self._mam_fulltext_supported:
            return self._mam_fulltext_supported[cache_key]
        try:
            disco = self.xmpp.plugin["xep_0030"]
        except Exception:  # noqa: BLE001 - discovery unavailable
            self._mam_fulltext_supported[cache_key] = False
            return False
        if target_jid:
            probes = [target_jid]
        else:
            bare = str(getattr(self.xmpp.boundjid, "bare", "") or "")
            domain = str(getattr(self.xmpp.boundjid, "domain", "") or "")
            probes = [item for item in (bare, domain) if item]
        for probe in probes:
            try:
                info = await disco.get_info(JID(probe))
                try:
                    disco_info = info["disco_info"]
                except (KeyError, TypeError):
                    disco_info = info
                features = set(disco_info.get_features())
                if MAM_FULLTEXT_FEATURE in features:
                    self._mam_fulltext_supported[cache_key] = True
                    return True
            except Exception:  # noqa: BLE001 - try next discovery target
                continue
        self._mam_fulltext_supported[cache_key] = False
        return False

    async def _fetch_mam_fulltext(
        self,
        plugin: Any,
        *,
        target_jid: str | None,
        with_jid: str | None,
        start: str,
        end: str | None,
        page_size: int,
        max_messages: int,
        timeout: float,
        fulltext: str,
    ) -> MAMResult:
        """Issue a MAM query with the XEP-0431 fulltext form field."""
        xmpp = self.xmpp
        if xmpp is None:
            return MAMResult(supported=False, error="not connected")
        start_dt = _parse_mam_time(start)
        end_dt = _parse_mam_time(end) if end else None
        own_jid = str(getattr(xmpp.boundjid, "bare", "")).lower()
        room = self._rooms.get(str(target_jid or "").lower())
        room_nick = room.nick if room is not None else ""
        limit = max(1, min(int(page_size), int(max_messages)))
        try:
            iq, stanza_mask = plugin._pre_mam_retrieve(
                JID(target_jid) if target_jid else None,
                start_dt,
                end_dt,
                JID(with_jid) if with_jid else None,
                None,
            )
            apply_mam_fulltext_form(iq["mam"], fulltext)
            iq["mam"]["rsm"]["max"] = str(limit)
            query_id = str(iq["id"])
            stanza_mask["mam_result"]["queryid"] = query_id
            collector = Collector(f"MAM_Fulltext_{query_id}", MatchXMLMask(str(stanza_mask)))
            xmpp.register_handler(collector)
            try:
                await iq.send(timeout=max(0.1, float(timeout)))
            finally:
                results = collector.stop()
        except TimeoutError:
            log.warning("MAM fulltext query timed out for %s", target_jid or "personal archive")
            return MAMResult(supported=True, error="timeout")
        except Exception as exc:  # noqa: BLE001 - fail-soft XEP-0431
            text = str(exc).lower()
            if "feature-not-implemented" in text or "service-unavailable" in text:
                return MAMResult(supported=True, error="fulltext_unsupported")
            log.warning(
                "MAM fulltext query failed for %s: %s",
                target_jid or "personal archive",
                type(exc).__name__,
            )
            return MAMResult(supported=True, error=type(exc).__name__)
        messages: list[MAMMessage] = []
        for stanza in results:
            parsed = parse_mam_stanza(
                stanza,
                own_jid=own_jid,
                target_jid=target_jid,
                room_nick=room_nick,
            )
            if parsed is not None:
                messages.append(parsed)
            if len(messages) >= max_messages:
                break
        has_more = len(messages) >= limit
        return MAMResult(
            messages=messages,
            complete=not has_more,
            has_more=has_more,
            query_id=str(iq["id"]) if "iq" in locals() else "",
        )

    async def fetch_mam(
        self,
        *,
        target_jid: str | None,
        with_jid: str | None,
        start: str,
        end: str | None,
        page_size: int,
        max_messages: int,
        timeout: float,
        fulltext: str = "",
        reverse: bool = False,
    ) -> MAMResult:
        """Query XEP-0313 MAM and return transport-neutral messages.

        Personal DM archives are only available in C2S mode. Component mode
        returns ``unsupported`` for personal archives and tries MUC MAM only
        when a target room JID is given.
        """
        if self.xmpp is None or not self._connected.is_set():
            return MAMResult(supported=False, error="not connected")
        if self.config.xmpp.mode == "component" and not target_jid:
            return MAMResult(supported=False, error="component personal archive unsupported")
        plugin = None
        try:
            plugin = self.xmpp.plugin["xep_0313"]
        except Exception:  # noqa: BLE001 - plugin may be unavailable
            plugin = getattr(getattr(self.xmpp, "plugin", None), "get", lambda _k: None)("xep_0313")
        if plugin is None or not hasattr(plugin, "iterate"):
            return MAMResult(supported=False, error="MAM is not supported by this transport")
        if fulltext.strip():
            if not await self.supports_mam_fulltext(target_jid):
                return MAMResult(supported=True, error="fulltext_unsupported")
            return await self._fetch_mam_fulltext(
                plugin,
                target_jid=target_jid,
                with_jid=with_jid,
                start=start,
                end=end,
                page_size=page_size,
                max_messages=max_messages,
                timeout=timeout,
                fulltext=fulltext.strip(),
            )
        start_dt = _parse_mam_time(start)
        end_dt = _parse_mam_time(end) if end else None
        own_jid = str(getattr(self.xmpp.boundjid, "bare", "")).lower()
        room = self._rooms.get(str(target_jid or "").lower())
        room_nick = room.nick if room is not None else ""

        async def _collect() -> list[MAMMessage]:
            messages: list[MAMMessage] = []
            iterator = plugin.iterate(
                jid=JID(target_jid) if target_jid else None,
                start=start_dt,
                end=end_dt,
                with_jid=JID(with_jid) if with_jid else None,
                reverse=bool(reverse),
                rsm={"max": max(1, int(page_size))},
                total=max(1, int(max_messages)),
            )
            async for stanza in iterator:
                parsed = parse_mam_stanza(
                    stanza,
                    own_jid=own_jid,
                    target_jid=target_jid,
                    room_nick=room_nick,
                )
                if parsed is not None:
                    messages.append(parsed)
                if len(messages) >= max_messages:
                    break
            return messages

        try:
            messages = await asyncio.wait_for(_collect(), timeout=max(0.1, float(timeout)))
        except TimeoutError:
            log.warning("MAM query timed out for %s", target_jid or "personal archive")
            return MAMResult(supported=True, error="timeout")
        except Exception as exc:  # noqa: BLE001 - MAM errors must stay fail-soft
            log.warning(
                "MAM query failed for %s: %s",
                target_jid or "personal archive",
                type(exc).__name__,
            )
            return MAMResult(supported=True, error=type(exc).__name__)
        has_more = len(messages) >= max_messages
        return MAMResult(messages=messages, complete=not has_more, has_more=has_more)

    # -- outbound messaging ----------------------------------------------

    async def send_message(
        self,
        to_jid: str,
        body: str,
        *,
        message_type: MessageType = "chat",
        composing: bool = False,
        oob_url: str = "",
        oob_desc: str = "",
    ) -> None:
        if self.xmpp is None:
            raise XMPPError("Transport is not connected")
        self._send_message_stanza(to_jid, body, message_type, oob_url=oob_url, oob_desc=oob_desc)
        if composing:
            self._send_chat_state(to_jid, "active")

    async def send_chat_state(self, to_jid: str, state: str) -> None:
        if self.xmpp is None:
            return
        self._send_chat_state(to_jid, state)

    def _send_chat_state(self, to_jid: str, state: str) -> None:
        """Attach an XEP-0085 chat state to an empty message (no body)."""
        assert self.xmpp is not None
        message = self.xmpp.make_message(mto=JID(to_jid), mtype="chat")
        message["chat_state"] = state
        message.send()

    def _send_message_stanza(
        self,
        to_jid: str,
        body: str,
        message_type: MessageType,
        *,
        oob_url: str = "",
        oob_desc: str = "",
    ) -> None:
        assert self.xmpp is not None
        markup = markdown_to_markup(body)
        if not markup.has_markup and not oob_url:
            self.xmpp.send_message(mto=JID(to_jid), mbody=markup.body, mtype=message_type)
            return
        message = self.xmpp.make_message(mto=JID(to_jid), mbody=markup.body, mtype=message_type)
        if markup.has_markup:
            self._apply_markup(message, markup)
            self._apply_xhtml_im(message, body)
        if oob_url:
            _apply_oob(message, oob_url, oob_desc)
        message.send()

    def _apply_xhtml_im(self, message: Any, body: str) -> None:
        """Attach XHTML-IM (XEP-0071) for clients that do not support XEP-0394."""
        try:
            message["html"]["body"] = render_xhtml_im(body)
        except Exception:  # noqa: BLE001 - formatting must never block a reply
            log.debug("Failed to build XHTML-IM, sending markup/plain only")

    def _apply_markup(self, message: Any, markup: MarkupResult) -> None:
        """Attach XEP-0394 elements to a message stanza."""
        from slixmpp.plugins.xep_0394.stanza import (
            BlockCode,
            BlockQuote,
            Li,
            List,
            Span,
        )

        container = message["markup"]
        for element in markup.elements:
            if isinstance(element, MarkupSpan):
                span = Span()
                span["start"] = element.start
                span["end"] = element.end
                # Slixmpp 1.10 only knows emphasis/code/deleted; add <strong/>
                # (XEP-0394 v0.3) manually when requested.
                supported = [t for t in element.types if t != "strong"]
                span["types"] = supported
                if "strong" in element.types:
                    from slixmpp.xmlstream import ET

                    span.xml.append(ET.Element("{urn:xmpp:markup:0}strong"))
                container.append(span)
            elif element.kind == "bcode":
                code = BlockCode()
                code["start"] = element.start
                code["end"] = element.end
                if element.language:
                    code["language"] = element.language
                container.append(code)
            elif element.kind == "bquote":
                quote = BlockQuote()
                quote["start"] = element.start
                quote["end"] = element.end
                container.append(quote)
            elif element.kind == "list":
                listing = List()
                listing["start"] = element.start
                listing["end"] = element.end
                # Slixmpp 1.10 predates the `ordered` attribute of XEP-0394 v0.3.
                if element.ordered:
                    listing.xml.set("ordered", "true")
                for item_start in element.items:
                    li = Li()
                    li["start"] = item_start
                    listing.append(li)
                container.append(listing)

    async def send_presence(
        self, *, show: str = "", status: str = "", to_jid: str | None = None
    ) -> None:
        if self.xmpp is None:
            return
        self.xmpp.send_presence(
            pfrom=JID(to_jid) if to_jid else None,
            pshow=show or None,
            pstatus=status or None,
        )

    async def join_muc(self, room_jid: str, nick: str, *, password: str = "") -> None:
        if self.xmpp is None:
            return
        presence_options: PresenceArgs | None = None
        if self.config.xmpp.mode == "component":
            presence_options = {"pfrom": str(self.xmpp.boundjid)}
        key = room_jid.lower()
        self._joining_rooms.add(key)
        try:
            await self.xmpp.plugin["xep_0045"].join_muc_wait(
                JID(room_jid),
                nick,
                password=password or None,
                maxchars=0,
                presence_options=presence_options,
                timeout=max(1, int(self.config.xmpp.connection_timeout)),
            )
        finally:
            self._joining_rooms.discard(key)

    async def join_configured_rooms(self) -> None:
        """Join all configured rooms concurrently; one failure must not abort startup."""
        rooms = list(self._rooms.values())
        if not rooms:
            return
        results = await asyncio.gather(
            *(self.join_muc(room.jid, room.nick, password=room.password) for room in rooms),
            return_exceptions=True,
        )
        for room, result in zip(rooms, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                log.warning("Failed to join MUC %s: %s", room.jid, _short_error(result))

    async def leave_muc(self, room_jid: str, nick: str, *, status: str = "") -> None:
        if self.xmpp is None:
            return
        self.xmpp.plugin["xep_0045"].leave_muc(JID(room_jid), nick, msg=status)

    async def set_muc_subject(self, room_jid: str, subject: str) -> None:
        if self.xmpp is None:
            return
        self.xmpp.plugin["xep_0045"].set_subject(JID(room_jid), subject)

    async def invite_to_muc(self, room_jid: str, jid: str, reason: str = "") -> None:
        if self.xmpp is None:
            return
        self.xmpp.plugin["xep_0045"].invite(JID(room_jid), JID(jid), reason=reason)

    async def send_muc_message(
        self,
        room_jid: str,
        body: str,
        *,
        oob_url: str = "",
        oob_desc: str = "",
    ) -> None:
        if self.xmpp is None:
            raise XMPPError("Transport is not connected")
        self._send_message_stanza(room_jid, body, "groupchat", oob_url=oob_url, oob_desc=oob_desc)

    async def send_muc_private_message(
        self,
        room_jid: str,
        nick: str,
        body: str,
        *,
        oob_url: str = "",
        oob_desc: str = "",
    ) -> None:
        if self.xmpp is None:
            raise XMPPError("Transport is not connected")
        self._send_message_stanza(
            f"{room_jid}/{nick}", body, "chat", oob_url=oob_url, oob_desc=oob_desc
        )

    # -- XEP-0363 HTTP File Upload ---------------------------------------

    async def request_upload_slot(
        self, *, filename: str, size: int, content_type: str
    ) -> UploadSlot:
        """Discover the account's upload service and request a PUT/GET slot."""
        if self.xmpp is None:
            raise UploadError("slot_failed")
        plugins = getattr(self.xmpp, "plugin", None)
        try:
            plugin = plugins["xep_0363"] if plugins is not None else None
        except (KeyError, TypeError):
            plugin = None
        if plugin is None:
            raise UploadError("no_service")
        try:
            info = await plugin.find_upload_service()
        except Exception as exc:  # noqa: BLE001 - IQ/discovery errors vary
            log.warning("HTTP upload service discovery failed: %s", _short_error(exc))
            raise UploadError("no_service") from exc
        if info is None:
            raise UploadError("no_service")
        max_size = _upload_max_file_size(info)
        if max_size is not None and size > max_size:
            raise UploadError("too_large", size=size, limit=max_size)
        try:
            service_jid = info["from"]
            slot_iq = await plugin.request_slot(service_jid, Path(filename), size, content_type)
            slot = slot_iq["http_upload_slot"]
            put = slot["put"]
            get = slot["get"]
            put_url = str(put["url"] or "")
            get_url = str(get["url"] or "")
            headers: dict[str, str] = {}
            raw_headers = put["headers"]
            if raw_headers:
                for header in raw_headers:
                    headers[str(header["name"])] = str(header["value"])
        except Exception as exc:  # noqa: BLE001 - malformed/unexpected IQ shape
            log.warning("HTTP upload slot request failed: %s", _short_error(exc))
            raise UploadError("slot_failed") from exc
        if not put_url or not get_url:
            raise UploadError("slot_invalid")
        return UploadSlot(put_url=put_url, get_url=get_url, headers=headers)

    async def disconnect(self) -> None:
        self._closing = True
        self._stop_keepalive()
        task = self._reconnect_task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - shutdown must be best effort
                pass
            self._reconnect_task = None
        if self.xmpp is None:
            self._connected.clear()
            self._disconnected.set()
            return
        if self.config.xmpp.mode == "c2s":
            for room in self._rooms.values():
                try:
                    await self.leave_muc(room.jid, room.nick, status="Agent shutting down")
                except Exception:  # pragma: no cover - best effort
                    log.debug("Failed to leave %s", room.jid)
        try:
            result = self.xmpp.disconnect()
            if result is not None:
                await asyncio.wait_for(result, timeout=5.0)
        except Exception:  # noqa: BLE001 - shutdown must be best effort
            log.debug("Error while closing XMPP stream", exc_info=True)
        finally:
            self._connected.clear()
            self._disconnected.set()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _upload_max_file_size(info: Any) -> int | None:
    try:
        disco = info["disco_info"]
        iterables = disco.iterables
    except (KeyError, TypeError, AttributeError):
        return None
    for form in iterables:
        try:
            values = form["values"]
            if values.get("FORM_TYPE") != ["urn:xmpp:http:upload:0"]:
                continue
            raw = values.get("max-file-size")
            if not raw:
                continue
            value = int(raw[0] if isinstance(raw, (list, tuple)) else raw)
            if value > 0:
                return value
        except (KeyError, TypeError, ValueError, IndexError):
            continue
    return None


def _apply_oob(message: Any, url: str, desc: str = "") -> None:
    """Attach XEP-0066 Out-of-Band Data to an outgoing message."""
    namespace = "jabber:x:oob"
    element = ET.Element(f"{{{namespace}}}x")
    url_element = ET.SubElement(element, f"{{{namespace}}}url")
    url_element.text = url
    if desc:
        desc_element = ET.SubElement(element, f"{{{namespace}}}desc")
        desc_element.text = desc
    message.xml.append(element)


def _extract_hats(stanza: Any) -> tuple[tuple[str, str], ...]:
    """Extract XEP-0317 hats from a presence stanza (untrusted identifiers)."""
    try:
        root = getattr(stanza, "xml", None)
        if root is None:
            return ()
        hats_element = root.find(f"{{{_HATS_NS}}}hats")
        if hats_element is None:
            return ()
        result: list[tuple[str, str]] = []
        seen: set[str] = set()
        for element in hats_element.findall(f"{{{_HATS_NS}}}hat"):
            uri = " ".join(str(element.get("uri", "") or "").split())
            title = " ".join(str(element.get("title", "") or "").split())
            if not uri or len(uri) > _MAX_HAT_URI or _CONTROL_RE.search(uri):
                continue
            if len(title) > _MAX_HAT_TITLE or _CONTROL_RE.search(title):
                title = title[:_MAX_HAT_TITLE]
            if uri in seen:
                continue
            seen.add(uri)
            result.append((uri, title))
            if len(result) >= _MAX_HATS:
                break
        return tuple(result)
    except Exception:  # noqa: BLE001 - malformed presences must not break routing
        return ()


def _is_delayed_message(msg: Any) -> bool:
    """Whether a stanza carries XEP-0203/legacy delay (history/offline replay)."""
    xml = getattr(msg, "xml", None)
    if xml is None:
        return False
    return (
        xml.find("{urn:xmpp:delay}delay") is not None
        or xml.find("{jabber:x:delay}delay") is not None
    )


def _short_error(exc: Exception) -> str:
    message = " ".join(str(exc).split())
    if len(message) > 500:
        message = message[:500] + "…"
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _extract_oob(msg: Any) -> list[str]:
    """Return URLs from XEP-0066 OOB data (SPEC §25).

    Parses the ``jabber:x:oob`` element directly from the stanza XML so it works
    whether or not the xep_0066 plugin is loaded.
    """
    urls: list[str] = []
    for oob in msg.xml.findall(f"{{{_OOB_NS}}}x"):
        for url in oob.findall(f"{{{_OOB_NS}}}url"):
            if url.text and url.text.strip():
                urls.append(url.text.strip())
    # Some senders attach <url> directly under the OOB namespace without <x>.
    for url in msg.xml.findall(f"{{{_OOB_NS}}}url"):
        if url.text and url.text.strip():
            urls.append(url.text.strip())
    return urls


def _muc_item(stanza: Any) -> Any:
    """Find the ``muc#user/item`` element, whether on the stanza or its ``x``."""
    direct = stanza.xml.find(f"{{{_MUC_USER_NS}}}item")
    if direct is not None:
        return direct
    return stanza.xml.find(f"{{{_MUC_USER_NS}}}x/{{{_MUC_USER_NS}}}item")


def _presence_jid(stanza: Any) -> str | None:
    """Extract the real JID from a MUC presence's ``muc#user/item`` element."""
    item = _muc_item(stanza)
    if item is None:
        return None
    jid = item.get("jid")
    return str(jid) if jid else None


def _muc_nick(stanza: Any) -> str | None:
    """Return the MUC nickname from the item element or the sender resource."""
    item = _muc_item(stanza)
    nick = item.get("nick") if item is not None else None
    if nick:
        return str(nick)
    resource = str(stanza["from"].resource)
    return resource or None


def _is_mention(body: str, room: RoomConfig) -> bool:
    """Whether *body* addresses the bot.

    Matching is case-insensitive and word-boundary aware so a short nick like
    ``AI`` does not match inside ``said`` or ``email``. ``@nick`` always counts.
    """
    lowered = body.lower()
    candidates = [room.nick, *room.aliases]
    for candidate in candidates:
        nick = candidate.lower()
        if not nick:
            continue
        if f"@{nick}" in lowered:
            return True
        if re.search(rf"(?<![\w@]){re.escape(nick)}(?![\w])", lowered):
            return True
    return False


def _is_address(body: str, room: RoomConfig) -> bool:
    """Whether *body* starts with the bot nick/alias and ``:`` or ``,``.

    This is deliberately stricter than :func:`_is_mention`: ``@nick`` and a
    bare nick followed by whitespace are mentions, not addresses.
    """
    text = body.lstrip()
    lowered = text.lower()
    candidates = [room.nick, *room.aliases]
    for candidate in sorted({c for c in candidates if c}, key=len, reverse=True):
        nick = candidate.lower()
        if not lowered.startswith(nick):
            continue
        remainder = text[len(nick) :].lstrip()
        if remainder and remainder[0] in ":,":
            return True
    return False


def strip_mention(body: str, room: RoomConfig) -> str:
    """Remove a leading mention of the bot from a room message.

    Handles ``AI: text``, ``@AI text``, ``AI, text`` and the bare nick. Only a
    *leading* mention is stripped; mentions inside the sentence are kept. This
    lets ``AI: /persona list`` be recognised as the ``/persona`` command and
    keeps the bot's name out of the text sent to the model.
    """
    text = body.lstrip()
    lowered = text.lower()
    candidates: list[str] = []
    for candidate in (f"@{room.nick}", room.nick, *room.aliases, *(f"@{a}" for a in room.aliases)):
        c = candidate.lower()
        if c and c not in candidates:
            candidates.append(c)
    # Longest first so "ai-agent" wins over "ai".
    for candidate in sorted(candidates, key=len, reverse=True):
        if not lowered.startswith(candidate):
            continue
        remainder = text[len(candidate) :]
        if remainder and remainder[0] not in ":,;-—– \t":
            continue  # e.g. "air" must not be read as the nick "ai"
        stripped = remainder.lstrip(":,;-—– \t").strip()
        return stripped
    return body.strip()


def _parse_mam_time(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1] if isinstance(tag, str) else ""


def _first_descendant(element: Any, name: str) -> Any | None:
    for child in element.iter():
        if _local_name(str(child.tag)) == name:
            return child
    return None


def _direct_child(element: Any, name: str) -> Any | None:
    for child in list(element):
        if _local_name(str(child.tag)) == name:
            return child
    return None


def apply_mam_fulltext_form(mam_query: Any, fulltext: str) -> None:
    """Attach the XEP-0431 field to a MAM data form."""
    mam_query.set_custom_field(MAM_FULLTEXT_FIELD, fulltext)


def parse_mam_stanza(
    stanza: Any,
    *,
    own_jid: str = "",
    target_jid: str | None = None,
    room_nick: str = "",
) -> MAMMessage | None:
    """Convert one Slixmpp MAM result stanza into a safe transport record."""
    xml = getattr(stanza, "xml", None)
    if xml is None:
        return None
    result_el = xml if _local_name(str(xml.tag)) == "result" else _first_descendant(xml, "result")
    if result_el is None:
        return None
    archive_id = str(result_el.get("id", "") or "")
    forwarded = _first_descendant(result_el, "forwarded")
    if forwarded is None:
        return None
    inner = _first_descendant(forwarded, "message")
    if inner is None:
        return None
    body_el = _direct_child(inner, "body")
    body = "".join(body_el.itertext()).strip() if body_el is not None else ""
    if not body:
        return None
    from_jid = str(inner.get("from", "") or "")
    to_jid = str(inner.get("to", "") or "")
    message_id = str(inner.get("id", "") or "")
    message_type = str(inner.get("type", "chat") or "chat")
    stanza_id = ""
    for element in inner.iter():
        if _local_name(str(element.tag)) in {"stanza-id", "origin-id"}:
            candidate = str(element.get("id", "") or "")
            if candidate:
                stanza_id = candidate
                break
    delay = _first_descendant(forwarded, "delay")
    stamp = str(delay.get("stamp", "") or "") if delay is not None else ""
    timestamp = stamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    role = "user"
    if target_jid:
        sender_bare = str(JID(from_jid).bare).lower() if from_jid else ""
        if sender_bare == str(target_jid).lower():
            nick = str(JID(from_jid).resource or "") if from_jid else ""
            if room_nick and nick == room_nick:
                role = "assistant"
    elif own_jid and from_jid:
        if str(JID(from_jid).bare).lower() == own_jid.lower():
            role = "assistant"
    return MAMMessage(
        archive_id=archive_id,
        stanza_id=stanza_id,
        message_id=message_id,
        timestamp=timestamp,
        sender=from_jid,
        recipient=to_jid,
        role=role,
        body=body,
        message_type=message_type,
    )
