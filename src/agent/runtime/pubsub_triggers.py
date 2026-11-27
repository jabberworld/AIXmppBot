"""PubSub/PEP event triggers (SPEC §38/§40).

Publishes from configured PubSub nodes or PEP events are converted into
deferred agent turns. PEP is opt-in and only accepted from explicitly allowed
JIDs; payloads are always fenced as untrusted data.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from agent.config.models import PubSubConfig
from agent.pubsub import PEP_NAMESPACES
from agent.runtime.deferred import DeferredQueue
from agent.security.authorization import bare_jid
from agent.security.injection import wrap_untrusted
from agent.xmpp.events import PubSubEvent

log = logging.getLogger(__name__)


class PubSubTriggerManager:
    def __init__(
        self,
        config: PubSubConfig,
        queue: DeferredQueue,
        *,
        is_allowed: Callable[[str], bool] | None = None,
    ) -> None:
        self.config = config
        self.queue = queue
        self.is_allowed = is_allowed
        self._pep_allowed = {bare_jid(jid) for jid in config.pep.allowed_jids}
        self._pep_nodes = {
            PEP_NAMESPACES[event_type]
            for event_type in config.pep.event_types
            if event_type in PEP_NAMESPACES
        }

    async def handle(self, event: PubSubEvent) -> list[str]:
        if not self.queue.config.enabled:
            log.warning("PubSub event dropped: deferred delivery is disabled")
            return []
        tasks: list[str] = []
        for subscription in self.config.subscriptions:
            if not subscription.enabled or subscription.node != event.node:
                continue
            if subscription.service and bare_jid(subscription.service) != event.sender_jid:
                continue
            task = self._enqueue(
                event,
                prompt=subscription.prompt,
                target_jid=subscription.jid,
                room_jid=subscription.room_jid,
            )
            if task is not None:
                tasks.append(task)
        if self._pep_matches(event):
            task = self._enqueue(
                event,
                prompt=self.config.pep.prompt,
                target_jid=self.config.pep.jid,
                room_jid=self.config.pep.room_jid,
            )
            if task is not None:
                tasks.append(task)
        return tasks

    def _pep_matches(self, event: PubSubEvent) -> bool:
        if not self.config.pep.enabled or event.node not in self._pep_nodes:
            return False
        sender = bare_jid(event.sender_jid)
        if sender not in self._pep_allowed:
            return False
        return self.is_allowed is None or self.is_allowed(sender)

    def _enqueue(
        self,
        event: PubSubEvent,
        *,
        prompt: str,
        target_jid: str,
        room_jid: str,
    ) -> str | None:
        if not target_jid and not room_jid:
            return None
        fenced = wrap_untrusted(event.payload, source=f"pubsub:{event.node}")
        task = self.queue.enqueue(
            kind="agent_turn",
            payload=f"{prompt}\n\n{fenced}",
            target_jid=target_jid,
            room_jid=room_jid,
        )
        log.info(
            "PubSub event accepted node=%s sender=%s task=%s", event.node, event.sender_jid, task.id
        )
        return task.id
