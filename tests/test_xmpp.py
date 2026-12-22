"""Transport-layer parsing of XMPP stanzas (Slixmpp integration)."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from slixmpp.stanza import Message

from agent.config.models import RoomConfig
from agent.errors import SecurityError
from agent.xmpp.base import (
    BaseTransport,
    _is_address,
    _is_mention,
    _muc_nick,
    _presence_jid,
    strip_mention,
)
from agent.xmpp.client import C2STransport
from agent.xmpp.component import ComponentTransport
from agent.xmpp.events import MessageEvent, MUCMessageEvent, MUCPrivateMessageEvent
from tests.conftest import make_config


def _chat_message(sender: str, body: str) -> Message:
    msg = Message()
    msg["from"] = sender
    msg["type"] = "chat"
    msg["body"] = body
    msg["id"] = "msg-1"
    return msg


async def test_dm_message_decoded() -> None:
    transport = C2STransport(make_config())
    seen: list[MessageEvent] = []
    transport.on_message = lambda event: _capture(seen, event)

    await transport._on_message(_chat_message("alice@example.com/res", "hi there"))

    assert len(seen) == 1
    assert seen[0].sender_jid == "alice@example.com"
    assert seen[0].text == "hi there"
    assert seen[0].message_id == "msg-1"


async def test_empty_body_ignored() -> None:
    transport = C2STransport(make_config())
    seen: list[MessageEvent] = []
    transport.on_message = lambda event: _capture(seen, event)
    await transport._on_message(_chat_message("alice@example.com", ""))
    assert seen == []


async def test_non_chat_type_ignored() -> None:
    transport = C2STransport(make_config())
    seen: list[MessageEvent] = []
    transport.on_message = lambda event: _capture(seen, event)
    msg = _chat_message("alice@example.com", "hi")
    msg["type"] = "groupchat"
    await transport._on_message(msg)
    assert seen == []


async def _capture(store: list, event) -> None:  # type: ignore[type-arg]
    store.append(event)


def test_mention_detection() -> None:
    room = RoomConfig(
        jid="room@conference.example.com",
        nick="AI-Agent",
        aliases=["agent", "bot"],
    )
    assert _is_mention("hey @ai-agent can you help", room)
    assert _is_mention("AI-Agent, what do you think?", room)
    assert _is_mention("agent: summarize this", room)  # alias
    assert not _is_mention("just chatting among ourselves", room)


def test_mention_is_word_bounded() -> None:
    room = RoomConfig(jid="room@conference.example.com", nick="AI")
    # "AI" as a substring must not trigger a mention.
    assert not _is_mention("said the email contained details", room)
    assert not _is_mention("waiting patiently", room)
    assert _is_mention("AI: help me", room)
    assert _is_mention("@ai help me", room)
    assert _is_mention("please ai help", room)


async def test_occupant_id_discovery_handles_iq_shape() -> None:
    class Info:
        def __init__(self, features):
            self.disco_info = type("Disco", (), {"get_features": lambda _self: set(features)})()

        def __getitem__(self, key):
            if key == "disco_info":
                return self.disco_info
            raise KeyError(key)

    class Disco:
        def __init__(self):
            self.calls = 0

        async def get_info(self, _jid):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient")
            return Info({"urn:xmpp:occupant-id:0"})

    disco = Disco()
    transport = C2STransport(make_config())
    transport.xmpp = type("XMPP", (), {"plugin": {"xep_0030": disco}})()
    room = "room@conference.example.com"
    assert not await transport._supports_occupant_id(room)  # noqa: SLF001
    assert await transport._supports_occupant_id(room)  # noqa: SLF001
    assert await transport._supports_occupant_id(room)  # noqa: SLF001
    assert disco.calls == 2  # negative result was not cached


def test_occupant_id_is_ignored_without_discovery() -> None:
    class Stanza:
        def __getitem__(self, key):
            if key == "occupant-id":
                return {"id": "opaque"}
            raise KeyError(key)

    assert BaseTransport._occupant_id(Stanza(), False) == ""
    assert BaseTransport._occupant_id(Stanza(), True) == "opaque"


def test_address_detection() -> None:
    room = RoomConfig(
        jid="room@conference.example.com",
        nick="AI-Agent",
        aliases=["agent", "bot"],
    )
    assert _is_address("AI-Agent, help", room)
    assert _is_address("AI-Agent: help", room)
    assert _is_address("  agent : help", room)
    assert _is_address("BOT, help", room)
    assert not _is_address("@AI-Agent help", room)
    assert not _is_address("AI-Agent help", room)
    assert not _is_address("please agent: help", room)
    assert not _is_address("AI-AgentX, help", room)
    assert not _is_address("AI-Agent; help", room)


def test_strip_mention_variants() -> None:
    room = RoomConfig(jid="room@conference.example.com", nick="AI", aliases=["bot"])
    assert strip_mention("AI: /persona list", room) == "/persona list"
    assert strip_mention("@AI help me", room) == "help me"
    assert strip_mention("AI, hello", room) == "hello"
    assert strip_mention("bot привет", room) == "привет"
    assert strip_mention("просто сообщение", room) == "просто сообщение"
    # Not a mention: the nick inside a word is preserved.
    assert strip_mention("said email", room) == "said email"
    # Only a leading mention is stripped.
    assert strip_mention("помоги мне, AI", room) == "помоги мне, AI"


def test_presence_jid_extraction() -> None:
    pres = _make_presence()
    assert _presence_jid(pres) is None
    assert _muc_nick(pres) == "alice"

    jid_pres = _make_presence(item_jid="alice@example.com")
    assert _presence_jid(jid_pres) == "alice@example.com"


async def test_component_transport_builds() -> None:
    config = make_config()
    config.xmpp.mode = "component"
    config.xmpp.component_jid = "agent.example.com"
    config.xmpp.secret = "shh"
    config.xmpp.host = "127.0.0.1"
    config.xmpp.port = 5347
    transport = ComponentTransport(config)
    xmpp = transport._build_stream()
    assert xmpp.boundjid.bare == "agent.example.com"
    assert xmpp.server_host == "127.0.0.1"
    assert xmpp.server_port == 5347


async def test_c2s_transport_builds() -> None:
    config = make_config()
    transport = C2STransport(config)
    xmpp = transport._build_stream()
    assert xmpp.boundjid.bare == "agent@example.com"
    assert xmpp.requested_jid.resource == "ai-agent"
    assert xmpp.enable_starttls is True


async def test_c2s_resource_can_be_overridden_by_full_jid() -> None:
    config = make_config()
    config.xmpp.jid = "agent@example.com/custom-resource"
    config.xmpp.resource = "ignored-resource"
    transport = C2STransport(config)
    xmpp = transport._build_stream()
    assert xmpp.requested_jid.full == "agent@example.com/custom-resource"


async def test_c2s_empty_resource_lets_server_generate() -> None:
    config = make_config()
    config.xmpp.resource = ""
    transport = C2STransport(config)
    xmpp = transport._build_stream()
    assert xmpp.requested_jid.resource == ""


def _make_presence(item_jid: str | None = None):
    from slixmpp.stanza import Presence

    item = f' jid="{item_jid}"' if item_jid else ""
    xml = (
        '<presence from="room@conference.example.com/alice" '
        'to="agent@example.com">'
        '<x xmlns="http://jabber.org/protocol/muc#user">'
        f'<item{item} affiliation="member" role="participant"/>'
        "</x></presence>"
    )
    return Presence(xml=ET.fromstring(xml))


async def test_muc_private_message_decoded() -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    transport = C2STransport(config)
    seen: list[MUCPrivateMessageEvent] = []
    direct: list[MessageEvent] = []

    async def on_pm(room: RoomConfig, event: MUCPrivateMessageEvent) -> None:
        seen.append(event)

    transport.on_muc_private_message = on_pm
    transport.on_message = lambda event: _capture(direct, event)

    msg = Message()
    msg["from"] = "room@conference.example.com/Alice"
    msg["type"] = "chat"
    msg["body"] = "private hello"
    msg["id"] = "pm-1"
    await transport._on_message(msg)

    assert direct == []
    assert len(seen) == 1
    assert seen[0].room_jid == "room@conference.example.com"
    assert seen[0].sender_jid == "room@conference.example.com/Alice"
    assert seen[0].nick == "Alice"
    assert seen[0].real_jid == ""
    assert seen[0].anonymous is True
    assert seen[0].text == "private hello"


async def test_groupchat_message_decoded() -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    transport = C2STransport(config)
    seen: list[tuple[RoomConfig, MUCMessageEvent]] = []

    async def on_muc(room: RoomConfig, event: MUCMessageEvent) -> None:
        seen.append((room, event))

    transport.on_muc_message = on_muc

    msg = Message()
    msg["from"] = "room@conference.example.com/Alice"
    msg["type"] = "groupchat"
    msg["body"] = "@AI-Agent help"
    msg["mucnick"] = "Alice"
    msg["id"] = "gc-1"
    await transport._on_groupchat_message(msg)

    assert len(seen) == 1
    room, event = seen[0]
    assert room.jid == "room@conference.example.com"
    assert event.nick == "Alice"
    assert event.mentioned
    assert not event.addressed
    # The leading mention is stripped before the text reaches the runtime.
    assert event.text == "help"
    # No muc#user/item -> real JID unknown -> anonymous placeholder + flag.
    assert event.anonymous is True
    assert event.sender_jid == "room@conference.example.com/Alice"


async def test_groupchat_address_decoded() -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    transport = C2STransport(config)
    seen: list[MUCMessageEvent] = []

    async def on_muc(room: RoomConfig, event: MUCMessageEvent) -> None:
        seen.append(event)

    transport.on_muc_message = on_muc
    msg = Message()
    msg["from"] = "room@conference.example.com/Alice"
    msg["type"] = "groupchat"
    msg["body"] = "AI-Agent, help"
    msg["mucnick"] = "Alice"
    msg["id"] = "gc-2"
    await transport._on_groupchat_message(msg)

    assert len(seen) == 1
    assert seen[0].addressed
    assert seen[0].mentioned
    assert seen[0].text == "help"


async def test_groupchat_real_jid_detected() -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    transport = C2STransport(config)
    seen: list[MUCMessageEvent] = []

    async def on_muc(room: RoomConfig, event: MUCMessageEvent) -> None:
        seen.append(event)

    transport.on_muc_message = on_muc
    xml = (
        '<message xmlns="jabber:client" '
        'from="room@conference.example.com/Alice" type="groupchat" id="gc-2">'
        "<body>@AI-Agent hi</body>"
        '<x xmlns="http://jabber.org/protocol/muc#user">'
        '<item jid="alice@example.com" affiliation="member" role="participant"/>'
        "</x></message>"
    )
    await transport._on_groupchat_message(Message(xml=ET.fromstring(xml)))

    assert len(seen) == 1
    assert seen[0].anonymous is False
    assert seen[0].sender_jid == "alice@example.com"


async def test_groupchat_ignores_own_messages() -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    transport = C2STransport(config)
    seen: list[MUCMessageEvent] = []

    async def on_muc(room: RoomConfig, event: MUCMessageEvent) -> None:
        seen.append(event)

    transport.on_muc_message = on_muc
    msg = Message()
    msg["from"] = "room@conference.example.com/AI-Agent"
    msg["type"] = "groupchat"
    msg["body"] = "I am the bot"
    msg["mucnick"] = "AI-Agent"
    await transport._on_groupchat_message(msg)

    # The bot must never treat its own room message as input (loop prevention).
    assert seen == []


# -- roster subscription -----------------------------------------------------


def _subscription_presence(sender: str) -> object:
    from slixmpp.stanza import Presence

    pres = Presence()
    pres["from"] = sender
    pres["to"] = "agent@example.com"
    pres["type"] = "subscribe"
    return pres


def test_subscription_approved_for_allowed() -> None:
    transport = C2STransport(make_config())
    transport.subscription_decider = lambda jid: jid == "alice@example.com"
    # Minimal fake roster item capturing authorize/unauthorize.
    approved: list[bool] = []

    class Item:
        def authorize(self) -> None:
            approved.append(True)

        def unauthorize(self) -> None:
            approved.append(False)

    class Roster:
        def __getitem__(self, key):  # noqa: ANN001
            return Item()

    class Xmpp:
        roster = {"agent@example.com": Roster()}

    transport.xmpp = Xmpp()  # type: ignore[assignment]
    transport._on_subscription_request(_subscription_presence("alice@example.com"))
    assert approved == [True]


def test_subscription_rejected_for_unknown() -> None:
    transport = C2STransport(make_config())
    transport.subscription_decider = lambda jid: jid == "alice@example.com"
    approved: list[bool] = []

    class Item:
        def authorize(self) -> None:
            approved.append(True)

        def unauthorize(self) -> None:
            approved.append(False)

    class Roster:
        def __getitem__(self, key):  # noqa: ANN001
            return Item()

    class Xmpp:
        roster = {"agent@example.com": Roster()}

    transport.xmpp = Xmpp()  # type: ignore[assignment]
    transport._on_subscription_request(_subscription_presence("stranger@unknown.test"))
    assert approved == [False]


def test_subscription_no_decider_does_nothing() -> None:
    transport = C2STransport(make_config())
    transport.subscription_decider = None
    # Must not raise even with no roster configured.
    transport.xmpp = None
    transport._on_subscription_request(_subscription_presence("alice@example.com"))


# -- MUC join error handling --------------------------------------------------


class _FakeMucPlugin:
    def __init__(self, *, fail: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.calls: list[dict[str, object]] = []

    async def join_muc_wait(self, room, nick, **kwargs):  # noqa: ANN001
        self.calls.append({"room": str(room), "nick": nick, **kwargs})
        if str(room) in self.fail:
            raise RuntimeError("remote-server-not-found")


class _FakeXmpp:
    def __init__(self, *, plugin: _FakeMucPlugin, jid: str = "agent@example.com") -> None:
        from slixmpp.xmlstream import JID

        self.plugin = {"xep_0045": plugin}
        self.boundjid = JID(jid)


async def test_join_configured_rooms_continues_after_failure(caplog) -> None:
    config = make_config()
    config.rooms = [
        RoomConfig(jid="bad@conference.example.com", nick="Bot"),
        RoomConfig(jid="good@conference.example.com", nick="Bot"),
    ]
    transport = C2STransport(config)
    plugin = _FakeMucPlugin(fail={"bad@conference.example.com"})
    transport.xmpp = _FakeXmpp(plugin=plugin)  # type: ignore[assignment]

    with caplog.at_level("WARNING"):
        await transport.join_configured_rooms()

    assert {call["room"] for call in plugin.calls} == {
        "bad@conference.example.com",
        "good@conference.example.com",
    }
    assert "Failed to join MUC bad@conference.example.com" in caplog.text


async def test_join_muc_uses_timeout_and_component_pfrom() -> None:
    config = make_config()
    config.xmpp.mode = "component"
    config.xmpp.component_jid = "agent.example.com"
    config.xmpp.connection_timeout = 12
    transport = ComponentTransport(config)
    plugin = _FakeMucPlugin()
    transport.xmpp = _FakeXmpp(plugin=plugin, jid="agent.example.com")  # type: ignore[assignment]

    await transport.join_muc("room@conference.example.com", "Bot")

    assert plugin.calls[0]["timeout"] == 12
    assert plugin.calls[0]["maxchars"] == 0
    assert plugin.calls[0]["presence_options"] == {"pfrom": "agent.example.com"}


async def test_join_muc_c2s_has_no_pfrom() -> None:
    config = make_config()
    config.xmpp.connection_timeout = 9
    transport = C2STransport(config)
    plugin = _FakeMucPlugin()
    transport.xmpp = _FakeXmpp(plugin=plugin)  # type: ignore[assignment]

    await transport.join_muc("room@conference.example.com", "Bot")

    assert plugin.calls[0]["timeout"] == 9
    assert plugin.calls[0]["maxchars"] == 0
    assert plugin.calls[0]["presence_options"] is None


async def test_delayed_dm_is_ignored() -> None:
    transport = C2STransport(make_config())
    seen: list[MessageEvent] = []
    transport.on_message = lambda event: _capture(seen, event)
    xml = (
        '<message xmlns="jabber:client" from="alice@example.com" type="chat">'
        "<body>old message</body>"
        '<delay xmlns="urn:xmpp:delay" from="example.com" stamp="2026-01-01T00:00:00Z"/>'
        "</message>"
    )
    await transport._on_message(Message(xml=ET.fromstring(xml)))
    assert seen == []


async def test_delayed_muc_message_is_ignored() -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    transport = C2STransport(config)
    seen: list[MUCMessageEvent] = []

    async def on_muc(room: RoomConfig, event: MUCMessageEvent) -> None:
        seen.append(event)

    transport.on_muc_message = on_muc
    xml = (
        '<message xmlns="jabber:client" from="room@conference.example.com/Alice" '
        'type="groupchat">'
        "<body>@AI-Agent old message</body>"
        '<delay xmlns="urn:xmpp:delay" from="room@conference.example.com" '
        'stamp="2026-01-01T00:00:00Z"/>'
        "</message>"
    )
    await transport._on_groupchat_message(Message(xml=ET.fromstring(xml)))
    assert seen == []


async def test_muc_message_during_join_is_ignored() -> None:
    config = make_config()
    config.rooms = [RoomConfig(jid="room@conference.example.com", nick="AI-Agent")]
    transport = C2STransport(config)
    seen: list[MUCMessageEvent] = []

    async def on_muc(room: RoomConfig, event: MUCMessageEvent) -> None:
        seen.append(event)

    transport.on_muc_message = on_muc
    transport._joining_rooms.add("room@conference.example.com")  # noqa: SLF001
    msg = Message()
    msg["from"] = "room@conference.example.com/Alice"
    msg["type"] = "groupchat"
    msg["body"] = "@AI-Agent during join"
    msg["mucnick"] = "Alice"
    await transport._on_groupchat_message(msg)
    assert seen == []


def test_subscription_ignore_decision_does_nothing() -> None:
    transport = C2STransport(make_config())
    transport.subscription_decider = lambda jid: None
    transport.xmpp = None
    transport._on_subscription_request(_subscription_presence("alice@example.com"))


def test_subscription_requests_reciprocal_presence_once() -> None:
    config = make_config()
    config.security = config.security.model_copy(update={"request_presence_subscription": True})
    transport = C2STransport(config)
    transport.subscription_decider = lambda jid: jid == "alice@example.com"

    class Item:
        def __init__(self, *, to: bool = False, pending_out: bool = False) -> None:
            self.state = {"to": to, "pending_out": pending_out}
            self.authorized = 0
            self.subscribed = 0

        def __getitem__(self, key: str) -> bool:
            return bool(self.state[key])

        def authorize(self) -> None:
            self.authorized += 1

        def unauthorize(self) -> None:
            raise AssertionError("must not reject an allowed JID")

        def subscribe(self) -> None:
            self.subscribed += 1

    item = Item()

    class Roster:
        def __getitem__(self, key):  # noqa: ANN001
            return item

    class Xmpp:
        roster = {"agent@example.com": Roster()}

    transport.xmpp = Xmpp()  # type: ignore[assignment]
    transport._on_subscription_request(_subscription_presence("alice@example.com"))
    assert item.authorized == 1
    assert item.subscribed == 1

    # Already subscribed/pending: no duplicate reciprocal request.
    item.state["to"] = True
    transport._on_subscription_request(_subscription_presence("alice@example.com"))
    assert item.subscribed == 1


async def test_reconnect_backoff_and_success(monkeypatch) -> None:
    import asyncio

    config = make_config()
    config.xmpp.reconnect_base_seconds = 0.01
    config.xmpp.reconnect_max_seconds = 0.02
    config.xmpp.connection_timeout = 0.05
    config.xmpp.keepalive_interval = 0.0
    transport = C2STransport(config)
    transport.xmpp = object()
    attempts: list[object] = []

    def fake_connect(xmpp) -> None:
        attempts.append(xmpp)
        transport._connected.set()

    monkeypatch.setattr(transport, "_connect_stream", fake_connect)
    transport._ever_connected = True
    transport._on_disconnected(RuntimeError("reset"))
    task = transport._reconnect_task
    assert task is not None
    await asyncio.wait_for(task, timeout=0.5)
    assert len(attempts) == 1
    assert transport.is_connected()
    assert transport._reconnect_task is None
    assert transport._reconnect_delay(1) == 0.01
    assert transport._reconnect_delay(2) == 0.02
    assert transport._reconnect_delay(10) == 0.02


async def test_reconnect_disabled_and_intentional_disconnect(monkeypatch) -> None:
    import asyncio

    config = make_config()
    config.xmpp.keepalive_interval = 0.0
    transport = C2STransport(config)
    transport._ever_connected = True
    config.xmpp.reconnect = False
    transport._on_disconnected(RuntimeError("reset"))
    assert transport._reconnect_task is None

    config.xmpp.reconnect = True
    transport._ever_connected = True
    transport.xmpp = type("FakeXMPP", (), {"disconnect": lambda self: None})()
    transport._on_disconnected(RuntimeError("reset"))
    task = transport._reconnect_task
    assert task is not None
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await transport.disconnect()
    assert transport._closing is True
    assert transport._reconnect_task is None


async def test_keepalive_timeout_triggers_reconnect(monkeypatch) -> None:
    import asyncio

    config = make_config()
    config.xmpp.keepalive_interval = 0.01
    config.xmpp.keepalive_timeout = 0.01
    config.xmpp.reconnect_base_seconds = 0.05
    config.xmpp.reconnect_max_seconds = 0.05
    config.xmpp.connection_timeout = 0.05
    transport = C2STransport(config)

    class Ping:
        async def ping(self, *, timeout: float) -> float:
            raise TimeoutError("ping timeout")

    class FakeXMPP:
        plugin = {"xep_0199": Ping()}
        transport = object()

        def __init__(self) -> None:
            self.aborted = False

        def abort(self) -> None:
            self.aborted = True

    fake = FakeXMPP()
    transport.xmpp = fake
    transport._ever_connected = True
    transport._connected.set()
    transport._start_keepalive()
    await asyncio.sleep(0.04)
    assert fake.aborted is True
    assert transport._reconnect_task is not None
    transport._reconnect_task.cancel()
    try:
        await transport._reconnect_task
    except asyncio.CancelledError:
        pass


async def test_c2s_plaintext_toggle_enables_plain_transport() -> None:
    config = make_config()
    config.security.require_tls = False
    config.xmpp.starttls = False
    xmpp = C2STransport(config)._build_stream()
    assert xmpp.enable_starttls is False
    assert xmpp.enable_plaintext is True


async def test_c2s_rejects_unencrypted_session_when_tls_required(monkeypatch) -> None:
    config = make_config()
    config.security.require_tls = True
    config.xmpp.keepalive_interval = 0.0
    transport = C2STransport(config)

    class PlainTransport:
        def get_extra_info(self, name: str, default=None):
            return None

    class FakeXMPP:
        transport = PlainTransport()

        def __init__(self) -> None:
            self.aborted = False

        def abort(self) -> None:
            self.aborted = True

    fake = FakeXMPP()
    transport.xmpp = fake
    await transport._on_session_start()
    assert not transport.is_connected()
    assert fake.aborted is True
    assert isinstance(transport._connect_error, SecurityError)


async def test_c2s_accepts_encrypted_session_when_tls_required() -> None:
    config = make_config()
    config.security.require_tls = True
    config.xmpp.keepalive_interval = 0.0
    transport = C2STransport(config)

    class SslTransport:
        def get_extra_info(self, name: str, default=None):
            return object() if name == "ssl_object" else default

    class FakeXMPP:
        transport = SslTransport()

        def __init__(self) -> None:
            self.plugin = {"xep_0030": type("Disco", (), {"add_feature": lambda *_: None})()}

    async def noop() -> None:
        return None

    transport.xmpp = FakeXMPP()
    transport._after_connected = noop  # type: ignore[method-assign]
    await transport._on_session_start()
    assert transport.is_connected()


async def test_connect_surfaces_tls_rejection(monkeypatch) -> None:
    import asyncio

    config = make_config()
    config.security.require_tls = True
    config.xmpp.keepalive_interval = 0.0
    config.xmpp.connection_timeout = 0.2
    transport = C2STransport(config)

    class PlainTransport:
        def get_extra_info(self, name: str, default=None):
            return None

    class FakeXMPP:
        transport = PlainTransport()

        def abort(self) -> None:
            pass

    fake = FakeXMPP()

    def fake_connect_stream(xmpp) -> None:
        asyncio.create_task(transport._on_session_start())

    monkeypatch.setattr(transport, "_build_stream", lambda: fake)
    monkeypatch.setattr(transport, "_register_plugins", lambda xmpp: None)
    monkeypatch.setattr(transport, "_register_handlers", lambda xmpp: None)
    monkeypatch.setattr(transport, "_connect_stream", fake_connect_stream)
    try:
        await transport.connect()
        raise AssertionError("expected SecurityError")
    except SecurityError:
        pass


async def test_transport_captures_last_raw_without_raw_command() -> None:
    from slixmpp.stanza import Message

    transport = C2STransport(make_config())
    await transport._on_message(_chat_message("alice@example.com/res", "hello raw"))
    raw = transport.last_raw(jid="alice@example.com")
    assert raw is not None and "hello raw" in raw and "message" in raw
    await transport._on_message(_chat_message("alice@example.com/res", "/raw"))
    unchanged = transport.last_raw(jid="alice@example.com")
    assert unchanged == raw

    huge = Message()
    huge["from"] = "alice@example.com/res"
    huge["type"] = "chat"
    huge["body"] = "x" * 10000
    await transport._on_message(huge)
    capped = transport.last_raw(jid="alice@example.com")
    assert capped is not None and "[truncated]" in capped
    assert len(capped) <= 4020


async def test_transport_captures_raw_for_muc_and_pm() -> None:
    from slixmpp.stanza import Message

    config = make_config()
    room = RoomConfig(jid="room@conference.example.com", nick="Agent")
    config.rooms = [room]
    transport = C2STransport(config)
    group = Message()
    group["from"] = f"{room.jid}/Alice"
    group["type"] = "groupchat"
    group["body"] = "public message"
    group["mucnick"] = "Alice"
    await transport._on_groupchat_message(group)
    room_raw = transport.last_raw(room_jid=room.jid)
    assert room_raw is not None and "public message" in room_raw

    private = Message()
    private["from"] = f"{room.jid}/Alice"
    private["type"] = "chat"
    private["body"] = "private message"
    await transport._on_message(private)
    assert "private message" in (transport.last_raw(room_jid=room.jid, pm_nick="Alice") or "")
    # DM snapshot and room snapshot are separate scopes.
    assert transport.last_raw(jid="alice@example.com") is None
