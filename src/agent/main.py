"""CLI entrypoint: ``python -m agent`` (SPEC §59)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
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
    return parser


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
