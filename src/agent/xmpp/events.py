"""Transport event dataclasses.

The runtime consumes these; they contain no Slixmpp types so the core stays
transport-independent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from agent.mam.models import MAMResult


@dataclass(frozen=True)
class MessageEvent:
    """A direct (1:1) chat message."""

    sender_jid: str
    text: str
    message_id: str | None = None
    attachments: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class MUCMessageEvent:
    """A group-chat message."""

    room_jid: str
    sender_jid: str
    nick: str
    text: str
    mentioned: bool = False
    #: True when the message starts with the bot's nick/alias followed by
    #: ``:`` or ``,`` (the strict ``address`` activation mode).
    addressed: bool = False
    message_id: str | None = None
    attachments: list[str] = field(default_factory=list)
    #: True when the sender's real JID is hidden by the room (semi/anonymous),
    #: so ``sender_jid`` is a synthetic ``room@conference/nick`` placeholder.
    anonymous: bool = False
    #: The sender's MUC affiliation: ``owner``, ``admin``, ``member`` or
    #: ``none``. Visible even in anonymous rooms, so it is the basis for
    #: owner-only actions.
    affiliation: str = ""
    #: XEP-0421 pseudonymous occupant id, when the room supports it.
    occupant_id: str = ""

    @property
    def scope_jid(self) -> str:
        return self.room_jid


@dataclass(frozen=True)
class MUCPrivateMessageEvent:
    """A private message sent to the bot through a MUC occupant."""

    room_jid: str
    sender_jid: str
    nick: str
    text: str
    message_id: str | None = None
    attachments: list[str] = field(default_factory=list)
    real_jid: str = ""
    anonymous: bool = False
    affiliation: str = ""
    occupant_id: str = ""


@dataclass(frozen=True)
class PresenceEvent:
    """A tracked presence update (SPEC §6)."""

    jid: str
    available: bool
    status: str = ""
    show: str = ""
    #: Room JID when this presence came from a MUC occupant.
    room_jid: str | None = None
    #: MUC nickname and whether the real JID is hidden.
    nick: str = ""
    anonymous: bool = False
    affiliation: str = ""
    #: True while the bot is processing its initial occupant sync after joining.
    initial: bool = False
    occupant_id: str = ""
    #: XEP-0317 hats as (uri, title) pairs from the room presence.
    hats: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class MUCInviteEvent:
    """An invitation to join a MUC room."""

    room_jid: str
    inviter_jid: str
    reason: str = ""


@dataclass(frozen=True)
class MUCSubjectEvent:
    """A room subject change (or the subject announced on join)."""

    room_jid: str
    sender_jid: str
    subject: str


@dataclass(frozen=True)
class PubSubEvent:
    """A PubSub or PEP publish notification."""

    node: str
    sender_jid: str
    payload: str


class XMPPTransport(Protocol):
    """Interface implemented by both C2S and component transports."""

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def send_message(
        self,
        to_jid: str,
        body: str,
        *,
        message_type: str = "chat",
        composing: bool = False,
        oob_url: str = "",
        oob_desc: str = "",
    ) -> None: ...

    async def send_chat_state(self, to_jid: str, state: str) -> None: ...

    async def send_presence(
        self, *, show: str = "", status: str = "", to_jid: str | None = None
    ) -> None: ...

    async def join_muc(self, room_jid: str, nick: str, *, password: str = "") -> None: ...

    async def leave_muc(self, room_jid: str, nick: str, *, status: str = "") -> None: ...

    async def send_muc_message(
        self, room_jid: str, body: str, *, oob_url: str = "", oob_desc: str = ""
    ) -> None: ...

    async def send_muc_private_message(
        self,
        room_jid: str,
        nick: str,
        body: str,
        *,
        oob_url: str = "",
        oob_desc: str = "",
    ) -> None: ...

    async def set_muc_subject(self, room_jid: str, subject: str) -> None: ...

    async def invite_to_muc(self, room_jid: str, jid: str, reason: str = "") -> None: ...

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
    ) -> MAMResult: ...

    async def supports_mam_fulltext(self, target_jid: str | None) -> bool: ...
