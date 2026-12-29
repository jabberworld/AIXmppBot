"""Programmatic Nextcloud credential provisioning for the CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent.config.models import AppConfig
from agent.memory.store import DataLayout
from agent.net.fetch import SafeFetcher
from agent.nextcloud.client import DavFetcher
from agent.nextcloud.service import NextcloudService
from agent.nextcloud.store import (
    NextcloudAccountStore,
    NextcloudStateStore,
    room_account_scope,
    user_account_scope,
)
from agent.security.credentials import Redactor


async def provision_nextcloud_secret(
    config: AppConfig,
    *,
    data_dir: str | None = None,
    jid: str = "",
    room_jid: str = "",
    base_url: str,
    username: str,
    password: str,
    fetcher: DavFetcher | None = None,
) -> tuple[bool, str]:
    """Validate and save a Nextcloud app password without any XMPP session."""
    if bool(jid) == bool(room_jid):
        raise ValueError("Specify exactly one of jid or room_jid")
    scope = room_account_scope(room_jid) if room_jid else user_account_scope(jid)
    layout = DataLayout(Path(data_dir or config.storage.data_dir))
    redactor = Redactor()
    accounts = NextcloudAccountStore(
        layout.state_dir / "nextcloud_accounts.json", redactor=redactor
    ).load()
    state = NextcloudStateStore(layout.state_dir / "nextcloud_reminder_state.json").load()
    nc_config: dict[str, Any] = dict(config.skills.nextcloud)
    owned_fetcher: SafeFetcher | None = None
    if fetcher is None:
        owned_fetcher = SafeFetcher(
            timeout=float(nc_config.get("timeout", 20.0) or 20.0),
            allow_private=bool(nc_config.get("allow_private", False)),
        )
        fetcher = owned_fetcher
    service = NextcloudService(
        accounts,
        state,
        fetcher,
        redactor,
        nc_config,
    )
    try:
        return await service.provision_secret(
            scope,
            base_url=base_url,
            username=username,
            password=password,
        )
    finally:
        if owned_fetcher is not None:
            await owned_fetcher.aclose()
