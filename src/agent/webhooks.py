"""Inbound webhook HTTP server (SPEC §37).

Each route verifies an HMAC-SHA256 signature over the raw body, applies a
per-route rate limit and a body-size cap, fences the payload as untrusted data,
and enqueues an agent turn in the deferred queue. The server is optional and
requires the ``aiohttp`` extra.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections import deque
from collections.abc import Callable

from aiohttp import web

from agent.config.models import WebhooksConfig
from agent.runtime.deferred import DeferredQueue
from agent.security.injection import wrap_untrusted

log = logging.getLogger(__name__)


class RateLimiter:
    def __init__(
        self,
        limit: int,
        *,
        window_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.limit = max(1, limit)
        self.window = window_seconds
        self.clock = clock or time.monotonic
        self._events: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = self.clock()
        events = self._events.setdefault(key, deque())
        while events and events[0] <= now - self.window:
            events.popleft()
        if len(events) >= self.limit:
            return False
        events.append(now)
        return True


class WebhookServer:
    def __init__(self, config: WebhooksConfig, queue: DeferredQueue) -> None:
        self.config = config
        self.queue = queue
        self.routes = {route.id: route for route in config.routes if route.enabled}
        self.rate_limiter = RateLimiter(config.rate_limit_per_minute)
        self._runner: web.AppRunner | None = None

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=self.config.max_body_bytes)
        app.router.add_post("/webhook/{route_id}", self._handle)
        return app

    async def start(self) -> None:
        runner = web.AppRunner(self.build_app())
        await runner.setup()
        site = web.TCPSite(runner, self.config.host, self.config.port)
        await site.start()
        self._runner = runner
        log.info("Webhook server listening on %s:%s", self.config.host, self.config.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle(self, request: web.Request) -> web.Response:
        route = self.routes.get(request.match_info.get("route_id", ""))
        if route is None:
            return web.json_response({"error": "unknown webhook"}, status=404)

        key = f"{route.id}:{request.remote or '-'}"
        if not self.rate_limiter.allow(key):
            log.warning("Webhook rate limit exceeded route=%s remote=%s", route.id, request.remote)
            return web.json_response({"error": "rate limit exceeded"}, status=429)

        body = await request.read()
        if len(body) > self.config.max_body_bytes:
            return web.json_response({"error": "payload too large"}, status=413)
        signature = request.headers.get("X-Webhook-Signature", "").strip()
        if signature.startswith("sha256="):
            signature = signature[7:]
        expected = hmac.new(route.secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        if not signature or not hmac.compare_digest(expected, signature.lower()):
            log.warning("Webhook signature rejected route=%s remote=%s", route.id, request.remote)
            return web.json_response({"error": "invalid signature"}, status=401)

        if not self.queue.config.enabled:
            return web.json_response({"error": "deferred delivery is disabled"}, status=503)

        text = body.decode("utf-8", errors="replace").strip()
        if not text:
            return web.json_response({"error": "empty payload"}, status=400)

        prompt = f"{route.prompt}\n\n" + wrap_untrusted(text, source=f"webhook:{route.id}")
        task = self.queue.enqueue(
            kind="agent_turn",
            payload=prompt,
            target_jid=route.jid,
            room_jid=route.room_jid,
        )
        log.info(
            "Webhook accepted route=%s remote=%s bytes=%d task=%s",
            route.id,
            request.remote,
            len(body),
            task.id,
        )
        return web.json_response({"status": "accepted", "task_id": task.id}, status=202)
