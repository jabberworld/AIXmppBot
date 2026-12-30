"""XEP-0313 MAM stanza parsing and transport fetching."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from types import SimpleNamespace
from typing import Any

from slixmpp.stanza import Message

from agent.xmpp.base import (
    MAM_FULLTEXT_FEATURE,
    MAM_FULLTEXT_FIELD,
    apply_mam_fulltext_form,
    parse_mam_stanza,
)
from agent.xmpp.client import C2STransport
from agent.xmpp.component import ComponentTransport
from tests.conftest import make_config


def _mam_message(
    *,
    archive_id: str = "arch-1",
    sender: str = "alice@example.com/res",
    recipient: str = "bot@example.com",
    body: str = "archived body",
    stamp: str = "2026-12-10T10:00:00Z",
    message_id: str = "msg-1",
    stanza_id: str = "sid-1",
    msg_type: str = "chat",
) -> Message:
    xml = (
        '<message xmlns="jabber:client">'
        f'<result xmlns="urn:xmpp:mam:2" id="{archive_id}">'
        '<forwarded xmlns="urn:xmpp:forward:0">'
        f'<delay xmlns="urn:xmpp:delay" stamp="{stamp}"/>'
        f'<message xmlns="jabber:client" from="{sender}" to="{recipient}" '
        f'type="{msg_type}" id="{message_id}">'
        f"<body>{body}</body>"
        f'<stanza-id xmlns="urn:xmpp:sid:0" id="{stanza_id}" by="server"/>'
        "</message></forwarded></result></message>"
    )
    return Message(xml=ET.fromstring(xml))


def test_parse_mam_stanza_dm_roles_and_metadata() -> None:
    parsed = parse_mam_stanza(_mam_message(), own_jid="bot@example.com")
    assert parsed is not None
    assert parsed.archive_id == "arch-1"
    assert parsed.stanza_id == "sid-1"
    assert parsed.message_id == "msg-1"
    assert parsed.timestamp == "2026-12-10T10:00:00Z"
    assert parsed.sender == "alice@example.com/res"
    assert parsed.body == "archived body"
    assert parsed.role == "user"
    own = parse_mam_stanza(
        _mam_message(sender="bot@example.com/res", body="my reply"),
        own_jid="bot@example.com",
    )
    assert own is not None and own.role == "assistant"


def test_parse_mam_stanza_muc_roles_and_empty_body() -> None:
    room = "room@conference.example.com"
    parsed = parse_mam_stanza(
        _mam_message(
            sender=f"{room}/Alice",
            recipient="bot@example.com",
            body="hi room",
            msg_type="groupchat",
        ),
        target_jid=room,
        room_nick="Agent",
    )
    assert parsed is not None and parsed.role == "user"
    bot_message = parse_mam_stanza(
        _mam_message(sender=f"{room}/Agent", body="bot reply", msg_type="groupchat"),
        target_jid=room,
        room_nick="Agent",
    )
    assert bot_message is not None and bot_message.role == "assistant"
    assert parse_mam_stanza(_mam_message(body=""), own_jid="bot@example.com") is None


class _FakeMAMPlugin:
    def __init__(self, messages: list[Message]) -> None:
        self.messages = messages
        self.calls: list[dict[str, Any]] = []

    async def iterate(self, **kwargs: Any):
        self.calls.append(kwargs)
        for message in self.messages:
            yield message


async def test_transport_fetch_mam_paginates_and_enforces_cap() -> None:
    config = make_config()
    config.mam.enabled = True
    transport = C2STransport(config)
    plugin = _FakeMAMPlugin(
        [
            _mam_message(archive_id="a1", message_id="m1", body="one"),
            _mam_message(archive_id="a2", message_id="m2", body="two"),
            _mam_message(archive_id="a3", message_id="m3", body="three"),
        ]
    )
    transport.xmpp = SimpleNamespace(
        plugin={"xep_0313": plugin},
        boundjid=SimpleNamespace(bare="bot@example.com"),
    )  # type: ignore[assignment]
    transport._connected.set()
    result = await transport.fetch_mam(
        target_jid=None,
        with_jid="alice@example.com",
        start="2026-12-01T00:00:00Z",
        end=None,
        page_size=2,
        max_messages=2,
        timeout=5,
    )
    assert result.supported and result.has_more and not result.complete
    assert [item.body for item in result.messages] == ["one", "two"]
    assert plugin.calls[0]["with_jid"].bare == "alice@example.com"
    assert plugin.calls[0]["rsm"] == {"max": 2}


async def test_transport_fetch_mam_component_personal_unsupported() -> None:
    config = make_config()
    config.xmpp.mode = "component"
    config.xmpp.component_jid = "agent.example.com"
    config.xmpp.secret = "shh"
    config.mam.enabled = True
    transport = ComponentTransport(config)
    transport.xmpp = SimpleNamespace(plugin={}, boundjid=SimpleNamespace(bare="agent.example.com"))  # type: ignore[assignment]
    transport._connected.set()
    result = await transport.fetch_mam(
        target_jid=None,
        with_jid="alice@example.com",
        start="2026-12-01T00:00:00Z",
        end=None,
        page_size=10,
        max_messages=10,
        timeout=5,
    )
    assert not result.supported
    assert "component" in result.error


def test_xep0431_field_and_capability_discovery() -> None:
    captured: list[tuple[str, str]] = []

    class FakeMam:
        def set_custom_field(self, field: str, value: str) -> None:
            captured.append((field, value))

    apply_mam_fulltext_form(FakeMam(), "search words")
    assert MAM_FULLTEXT_FEATURE == "urn:xmpp:fulltext:0"
    assert MAM_FULLTEXT_FIELD == "{urn:xmpp:fulltext:0}fulltext"
    assert captured == [(MAM_FULLTEXT_FIELD, "search words")]


async def test_transport_supports_mam_fulltext_discovery() -> None:
    class Info:
        def __init__(self, features: set[str]) -> None:
            self.disco_info = type("Disco", (), {"get_features": lambda _self: set(features)})()

        def __getitem__(self, key: str):
            if key == "disco_info":
                return self.disco_info
            raise KeyError(key)

    class Disco:
        def __init__(self, features: set[str]) -> None:
            self.features = features
            self.calls = 0
            self.jids: list[str] = []

        async def get_info(self, jid):
            self.calls += 1
            self.jids.append(str(jid))
            return Info(self.features)

    config = make_config()
    config.mam.enabled = True
    transport = C2STransport(config)
    disco = Disco({MAM_FULLTEXT_FEATURE})
    transport.xmpp = SimpleNamespace(
        plugin={"xep_0030": disco},
        boundjid=SimpleNamespace(bare="bot@example.com", domain="example.com"),
    )  # type: ignore[assignment]
    transport._connected.set()
    assert await transport.supports_mam_fulltext(None) is True
    assert await transport.supports_mam_fulltext(None) is True
    assert disco.calls == 1
    no_fts = C2STransport(config)
    disco2 = Disco(set())
    no_fts.xmpp = SimpleNamespace(
        plugin={"xep_0030": disco2},
        boundjid=SimpleNamespace(bare="bot@example.com", domain="example.com"),
    )  # type: ignore[assignment]
    no_fts._connected.set()
    assert await no_fts.supports_mam_fulltext("room@conference.example.com") is False
