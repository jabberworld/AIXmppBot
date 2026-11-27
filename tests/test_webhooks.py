"""Inbound webhook server (SPEC §37)."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from agent.config.models import DeferredConfig, WebhookRouteConfig, WebhooksConfig
from agent.runtime.deferred import DeferredQueue
from agent.webhooks import WebhookServer


def _queue(tmp_path: Path, *, enabled: bool = True) -> DeferredQueue:
    return DeferredQueue(
        tmp_path / "deferred.json",
        DeferredConfig(enabled=enabled),
    )


def _config(**overrides: object) -> WebhooksConfig:
    data = {
        "enabled": True,
        "max_body_bytes": 1024,
        "rate_limit_per_minute": 10,
        "routes": [
            WebhookRouteConfig(
                id="hook",
                secret="secret",
                jid="alice@example.com",
                prompt="Handle this event.",
            )
        ],
    }
    data.update(overrides)
    return WebhooksConfig(**data)  # type: ignore[arg-type]


def _signature(body: bytes, secret: str = "secret") -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def _client(config: WebhooksConfig, queue: DeferredQueue) -> TestClient:
    server = WebhookServer(config, queue)
    client = TestClient(TestServer(server.build_app()))
    await client.start_server()
    return client


async def test_valid_webhook_enqueues_agent_turn(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    client = await _client(_config(), queue)
    body = b'{"event":"push"}'
    try:
        response = await client.post(
            "/webhook/hook",
            data=body,
            headers={"X-Webhook-Signature": _signature(body)},
        )
        assert response.status == 202
        payload = await response.json()
        assert payload["status"] == "accepted"
    finally:
        await client.close()

    tasks = list(queue.load().tasks.values())
    assert len(tasks) == 1
    assert tasks[0].kind == "agent_turn"
    assert tasks[0].target_jid == "alice@example.com"
    assert "Handle this event." in tasks[0].payload
    assert "UNTRUSTED_EXTERNAL_CONTENT" in tasks[0].payload


async def test_invalid_signature_rejected(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    client = await _client(_config(), queue)
    try:
        response = await client.post(
            "/webhook/hook",
            data=b"payload",
            headers={"X-Webhook-Signature": "bad"},
        )
        assert response.status == 401
    finally:
        await client.close()
    assert queue.load().tasks == {}


async def test_unknown_route(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    client = await _client(_config(), queue)
    try:
        response = await client.post("/webhook/missing", data=b"x")
        assert response.status == 404
    finally:
        await client.close()


async def test_rate_limit(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    client = await _client(_config(rate_limit_per_minute=1), queue)
    body = b"payload"
    headers = {"X-Webhook-Signature": _signature(body)}
    try:
        first = await client.post("/webhook/hook", data=body, headers=headers)
        second = await client.post("/webhook/hook", data=body, headers=headers)
        assert first.status == 202
        assert second.status == 429
    finally:
        await client.close()


async def test_payload_size_limit(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    client = await _client(_config(max_body_bytes=8), queue)
    body = b"x" * 32
    try:
        response = await client.post(
            "/webhook/hook",
            data=body,
            headers={"X-Webhook-Signature": _signature(body)},
        )
        assert response.status == 413
    finally:
        await client.close()


async def test_empty_payload_rejected(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    client = await _client(_config(), queue)
    body = b""
    try:
        response = await client.post(
            "/webhook/hook",
            data=body,
            headers={"X-Webhook-Signature": _signature(body)},
        )
        assert response.status == 400
    finally:
        await client.close()


async def test_deferred_disabled_returns_503(tmp_path: Path) -> None:
    queue = _queue(tmp_path, enabled=False)
    client = await _client(_config(), queue)
    body = b"payload"
    try:
        response = await client.post(
            "/webhook/hook",
            data=body,
            headers={"X-Webhook-Signature": _signature(body)},
        )
        assert response.status == 503
    finally:
        await client.close()
