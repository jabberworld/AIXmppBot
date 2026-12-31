"""CLI entrypoint: ``python -m agent`` (SPEC §59)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import stat
import sys
from pathlib import Path

from agent import __version__
from agent.app import AgentApplication, startup_report
from agent.config.loader import validate_config
from agent.errors import AgentError, ConfigError
from agent.errors_presenter import present_error
from agent.i18n import Translator
from agent.logging_setup import configure_logging

log = logging.getLogger(__name__)

DEFAULT_CONFIG = "config/agent.toml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent",
        description="XMPP-native AI agent",
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help=f"Path to the TOML configuration file (default: {DEFAULT_CONFIG})",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Override the configured data directory",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate the configuration and exit",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"xmpp-ai-agent {__version__}",
    )
    parser.add_argument(
        "--migrate-storage",
        action="store_true",
        help="Import filesystem sessions/memory/state into the configured SQLite database",
    )
    parser.add_argument(
        "--set-nextcloud-secret",
        action="store_true",
        help="Validate and store a Nextcloud app password without starting XMPP",
    )
    parser.add_argument("--jid", default="", help="Target DM JID for --set-nextcloud-secret")
    parser.add_argument("--room", default="", help="Target room JID for --set-nextcloud-secret")
    parser.add_argument("--base-url", default="", help="Nextcloud base URL")
    parser.add_argument("--username", default="", help="Nextcloud username")
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the Nextcloud app password from stdin",
    )
    parser.add_argument(
        "--password-file",
        default="",
        help="Read the Nextcloud app password from a regular 0600 file",
    )
    parser.add_argument(
        "--dedupe-archive",
        action="store_true",
        help="Merge duplicate live/MAM rows in the local conversation archive and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --dedupe-archive: print duplicate pairs without changing the archive",
    )
    parser.add_argument(
        "--delete-archive-ids",
        nargs="+",
        default=[],
        help="Delete archive rows by id (requires --jid or --room) and exit",
    )
    return parser


def _read_cli_secret(args: argparse.Namespace) -> str:
    if bool(args.password_stdin) == bool(args.password_file):
        raise ValueError("Use exactly one of --password-stdin or --password-file")
    if args.password_stdin:
        secret = sys.stdin.read()
    else:
        path = Path(args.password_file).expanduser()
        try:
            info = path.stat()
        except OSError as exc:
            raise ValueError(f"Cannot read password file: {exc}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Password file must be a regular file")
        if info.st_mode & 0o077:
            raise ValueError("Password file must not be accessible by group/others (use chmod 600)")
        try:
            secret = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Cannot read password file: {exc}") from exc
    secret = secret.rstrip("\r\n")
    if not secret.strip():
        raise ValueError("Empty Nextcloud app password")
    if len(secret) > 4096:
        raise ValueError("Nextcloud app password is too long")
    return secret


def _cleanup_archive(args: argparse.Namespace, config: object) -> int:
    from agent.config.models import AppConfig
    from agent.mam.service import room_archive_scope, user_archive_scope
    from agent.memory.store import DataLayout
    from agent.storage.factory import build_storage

    if args.dedupe_archive and args.delete_archive_ids:
        print("Use either --dedupe-archive or --delete-archive-ids", file=sys.stderr)
        return 2
    if not isinstance(config, AppConfig):
        print("Invalid configuration", file=sys.stderr)
        return 2
    layout = DataLayout(Path(args.data_dir or config.storage.data_dir))
    storage = build_storage(config, layout)
    if args.dedupe_archive:
        if args.dry_run:
            plan = storage.archive.duplicate_plan()
            for line in plan:
                print(line)
            print(f"Archive cleanup dry run: {len(plan)} duplicate(s) would be removed/merged.")
            return 0
        removed = storage.archive.dedupe_all()
        print(f"Archive cleanup complete: {removed} duplicate(s) removed/merged.")
        return 0
    if bool(args.jid) == bool(args.room):
        print("Use exactly one of --jid or --room with --delete-archive-ids", file=sys.stderr)
        return 2
    scope = room_archive_scope(args.room) if args.room else user_archive_scope(args.jid)
    ids = [str(item) for item in args.delete_archive_ids]
    removed = storage.archive.delete_ids(scope, ids)
    print(f"Archive rows deleted: {removed}.")
    return 0


def _set_nextcloud_secret(args: argparse.Namespace, config: object) -> int:
    if bool(args.jid) == bool(args.room):
        print("Use exactly one of --jid or --room with --set-nextcloud-secret", file=sys.stderr)
        return 2
    if not args.base_url or not args.username:
        print("--base-url and --username are required with --set-nextcloud-secret", file=sys.stderr)
        return 2
    try:
        secret = _read_cli_secret(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    from agent.config.models import AppConfig
    from agent.nextcloud.errors import NextcloudError
    from agent.nextcloud.provision import provision_nextcloud_secret

    if not isinstance(config, AppConfig):
        print("Invalid configuration", file=sys.stderr)
        return 2
    try:
        ok, message = asyncio.run(
            provision_nextcloud_secret(
                config,
                data_dir=args.data_dir,
                jid=args.jid,
                room_jid=args.room,
                base_url=args.base_url,
                username=args.username,
                password=secret,
            )
        )
    except (AgentError, NextcloudError, ValueError) as exc:
        print(f"Nextcloud credential setup failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI must not print secrets
        print(f"Nextcloud credential setup failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(message)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.check_config:
        try:
            config = validate_config(args.config)
        except ConfigError as exc:
            print(f"Configuration invalid: {exc}", file=sys.stderr)
            return 2
        print("Configuration OK")
        print()
        print(startup_report(config))
        return 0

    try:
        config = validate_config(args.config)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.migrate_storage:
        from agent.storage.migrate import migrate_to_sqlite

        data_dir = Path(args.data_dir or config.storage.data_dir)
        database_path = Path(config.storage.database)
        if not database_path.is_absolute():
            database_path = data_dir / database_path
        report = migrate_to_sqlite(data_dir, database_path)
        print(report.render())
        print()
        print('Set [storage] backend = "sqlite" and restart the agent.')
        return 0

    if args.dedupe_archive or args.delete_archive_ids:
        return _cleanup_archive(args, config)

    if args.set_nextcloud_secret:
        return _set_nextcloud_secret(args, config)

    # Deferred import so `--check-config` never requires Slixmpp installed.
    from agent.security.credentials import Redactor

    redactor = Redactor()
    redactor.register(config.llm.api_key, config.xmpp.password, config.xmpp.secret)
    configure_logging(
        config.logging.level,
        json_logs=config.logging.json_logs,
        redactor=redactor,
        log_file=config.logging.file or None,
    )
    log.info(
        "Starting xmpp-ai-agent %s (pid=%d, config=%s)",
        __version__,
        os.getpid(),
        args.config,
    )

    print(startup_report(config))
    print()

    application = AgentApplication(config, data_dir=args.data_dir)
    try:
        asyncio.run(application.run_forever())
    except KeyboardInterrupt:
        log.info("Interrupted; shutting down")
    except AgentError as exc:
        log.error(
            "Fatal agent error: %s",
            exc,
            exc_info=log.isEnabledFor(logging.DEBUG),
        )
        print(present_error(exc, Translator(config.agent.language)), file=sys.stderr)
        return 1
    finally:
        log.info("Agent stopped")
    return 0


def _resolve_path(value: str) -> Path:
    return Path(value).expanduser()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
