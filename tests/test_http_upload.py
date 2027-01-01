"""HTTP Upload (XEP-0363) service, tool, slot discovery and OOB delivery."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from types import SimpleNamespace
from typing import Any

import pytest

from agent.errors import AgentError, SecurityError
from agent.net.fetch import FetchResult
from agent.net.upload import UploadError, UploadService, UploadSlot
from agent.security.capabilities import CapabilitySet
from agent.security.credentials import Redactor
from agent.skills.base import SkillContext
from agent.skills.http_upload import HttpUploadSkill
from agent.xmpp.client import C2STransport
from tests.conftest import make_config

PUT_URL = "https://93.184.216.34/put"
GET_URL = "https://93.184.216.34/get"


class FakeSlotRequester:
    def __init__(self, slot: UploadSlot | None = None, error: Exception | None = None) -> None:
        self.slot = slot or UploadSlot(
            put_url=PUT_URL,
            get_url=GET_URL,
            headers={"X-Upload-Token": "slot-token", "Content-Type": "text/plain"},
        )
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def request_upload_slot(
        self, *, filename: str, size: int, content_type: str
    ) -> UploadSlot:
        self.calls.append({"filename": filename, "size": size, "content_type": content_type})
        if self.error is not None:
            raise self.error
        return self.slot


class FakeFetcher:
    def __init__(
        self,
        status: int = 201,
        error: Exception | None = None,
        *,
        allow_private: bool = False,
    ) -> None:
        self.status = status
        self.error = error
        self.allow_private = allow_private
        self.calls: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> FetchResult:
        self.calls.append({"method": method, "url": url, "headers": headers, "content": content})
        if self.error is not None:
            raise self.error
        return FetchResult(
            url=url,
            status_code=self.status,
            content_type="text/plain",
            body=b"ok",
        )


def _uploader(
    *,
    requester: FakeSlotRequester | None = None,
    fetcher: FakeFetcher | None = None,
    max_bytes: int = 1024 * 1024,
    redactor: Redactor | None = None,
) -> UploadService:
    return UploadService(
        fetcher or FakeFetcher(),  # type: ignore[arg-type]
        requester or FakeSlotRequester(),
        max_bytes=max_bytes,
        redactor=redactor,
    )


async def test_upload_service_put_uses_slot_and_default_limits() -> None:
    requester = FakeSlotRequester()
    fetcher = FakeFetcher()
    service = _uploader(requester=requester, fetcher=fetcher)
    uploaded = await service.upload_text(
        filename="news.txt",
        content="one\ntwo\n",
        content_type="text/plain",
    )
    assert uploaded.url == GET_URL
    assert uploaded.filename == "news.txt"
    assert uploaded.size == 8
    assert requester.calls == [{"filename": "news.txt", "size": 8, "content_type": "text/plain"}]
    call = fetcher.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == PUT_URL
    assert call["content"] == b"one\ntwo\n"
    assert call["headers"]["X-Upload-Token"] == "slot-token"


async def test_upload_service_rejects_bad_inputs_and_secrets() -> None:
    redactor = Redactor()
    redactor.register("known-secret-value")
    service = _uploader(redactor=redactor, max_bytes=65536)
    with pytest.raises(UploadError) as exc:
        await service.upload_text(filename="a/b.txt", content="x")
    assert exc.value.code == "invalid_filename"
    for name in (".", "..", "a\\b.txt", "bad\nname", "x" * 121):
        with pytest.raises(UploadError) as exc:
            await service.upload_text(filename=name, content="x")
        assert exc.value.code == "invalid_filename"
    with pytest.raises(UploadError) as exc:
        await service.upload_text(filename="x.txt", content="   ")
    assert exc.value.code == "empty"
    with pytest.raises(UploadError) as exc:
        await service.upload_text(filename="x.txt", content="x", content_type="text/html")
    assert exc.value.code == "unsupported_type"
    with pytest.raises(UploadError) as exc:
        await service.upload_text(filename="x.txt", content="x" * 70000)
    assert exc.value.code == "too_large"
    assert exc.value.params["limit"] == 65536
    with pytest.raises(UploadError) as exc:
        await service.upload_text(filename="x.txt", content="api_key: xyz123456")
    assert exc.value.code == "secret"
    with pytest.raises(UploadError) as exc:
        await service.upload_text(filename="x.txt", content="value known-secret-value")
    assert exc.value.code == "secret"


async def test_upload_service_validates_slot_urls_headers_and_status() -> None:
    for put, get in (
        ("http://127.0.0.1/put", GET_URL),
        (PUT_URL, "http://10.0.0.2/get"),
        ("https://user:pass@93.184.216.34/put", GET_URL),
    ):
        requester = FakeSlotRequester(UploadSlot(put_url=put, get_url=get, headers={}))
        with pytest.raises(UploadError) as exc:
            await _uploader(requester=requester).upload_text(filename="x.txt", content="hello")
        assert exc.value.code == "blocked"

    bad_headers = FakeSlotRequester(
        UploadSlot(put_url=PUT_URL, get_url=GET_URL, headers={"X-A": "bad\r\nvalue"})
    )
    with pytest.raises(UploadError) as exc:
        await _uploader(requester=bad_headers).upload_text(filename="x.txt", content="hello")
    assert exc.value.code == "slot_invalid"

    failed = FakeFetcher(status=503)
    with pytest.raises(UploadError) as exc:
        await _uploader(fetcher=failed).upload_text(filename="x.txt", content="hello")
    assert exc.value.code == "server_failed"
    assert exc.value.params["status"] == 503

    redirected = FakeFetcher(error=SecurityError("Redirects are not allowed"))
    with pytest.raises(UploadError) as exc:
        await _uploader(fetcher=redirected).upload_text(filename="x.txt", content="hello")
    assert exc.value.code == "blocked"

    offline = FakeFetcher(error=SecurityError("Failed to request"))
    with pytest.raises(UploadError) as exc:
        await _uploader(fetcher=offline).upload_text(filename="x.txt", content="hello")
    assert exc.value.code == "network_failed"


async def test_upload_service_slot_errors_and_network_policy() -> None:
    for error in (UploadError("no_service"), UploadError("slot_failed")):
        requester = FakeSlotRequester(error=error)
        with pytest.raises(UploadError) as exc:
            await _uploader(requester=requester).upload_text(filename="x.txt", content="hello")
        assert exc.value.code == error.code

    def deny(url: str) -> None:
        raise AgentError("host not allowed")

    with pytest.raises(UploadError) as exc:
        await _uploader().upload_text(filename="x.txt", content="hello", ensure_network=deny)
    assert exc.value.code == "blocked"


class FakePlugin:
    def __init__(self, *, info: Any = None, slot: Any = None, error: Exception | None = None):
        self.info = info
        self.slot = slot
        self.error = error
        self.request_calls: list[tuple[Any, str, int, str]] = []

    async def find_upload_service(self) -> Any:
        if self.error is not None:
            raise self.error
        return self.info

    async def request_slot(self, jid: Any, filename: Any, size: int, ctype: str) -> Any:
        self.request_calls.append((jid, str(filename), size, ctype))
        if self.error is not None:
            raise self.error
        return {"http_upload_slot": self.slot}


def _service_info(max_size: int = 1000) -> Any:
    return {
        "from": "upload.example.com",
        "disco_info": SimpleNamespace(
            iterables=[
                {
                    "values": {
                        "FORM_TYPE": ["urn:xmpp:http:upload:0"],
                        "max-file-size": [str(max_size)],
                    }
                }
            ]
        ),
    }


def _slot_info() -> Any:
    return {
        "put": {
            "url": PUT_URL,
            "headers": [{"name": "X-Upload-Token", "value": "token"}],
        },
        "get": {"url": GET_URL},
    }


async def test_transport_requests_xep0363_slot_and_server_limit() -> None:
    transport = C2STransport(make_config())
    plugin = FakePlugin(info=_service_info(), slot=_slot_info())
    transport.xmpp = SimpleNamespace(plugin={"xep_0363": plugin})  # type: ignore[assignment]
    slot = await transport.request_upload_slot(
        filename="news.txt", size=100, content_type="text/plain"
    )
    assert slot.put_url == PUT_URL
    assert slot.get_url == GET_URL
    assert slot.headers == {"X-Upload-Token": "token"}
    assert plugin.request_calls == [("upload.example.com", "news.txt", 100, "text/plain")]

    with pytest.raises(UploadError) as exc:
        await transport.request_upload_slot(
            filename="big.txt", size=1001, content_type="text/plain"
        )
    assert exc.value.code == "too_large"
    assert exc.value.params["limit"] == 1000


async def test_transport_slot_errors_are_clear() -> None:
    transport = C2STransport(make_config())
    transport.xmpp = SimpleNamespace(plugin={})  # type: ignore[assignment]
    with pytest.raises(UploadError) as exc:
        await transport.request_upload_slot(filename="x.txt", size=1, content_type="text/plain")
    assert exc.value.code == "no_service"

    transport.xmpp = SimpleNamespace(plugin={"xep_0363": FakePlugin(info=None)})  # type: ignore[assignment]
    with pytest.raises(UploadError) as exc:
        await transport.request_upload_slot(filename="x.txt", size=1, content_type="text/plain")
    assert exc.value.code == "no_service"

    transport.xmpp = SimpleNamespace(  # type: ignore[assignment]
        plugin={"xep_0363": FakePlugin(info=_service_info(), error=RuntimeError("iq"))}
    )
    with pytest.raises(UploadError) as exc:
        await transport.request_upload_slot(filename="x.txt", size=1, content_type="text/plain")
    assert exc.value.code == "no_service"

    transport.xmpp = SimpleNamespace(  # type: ignore[assignment]
        plugin={
            "xep_0363": FakePlugin(
                info=_service_info(),
                slot={"put": {"url": "", "headers": []}, "get": {"url": GET_URL}},
            )
        }
    )
    with pytest.raises(UploadError) as exc:
        await transport.request_upload_slot(filename="x.txt", size=1, content_type="text/plain")
    assert exc.value.code == "slot_invalid"


async def test_oob_message_contains_url_and_description() -> None:
    from agent.xmpp.base import _apply_oob

    message = SimpleNamespace(xml=ET.Element("message"))
    _apply_oob(message, "https://files.example/a.txt", "a.txt")  # type: ignore[arg-type]
    x = message.xml.find("{jabber:x:oob}x")
    assert x is not None
    assert x.findtext("{jabber:x:oob}url") == "https://files.example/a.txt"
    assert x.findtext("{jabber:x:oob}desc") == "a.txt"


def _skill_context(**kwargs: Any) -> SkillContext:
    return SkillContext(
        capabilities=CapabilitySet.from_mapping({"network": [], "xmpp": []}),
        **kwargs,
    )


async def test_upload_tool_success_pm_public_and_errors() -> None:
    uploaded: list[tuple[str, str]] = []

    async def deliver(url: str, filename: str) -> bool:
        uploaded.append((url, filename))
        return True

    service = _uploader()
    skill = HttpUploadSkill(service, allow_public_rooms=False)
    context = _skill_context(
        jid="alice@example.com",
        uploader=service,
        deliver_file=deliver,
    )
    result = await skill.execute({"filename": "news.txt", "content": "one\ntwo"}, context)
    assert result.ok
    assert uploaded == [(GET_URL, "news.txt")]
    assert "news.txt" in result.content
    assert "one\ntwo" not in result.content

    public = _skill_context(
        jid="bob@example.com",
        room_jid="room@example.com",
        uploader=service,
        deliver_file=deliver,
    )
    denied = await skill.execute({"filename": "x.txt", "content": "x"}, public)
    assert not denied.ok
    assert "public room" in (denied.error or "").lower()

    pm = _skill_context(
        jid="room@example.com/Alice",
        room_jid="room@example.com",
        pm_identity="occ_1",
        pm_nick="Alice",
        uploader=service,
        deliver_file=deliver,
    )
    assert (await skill.execute({"filename": "x.txt", "content": "hello"}, pm)).ok

    allowed_skill = HttpUploadSkill(service, allow_public_rooms=True)
    assert (await allowed_skill.execute({"filename": "x.txt", "content": "hello"}, public)).ok

    # No delivery callback: upload isn't attempted.
    no_delivery = _skill_context(jid="a@example.com", uploader=service)
    result = await skill.execute({"filename": "x.txt", "content": "x"}, no_delivery)
    assert not result.ok and "could not be sent" in (result.error or "").lower()

    # Slot failure is localized, not a traceback.
    failing = HttpUploadSkill(
        _uploader(requester=FakeSlotRequester(error=UploadError("no_service")))
    )
    result = await failing.execute(
        {"filename": "x.txt", "content": "x"},
        _skill_context(jid="a@example.com", uploader=failing.service, deliver_file=deliver),
    )
    assert not result.ok
    assert "XEP-0363" in (result.error or "")

    # Oversize message is human-readable.
    big = HttpUploadSkill(_uploader(max_bytes=65536))
    result = await big.execute(
        {"filename": "x.txt", "content": "x" * 70000},
        _skill_context(jid="a@example.com", uploader=big.service, deliver_file=deliver),
    )
    assert not result.ok
    assert "too large" in (result.error or "").lower()


async def test_upload_tool_delivery_failure_message() -> None:
    async def fail_delivery(url: str, filename: str) -> bool:
        return False

    service = _uploader()
    skill = HttpUploadSkill(service)
    result = await skill.execute(
        {"filename": "x.txt", "content": "hello"},
        _skill_context(jid="a@example.com", uploader=service, deliver_file=fail_delivery),
    )
    assert not result.ok
    assert "could not be sent" in (result.error or "").lower()


async def test_transport_sends_oob_on_dm_and_pm() -> None:
    sent: list[Any] = []

    class FakeMessage:
        def __init__(self, body: str) -> None:
            self.xml = ET.Element("message")
            self.xml.set("body", body)
            self.body = body

        def __setitem__(self, key: str, value: Any) -> None:
            self.xml.set(key, str(value))

        def send(self) -> None:
            sent.append(self)

    class FakeXMPP:
        def make_message(self, *, mto: Any, mbody: str, mtype: str) -> FakeMessage:
            message = FakeMessage(mbody)
            message.xml.set("to", str(mto))
            message.xml.set("type", mtype)
            return message

        def send_message(self, **kwargs: Any) -> None:
            pass

    transport = C2STransport(make_config())
    transport.xmpp = FakeXMPP()  # type: ignore[assignment]
    await transport.send_message(
        "alice@example.com",
        "File attached",
        oob_url="https://files.example/a.txt",
        oob_desc="a.txt",
    )
    assert sent[-1].body == "File attached"
    assert sent[-1].xml.findtext("{jabber:x:oob}x/{jabber:x:oob}url") == (
        "https://files.example/a.txt"
    )
    await transport.send_muc_private_message(
        "room@conference.example.com",
        "Alice",
        "Private file",
        oob_url="https://files.example/b.txt",
        oob_desc="b.txt",
    )
    assert sent[-1].xml.get("to") == "room@conference.example.com/Alice"
    assert sent[-1].xml.findtext("{jabber:x:oob}x/{jabber:x:oob}desc") == "b.txt"


async def test_generated_image_upload_is_png_only_and_separate_from_text() -> None:
    requester = FakeSlotRequester(
        UploadSlot(
            put_url=PUT_URL,
            get_url=GET_URL,
            headers={"X-Upload-Token": "slot-token", "Content-Type": "image/png"},
        )
    )
    fetcher = FakeFetcher(status=201)
    service = _uploader(requester=requester, fetcher=fetcher)
    uploaded = await service.upload_generated_image(
        filename="diagram-0123abcd.png",
        content=b"\x89PNG\r\n\x1a\n" + b"x" * 20,
        max_bytes=1024 * 1024,
    )
    assert uploaded.url == GET_URL
    assert uploaded.content_type == "image/png"
    assert requester.calls[0]["content_type"] == "image/png"
    assert fetcher.calls[0]["content"].startswith(b"\x89PNG")
    with pytest.raises(UploadError) as exc:
        await service.upload_generated_image(
            filename="diagram-0123abcd.svg",
            content=b"<svg/>",
            content_type="image/svg+xml",
        )
    assert exc.value.code == "unsupported_type"
    with pytest.raises(UploadError) as exc:
        await service.upload_generated_image(filename="../x.png", content=b"abc")
    assert exc.value.code == "invalid_filename"
    with pytest.raises(UploadError) as exc:
        await service.upload_generated_image(
            filename="diagram-0123abcd.png", content=b"x" * 20, max_bytes=10
        )
    assert exc.value.code == "too_large"
    # The text tool still rejects binary image types.
    with pytest.raises(UploadError) as exc:
        await service.upload_text(filename="x.txt", content="hello", content_type="image/png")
    assert exc.value.code == "unsupported_type"


def test_app_registers_render_skills_by_default(tmp_path) -> None:
    from agent.app import AgentApplication

    config = make_config()
    app = AgentApplication(config, data_dir=str(tmp_path / "render-app"))
    assert app.render_service is not None
    assert app.skills.get("render_schematic") is not None
    assert app.skills.get("render_diagram") is not None
    assert app.skills.get("upload_text_file") is not None
    registration = app.skills.get("render_schematic")
    assert registration is not None
    assert {grant.capability.value for grant in registration.grants} == {
        "render",
        "network",
        "xmpp",
    }
