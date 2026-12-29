"""Nextcloud credential CLI provisioning and diagnostic tests."""

from __future__ import annotations

import io
import json
import stat
from pathlib import Path
from typing import Any

import pytest

from agent.main import main
from agent.nextcloud.provision import provision_nextcloud_secret
from tests.conftest import make_config
from tests.test_config import VALID, _write
from tests.test_nextcloud import FakeDavFetcher


async def test_provision_secret_cli_function_with_fake_fetcher(tmp_path: Path) -> None:
    config = make_config()
    config.skills.nextcloud = {"allow_private": True, "timeout": 20.0}
    fetcher = FakeDavFetcher()
    data_dir = tmp_path / "data"
    ok, message = await provision_nextcloud_secret(
        config,
        data_dir=str(data_dir),
        jid="alice@example.com",
        base_url="https://cloud.example",
        username="alice",
        password="secret-app-password",
        fetcher=fetcher,
    )
    assert ok
    assert "connected" in message.lower()
    assert "secret-app-password" not in message
    state = data_dir / "state" / "nextcloud_accounts.json"
    raw = json.loads(state.read_text(encoding="utf-8"))
    account = raw["accounts"]["user:alice@example.com"]
    assert account["username"] == "alice"
    assert account["password"] == "secret-app-password"
    assert stat.S_IMODE(state.stat().st_mode) == 0o600

    fetcher.fail_status = 401
    ok, failed = await provision_nextcloud_secret(
        config,
        data_dir=str(data_dir),
        jid="alice@example.com",
        base_url="https://cloud.example",
        username="alice",
        password="wrong-app-password",
        fetcher=fetcher,
    )
    assert not ok
    assert "failed" in failed.lower()
    assert "wrong-app-password" not in failed
    # The old valid account remains untouched after a failed rotation.
    assert (
        json.loads(state.read_text(encoding="utf-8"))["accounts"]["user:alice@example.com"][
            "password"
        ]
        == "secret-app-password"
    )

    fetcher.fail_status = 0
    ok, room_message = await provision_nextcloud_secret(
        config,
        data_dir=str(data_dir),
        room_jid="room@conference.example.com",
        base_url="https://cloud.example",
        username="alice",
        password="room-secret",
        fetcher=fetcher,
    )
    assert ok
    assert "connected" in room_message.lower()
    raw = json.loads(state.read_text(encoding="utf-8"))
    assert "room:room@conference.example.com" in raw["accounts"]


def test_cli_requires_safe_password_sources_and_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    config_path = _write(tmp_path, VALID)
    monkeypatch.setattr(
        "agent.nextcloud.provision.provision_nextcloud_secret",
        _fake_provision,
    )
    # Exactly one of --jid / --room.
    assert main(["--config", str(config_path), "--set-nextcloud-secret"]) == 2
    out = capsys.readouterr()
    assert "jid" in out.err.lower() and "room" in out.err.lower()
    # No password source.
    assert (
        main(
            [
                "--config",
                str(config_path),
                "--set-nextcloud-secret",
                "--jid",
                "alice@example.com",
                "--base-url",
                "https://cloud.example",
                "--username",
                "alice",
            ]
        )
        == 2
    )
    # Both sources.
    assert (
        main(
            [
                "--config",
                str(config_path),
                "--set-nextcloud-secret",
                "--jid",
                "alice@example.com",
                "--base-url",
                "https://cloud.example",
                "--username",
                "alice",
                "--password-stdin",
                "--password-file",
                str(tmp_path / "pw"),
            ]
        )
        == 2
    )
    # Empty stdin.
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    assert (
        main(
            [
                "--config",
                str(config_path),
                "--set-nextcloud-secret",
                "--jid",
                "alice@example.com",
                "--base-url",
                "https://cloud.example",
                "--username",
                "alice",
                "--password-stdin",
            ]
        )
        == 2
    )


def test_cli_rejects_insecure_file_and_accepts_0600_and_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    config_path = _write(tmp_path, VALID)
    seen: list[str] = []

    async def fake_provision(config: Any, **kwargs: Any) -> tuple[bool, str]:
        seen.append(str(kwargs.get("password")))
        return True, f"Nextcloud connected for {kwargs.get('username')}"

    monkeypatch.setattr(
        "agent.nextcloud.provision.provision_nextcloud_secret",
        fake_provision,
    )
    password_file = tmp_path / "pw"
    password_file.write_text("file-secret\n", encoding="utf-8")
    password_file.chmod(0o644)
    args = [
        "--config",
        str(config_path),
        "--set-nextcloud-secret",
        "--jid",
        "alice@example.com",
        "--base-url",
        "https://cloud.example",
        "--username",
        "alice",
    ]
    assert main([*args, "--password-file", str(password_file)]) == 2
    password_file.chmod(0o600)
    assert main([*args, "--password-file", str(password_file)]) == 0
    captured = capsys.readouterr()
    assert "connected" in captured.out.lower()
    assert "file-secret" not in captured.out and "file-secret" not in captured.err
    assert seen == ["file-secret"]

    monkeypatch.setattr("sys.stdin", io.StringIO("stdin-secret\n"))
    assert main([*args, "--password-stdin"]) == 0
    captured = capsys.readouterr()
    assert "stdin-secret" not in captured.out and "stdin-secret" not in captured.err
    assert seen[-1] == "stdin-secret"


async def _fake_provision(*args: Any, **kwargs: Any) -> tuple[bool, str]:
    return True, "connected"
